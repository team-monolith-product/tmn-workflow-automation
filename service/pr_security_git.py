import base64
from contextlib import contextmanager
import os
import re
import subprocess
import tempfile

from service.pr_security_review import ReviewUnavailable, inspect_binary
from service.review_budget import ReviewBudget
from service.review_binary import LIMIT, OpaqueFormat, binary_change


@contextmanager
def open_repository(repository: str, token: str):
    if not re.fullmatch(r"team-monolith-product/[A-Za-z0-9_.-]+", repository):
        raise ValueError("Invalid GitHub repository")
    url = f"https://github.com/{repository}.git"
    credential = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"http.{url}.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {credential}",
    }
    with tempfile.TemporaryDirectory() as directory:

        def git(*args, output=subprocess.PIPE):
            return subprocess.run(
                ["git", "-c", f"core.hooksPath={os.devnull}", *args],
                cwd=directory,
                env=env,
                check=True,
                stdout=output,
                stderr=subprocess.PIPE,
                timeout=180,
            ).stdout

        git("init", "--bare")
        git("remote", "add", "origin", url)
        git("config", "remote.origin.promisor", "true")
        git("config", "remote.origin.partialclonefilter", "blob:none")
        yield git


def get_security_diff(repository: str, base: str, head: str, token: str) -> str:
    if not all(re.fullmatch(r"[0-9a-f]{40}", oid) for oid in (base, head)):
        raise ValueError("Invalid GitHub change identity")
    with open_repository(repository, token) as git:
        git("fetch", "--no-tags", "--filter=blob:none", "origin", base, head)
        return render_security_diff(git, base, head)


def render_security_diff(git, base: str, head: str) -> str:
    with tempfile.TemporaryFile() as patch:
        git(
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--no-color",
            "--ignore-submodules=none",
            "--full-index",
            f"{base}...{head}",
            output=patch,
        )
        if patch.tell() > 32_000_000:
            raise ReviewUnavailable("전체 변경이 판독 가능한 크기를 초과했습니다.")
        patch.seek(0)
        data = patch.read()
        try:
            blocks = re.split(rb"(?m)(?=^diff --git )", data)
            for index, block in enumerate(blocks):
                binary = re.search(rb"(?m)^Binary files .* differ$", block)
                if (
                    re.search(
                        rb"(?m)^(?:new file mode 160000|index [a-f0-9.]+ 160000)$",
                        block,
                    )
                    and b"\n+Subproject commit " in block
                ):
                    raise ReviewUnavailable(
                        "하위 저장소의 새 커밋 내용을 확인해야 합니다."
                    )
                if (
                    b"\n+version https://git-lfs.github.com/spec/v1" in block
                    or b"\n version https://git-lfs.github.com/spec/v1" in block
                ):
                    if re.search(rb"(?m)^\+oid sha256:[0-9a-f]{64}$", block):
                        raise ReviewUnavailable(
                            "새 Git LFS 객체의 내용을 확인해야 합니다."
                        )
                if binary is None:
                    continue
                objects = re.search(
                    rb"(?m)^index ([a-f0-9]{40})\.\.([a-f0-9]{40})", block
                )
                if not objects:
                    raise ReviewUnavailable("바이너리 Git 객체를 확인할 수 없습니다.")

                def blob(oid):
                    if oid == b"0" * 40:
                        return b""
                    sha = oid.decode("ascii")
                    if int(git("cat-file", "-s", sha)) > LIMIT:
                        raise ReviewUnavailable("Git 객체가 판독 한도를 초과했습니다.")
                    return git("cat-file", "blob", sha)

                old, new = objects.groups()
                before = blob(old) if new != b"0" * 40 else b""
                after = blob(new)
                try:
                    evidence = (
                        binary_change(before, after)
                        if after
                        else f"Removed binary object {old.decode()}\n"
                    )
                except OpaqueFormat:
                    evidence = inspect_binary(before, after, ReviewBudget())
                except ReviewUnavailable as error:
                    path = block.splitlines()[0].decode("utf8", "replace")[:300]
                    raise ReviewUnavailable(f"{path} — {error}") from error
                blocks[index] = block[: binary.start()] + evidence.encode()
            return (
                b"".join(blocks).decode("utf8")
                or "The base and proposed Git trees have no changes."
            )
        except UnicodeDecodeError as error:
            raise ReviewUnavailable(
                "변경 내용을 텍스트로 온전히 읽을 수 없습니다."
            ) from error
