from github.PullRequest import PullRequest

ORG = "team-monolith-product"
PATH = "AGENTS.md"
OVERRIDE = "AGENTS.override.md"
START = "[team-monolith:begin]: #"
END = "[team-monolith:end]: #"
LIMIT = 32 * 1024
TITLE = "AGENTS.md 공통 영역 변경"
COMPARE = """
query($org: String!, $name: String!, $base: String!, $head: String!, $override: String!) {
  repository(owner: $org, name: $name) {
    base: object(expression: $base) { ... on Blob { byteSize isBinary isTruncated text } }
    head: object(expression: $head) { ... on Blob { byteSize isBinary isTruncated text } }
    override: object(expression: $override) { oid }
  }
}
"""


def blob_text(blob: dict) -> str:
    text = blob.get("text")
    if (
        text is None
        or blob["isBinary"]
        or blob["isTruncated"]
        or len(text.encode()) != blob["byteSize"]
    ):
        raise ValueError("UTF-8 파일 전체를 읽을 수 없습니다.")
    return text


def split_agents(text: str) -> tuple[str, str]:
    if "[team-monolith:" not in text:
        return "", text
    if (
        not text.startswith(START + "\n")
        or text.count("[team-monolith:") != 2
        or "\n" + END + "\n" not in text
    ):
        raise ValueError("AGENTS.md 공통 영역 경계를 확인할 수 없습니다.")
    before, _, project = text.partition("\n" + END + "\n")
    return before + "\n" + END + "\n", project


def render(common: str, current: str) -> str:
    if not common.strip() or "[team-monolith:" in common:
        raise ValueError("공통 원본이 비어 있거나 경계 표시를 포함합니다.")
    _, project = split_agents(current)
    body = common.strip("\r\n")
    if project and not project.startswith(("\n", "\r\n")):
        project = "\n" + project
    result = f"{START}\n\n{body}\n\n{END}\n{project}"
    if len(result.encode()) > LIMIT:
        raise ValueError("동기화 결과가 32 KiB를 초과합니다.")
    return result


def failure(pr: PullRequest) -> dict[str, str] | None:
    repo = pr.base.repo
    if repo.fork or repo.owner.login != ORG or pr.base.ref != repo.default_branch:
        return None
    variables = {
        "org": repo.owner.login,
        "name": repo.name,
        "base": f"{pr.base.sha}:{PATH}",
        "head": f"{pr.head.sha}:{PATH}",
        "override": f"{pr.head.sha}:{OVERRIDE}",
    }
    _, data = repo.requester.graphql_query(COMPARE, variables)
    files = data["data"]["repository"]
    previous = files["base"]
    proposed = files["head"]
    if not any(
        blob and "[team-monolith:" in (blob.get("text") or "")
        for blob in (previous, proposed)
    ):
        return None
    try:
        before = split_agents(blob_text(previous))[0] if previous else ""
        after = split_agents(blob_text(proposed))[0] if proposed else ""
        if before == after and not files["override"] and proposed["byteSize"] <= LIMIT:
            return None
    except ValueError as error:
        return {"title": TITLE, "summary": str(error)}
    if pr.changed_files <= 3000 and not any(
        {file.filename, file.previous_filename} & {PATH, OVERRIDE}
        for file in pr.get_files()
    ):
        return None
    return {
        "title": TITLE,
        "summary": "공통 영역은 중앙 원본에서만 변경할 수 있습니다. 프로젝트 지침은 공통 영역 아래에 작성하고 파일 전체를 32 KiB 이내로 유지하세요.",
    }
