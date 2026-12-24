import asyncio
import json
import logging
import re
from itertools import chain
from typing import Any, Literal

from github import (
    Auth,
    Github,
    GithubException,
    GithubIntegration,
    UnknownObjectException,
)
from github.Repository import Repository
from requests import RequestException

from app import agents_policy, pr_human_prompt, pr_self_review
from service.db import connect
from service.pr_security_review import ReviewUnavailable, review_repository

REVIEW_COMMAND = "/security-review"
CHECK = "보안 검사"
DEPLOY_CHECK = "Deploy security review"
REQUEST_TITLE = "검사 요청 필요"
REQUEST_ACTION = {
    "label": "보안 검사 실행",
    "description": "현재 PR 커밋을 Terra로 검사합니다.",
    "identifier": "security_review",
}
REVIEW_NOTICE = (
    "검사 비용을 줄이려면 같은 변경 사항을 반복해서 검사하지 마세요. "
    "대상 브랜치와 PR의 커밋이 모두 같으면 다시 요청해도 기존 판정을 사용합니다."
)
REQUEST_HELP = (
    f"{REVIEW_NOTICE}\n\n"
    f"- 병합 직전에 **보안 검사 실행**을 누르거나 PR에 `{REVIEW_COMMAND}` 댓글을 남겨 주세요.\n"
    "- 개발 배포는 `/deploy`만 요청하세요. 배포 과정에 보안 검사가 포함됩니다."
)
REVIEW_IN_PROGRESS = {
    "title": "검사 중",
    "summary": "현재 커밋의 보안 검사 결과를 확인하고 있습니다. 다시 요청하지 말고 기다려 주세요.",
}
LOG = logging.getLogger(__name__)
IDENTITY = "id=%(id)s"
SAME_CHANGE = (
    "repository=%(repository)s AND pr=%(pr)s AND installation=%(installation)s "
    "AND base_sha=%(base_sha)s AND head_sha=%(head_sha)s"
)
AI_PASS = "AI 통과"
PEER_PASS = "동료 승인"
NEEDS_PEER = "작성자 외 1명의 최신 커밋 승인이 필요합니다."


def enqueue(
    repository: str,
    pr: int,
    base: str,
    head: str,
    installation: int,
    comment: int,
    command: str,
) -> None:
    if (
        not re.fullmatch(r"team-monolith-product/[\w.-]+", repository)
        or not all(re.fullmatch(r"[0-9a-f]{40}", value) for value in (base, head))
        or any(
            type(value) is not int or value <= 0
            for value in (installation, pr, comment)
        )
        or command not in {"review", "deploy"}
    ):
        raise ValueError("Invalid PR security request")
    with connect() as db:
        if command == "deploy":
            db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,1))",
                (json.dumps([repository, pr]),),
            )
            if db.execute(
                "SELECT 1 FROM pr_security_job WHERE active AND command='deploy' AND "
                + SAME_CHANGE,
                dict(
                    repository=repository,
                    pr=pr,
                    installation=installation,
                    base_sha=base,
                    head_sha=head,
                ),
            ).fetchone():
                return
        db.execute(
            "INSERT INTO pr_security_job(repository,pr,base_sha,head_sha,installation,comment_id,command) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(repository,comment_id) DO NOTHING",
            (repository, pr, base, head, installation, comment, command),
        )


def set_review_reaction(
    repo: Repository, number: int, comment_id: int, content: Literal["eyes", "+1", "-1"]
) -> None:
    try:
        comment = repo.get_issue(number).get_comment(comment_id)
        current = comment.create_reaction(content)
        if content == "eyes":
            return
        for reaction in comment.get_reactions():
            if (
                reaction.content in {"eyes", "+1", "-1"}
                and reaction.content != content
                and reaction.user is not None
                and reaction.user.id == current.user.id
            ):
                if not comment.delete_reaction(reaction.id):
                    LOG.warning("Could not remove review reaction %s", reaction.id)
    except (GithubException, RequestException):
        LOG.exception(
            "Could not update security review reaction on comment %s", comment_id
        )


def requires_peer(check) -> bool:
    return check.status == "completed" and check.output.title in {NEEDS_PEER, PEER_PASS}


def awaiting_request(check) -> bool:
    return check.status == "completed" and check.output.title == REQUEST_TITLE


def preflight(repository, pr, token):
    return pr_human_prompt.failure(repository, pr, token) or agents_policy.failure(pr)


def prepare_review(
    repository,
    number,
    installation,
    *,
    comment_id=None,
    button_id=None,
    replace_id=None,
    actor=None,
    pushed_head=None,
):
    token = authenticated(
        installation,
        repository,
        {"checks": "write", "pull_requests": "write", "contents": "read"},
    )
    with Github(
        auth=Auth.Token(token), timeout=12, per_page=100
    ) as github, connect() as db:
        db.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,1))",
            (json.dumps([repository, number]),),
        )
        repo = github.get_repo(repository, lazy=True)
        if (button_id is not None or comment_id is not None) and not may_request(
            repo, actor
        ):
            return False
        pr = repo.get_pull(number)
        if pr.state != "open":
            return False
        previous = db.execute(
            "SELECT check_id,head_sha,base_ref FROM pr_security_prompt "
            "WHERE repository=%s AND pr=%s AND installation=%s",
            (repository, number, installation),
        ).fetchone()
        changed = (
            previous["head_sha"] != pr.head.sha
            if previous
            else pushed_head == pr.head.sha
        )
        row = (
            previous
            if previous and not changed and previous["base_ref"] == pr.base.ref
            else None
        )
        if button_id is not None and (not row or row["check_id"] != button_id):
            return False
        exempt = pr_self_review.is_renovate(pr)
        failure = None if exempt else preflight(repository, pr, token)
        if exempt:
            conclusion, output = "success", pr_self_review.EXEMPT
        elif failure:
            conclusion, output = "failure", failure
        else:
            conclusion = "action_required"
            output = {"title": REQUEST_TITLE, "summary": REQUEST_HELP}
        actions = [REQUEST_ACTION] if conclusion == "action_required" else []
        check = (
            repo.get_check_run(row["check_id"])
            if row and row["check_id"] != replace_id
            else None
        )
        if check is not None and not (failure and requires_peer(check)):
            check_id = check.id
            was_blocked = check.conclusion == "failure" and check.output.title in {
                pr_human_prompt.TITLE,
                agents_policy.TITLE,
            }
            if (failure or exempt or was_blocked or awaiting_request(check)) and (
                check.conclusion != conclusion
                or check.output.title != output["title"]
                or check.output.summary != output["summary"]
            ):
                check.edit(
                    status="completed",
                    conclusion=conclusion,
                    output=output,
                    actions=actions,
                )
        else:
            check = repo.create_check_run(
                name=CHECK,
                head_sha=pr.head.sha,
                status="completed",
                conclusion=conclusion,
                output=output,
                actions=actions,
            )
            check_id = check.id
            db.execute(
                "INSERT INTO pr_security_prompt(repository,pr,head_sha,base_ref,installation,check_id) "
                "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(repository,pr) DO UPDATE SET "
                "head_sha=excluded.head_sha,base_ref=excluded.base_ref,installation=excluded.installation,check_id=excluded.check_id",
                (repository, number, pr.head.sha, pr.base.ref, installation, check_id),
            )
        if not row or (button_id is None and comment_id is None) or exempt:
            pr_self_review.sync_check(repo, pr, exempt=exempt, reset=changed)
        if (exempt or failure) and comment_id is not None:
            set_review_reaction(repo, number, comment_id, "+1" if exempt else "-1")
        if exempt or failure or (button_id is None and comment_id is None):
            return True
        used = db.execute(
            "SELECT 1 FROM pr_security_job WHERE check_id=%s", (check_id,)
        ).fetchone()
        if used and button_id is not None:
            return True
        inserted = db.execute(
            "INSERT INTO pr_security_job(repository,pr,base_sha,head_sha,base_ref,installation,comment_id,command,check_id) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,'review',%s) ON CONFLICT DO NOTHING",
            (
                repository,
                number,
                pr.base.sha,
                pr.head.sha,
                pr.base.ref,
                installation,
                comment_id,
                None if used else check_id,
            ),
        )
        if comment_id is not None and inserted.rowcount:
            set_review_reaction(repo, number, comment_id, "eyes")
        return True


def refresh_job(job, actor: str) -> bool:
    repository = job["repository"]
    token = authenticated(
        job["installation"], repository, {"pull_requests": "read", "contents": "read"}
    )
    with Github(auth=Auth.Token(token), timeout=12) as github:
        repo = github.get_repo(repository, lazy=True)
        if not may_request(repo, actor) or current_pull(repo, job) is None:
            return False
    with connect() as db:
        db.execute(
            "UPDATE pr_security_job SET dirty=true,next_run=now() WHERE id=%s AND active AND NOT dirty",
            (job["id"],),
        )
    return True


def request_check_action(payload):
    rerequest = payload["action"] == "rerequested"
    if (
        not rerequest
        and payload.get("requested_action", {}).get("identifier")
        != REQUEST_ACTION["identifier"]
    ):
        return False
    repository = payload["repository"]["full_name"]
    check = payload["check_run"]
    if not re.fullmatch(r"team-monolith-product/[\w.-]+", repository):
        return False
    if check["name"] not in {CHECK, DEPLOY_CHECK}:
        return False
    installation = payload["installation"]["id"]
    actor = payload["sender"]["login"]
    key = (repository, installation, check["id"], check["head_sha"])
    if rerequest:
        if check.get("app", {}).get("id") != pr_self_review.DEPLOY_APP_ID:
            return False
        with connect() as db:
            job = db.execute(
                "SELECT * FROM pr_security_job WHERE repository=%s AND installation=%s AND check_id=%s AND head_sha=%s",
                key,
            ).fetchone()
        if job:
            expected = DEPLOY_CHECK if job["command"] == "deploy" else CHECK
            return (
                job["active"] and check["name"] == expected and refresh_job(job, actor)
            )
    if check["name"] != CHECK:
        return False
    with connect() as db:
        row = db.execute(
            "SELECT pr FROM pr_security_prompt WHERE repository=%s AND installation=%s AND check_id=%s AND head_sha=%s",
            key,
        ).fetchone()
    return bool(
        row
        and prepare_review(
            repository,
            row["pr"],
            installation,
            button_id=check["id"],
            actor=actor,
        )
    )


def refresh_requested_checks(event: str, payload: dict[str, Any]) -> bool:
    if event == "check_run" and payload.get("action") in {
        "requested_action",
        "rerequested",
    }:
        return request_check_action(payload)
    review_event = event == "pull_request_review" and payload.get("action") in {
        "submitted",
        "dismissed",
    }
    base_changed = (
        event == "pull_request"
        and payload.get("action") == "edited"
        and "base" in payload.get("changes", {})
    )
    notice = event == "pull_request" and (
        payload.get("action") in {"opened", "reopened", "synchronize"}
        or (
            payload.get("action") in {"labeled", "unlabeled"}
            and payload.get("label", {}).get("name", "").lower() == pr_self_review.LABEL
        )
    )
    if not (notice or review_event or base_changed):
        return False
    repository = payload["repository"]["full_name"]
    if not re.fullmatch(r"team-monolith-product/[\w.-]+", repository):
        return False
    pr = payload["pull_request"]
    if notice or base_changed:
        prepare_review(
            repository,
            pr["number"],
            payload["installation"]["id"],
            pushed_head=(
                pr["head"]["sha"] if payload["action"] == "synchronize" else None
            ),
        )
        if notice:
            return True
    with connect() as db:
        changed = db.execute(
            "UPDATE pr_security_job SET dirty=true, next_run=now(), generation=generation+1 "
            "WHERE active AND repository=%s AND pr=%s AND head_sha=%s AND installation=%s",
            (
                repository,
                pr["number"],
                pr["head"]["sha"],
                payload["installation"]["id"],
            ),
        )
        return changed.rowcount > 0


def authenticated(installation, repository, permissions):
    from app.github_deploy import app_auth, installation_token

    with GithubIntegration(auth=app_auth(), timeout=12) as app:
        return installation_token(app, installation, repository, permissions)


def may_request(repo, actor):
    return bool(actor) and repo.get_collaborator_permission(actor) in {
        "write",
        "maintain",
        "admin",
    }


def queue_request(installation: int, inputs: dict[str, str]) -> None:
    from app.github_deploy import report_failure

    repository = inputs["repository"]
    number = int(inputs["issue_number"])
    deploy = inputs["command"] == "deploy"
    if not deploy:
        prepare_review(
            repository,
            number,
            installation,
            comment_id=int(inputs["comment_id"]),
            actor=inputs["actor"],
        )
        return
    permissions = {"pull_requests": "read", "contents": "read"}
    token = authenticated(installation, repository, permissions)
    with Github(auth=Auth.Token(token), timeout=12) as github:
        repo = github.get_repo(repository, lazy=True)
        if not may_request(repo, inputs["actor"]):
            return
        pr = repo.get_pull(number)
        if pr.state != "open":
            return
        try:
            base = repo.get_branch("develop").commit.sha
        except UnknownObjectException as error:
            if error.status != 404:
                raise
            report_failure(
                installation, inputs, "couldn't find remote ref refs/heads/develop"
            )
            return
        enqueue(
            repository,
            number,
            base,
            pr.head.sha,
            installation,
            int(inputs["comment_id"]),
            inputs["command"],
        )


def has_approval(pr) -> bool:
    states = {}
    for entry in pr.get_reviews():
        if (
            entry.commit_id == pr.head.sha
            and entry.user is not None
            and entry.user.type == "User"
            and entry.user.id != pr.user.id
            and entry.state in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}
        ):
            states[entry.user.login] = entry.state
    return any(
        state == "APPROVED"
        and pr.base.repo.get_collaborator_permission(login)
        in {"write", "maintain", "admin"}
        for login, state in states.items()
    )


def update_job(job, changes: str, **values):
    with connect() as db:
        db.execute(
            "UPDATE pr_security_job SET " + changes + " WHERE " + IDENTITY,
            {**job, **values},
        )


def complete(job, *, active: bool):
    update_job(
        job,
        "active=%(active)s,dirty=(%(active)s AND generation<>%(generation)s),next_run=now(),attempts=0",
        active=active,
    )


def review_token(installation: int, repository: str, visibility: str) -> str:
    from app.github_deploy import app_auth, installation_token

    permissions = {"contents": "read", "pull_requests": "read"}
    with GithubIntegration(auth=app_auth(), timeout=12) as github:
        if visibility == "private":
            return github.get_access_token(installation, permissions).token
        return installation_token(github, installation, repository, permissions)


def judge(job, repo) -> tuple[bool, str]:
    try:
        token = review_token(job["installation"], job["repository"], repo.visibility)
        result = review_repository(
            job["repository"], job["pr"], job["base_sha"], job["head_sha"], token
        )
        return result.verdict == "pass", result.summary
    except ReviewUnavailable as error:
        return False, str(error)
    except Exception:
        if job["attempts"] < 1:
            raise
        LOG.exception("Terra review failed for %s#%s", job["repository"], job["pr"])
        return False, "재시도 후에도 AI 판정을 완료하지 못했습니다."


def current_pull(repo, job):
    pr = repo.get_pull(job["pr"])
    if pr.state != "open" or pr.head.sha != job["head_sha"]:
        return None
    if job["base_ref"] is not None and job["base_ref"] != pr.base.ref:
        return None
    try:
        base = (
            repo.get_branch("develop").commit.sha
            if job["command"] == "deploy"
            else pr.base.sha
        )
    except UnknownObjectException as error:
        if error.status != 404:
            raise
        return None
    return pr if base == job["base_sha"] else None


def previous_verdict(repo, job, check) -> tuple[bool, str] | None:
    with connect() as db:
        earlier = db.execute(
            "SELECT check_id FROM pr_security_job WHERE "
            + SAME_CHANGE
            + " AND check_id <> %(current)s ORDER BY check_id DESC",
            {**job, "current": check.id},
        ).fetchall()
    passed = None
    history = (repo.get_check_run(row["check_id"]) for row in earlier)
    for prior in chain((check,), history):
        if (
            prior.head_sha != job["head_sha"]
            or prior.app.id != pr_self_review.DEPLOY_APP_ID
        ):
            raise ValueError("Unexpected security check")
        if requires_peer(prior):
            return False, prior.output.summary
        if (
            passed is None
            and prior.status == "completed"
            and prior.conclusion == "success"
            and prior.output.title == AI_PASS
        ):
            passed = prior.output.summary
    return (True, passed) if passed is not None else None


def process(job) -> None:
    from app.github_deploy import execute

    repository = job["repository"]
    deploy = job["command"] == "deploy"
    comment_id = None if deploy else job["comment_id"]
    token = authenticated(
        job["installation"],
        repository,
        {
            "contents": "read",
            "checks": "write",
            "pull_requests": "write" if comment_id is not None else "read",
        },
    )
    with Github(auth=Auth.Token(token), timeout=15, per_page=100) as github:
        repo = github.get_repo(repository, lazy=True)

        check = repo.get_check_run(job["check_id"]) if job["check_id"] else None

        def cancel():
            if comment_id is not None:
                set_review_reaction(repo, job["pr"], comment_id, "-1")
            if check is not None and not requires_peer(check):
                check.edit(
                    status="completed",
                    conclusion="cancelled",
                    output={
                        "title": "검사 대상이 변경되었습니다.",
                        "summary": "현재 커밋에 새 검사 요청이 필요합니다.",
                    },
                )
            if not deploy and check is not None:
                prepare_review(
                    repository, job["pr"], job["installation"], replace_id=check.id
                )
            complete(job, active=False)

        pr = current_pull(repo, job)
        if pr is None:
            cancel()
            return
        if check is None:
            check = repo.create_check_run(
                name=DEPLOY_CHECK if deploy else CHECK,
                head_sha=job["head_sha"],
                status="in_progress",
                output=REVIEW_IN_PROGRESS,
                external_id=f"{job['pr']}/{job['comment_id']}/{job['base_sha']}/{job['head_sha']}",
            )
            update_job(job, "check_id=%(cid)s", cid=check.id)

        if not pr_self_review.is_renovate(pr):
            failure = preflight(repository, pr, token)
            if failure:
                if requires_peer(check):
                    prepare_review(repository, job["pr"], job["installation"])
                else:
                    check.edit(
                        status="completed",
                        conclusion="failure",
                        output=failure,
                        actions=[],
                    )
                if comment_id is not None:
                    set_review_reaction(repo, job["pr"], comment_id, "-1")
                complete(job, active=False)
                return

        if check.status == "completed" and check.output.title not in {
            REQUEST_TITLE,
            AI_PASS,
            PEER_PASS,
            NEEDS_PEER,
        }:
            cancel()
            return
        verdict = previous_verdict(repo, job, check)
        if verdict is None:
            if awaiting_request(check):
                check.edit(status="in_progress", actions=[], output=REVIEW_IN_PROGRESS)
            passed, summary = judge(job, repo)
        else:
            passed, summary = verdict

        pr = current_pull(repo, job)
        if pr is None:
            cancel()
            return
        approved = not passed and has_approval(pr)
        title = AI_PASS if passed else PEER_PASS if approved else NEEDS_PEER
        changed = check.status != "completed" or check.output.title != title
        check.edit(
            status="completed",
            conclusion="success" if passed or approved else "action_required",
            output={
                "title": title,
                "summary": summary[:60000],
                "text": REVIEW_NOTICE,
            },
            actions=[],
        )
        if changed and comment_id is not None:
            set_review_reaction(
                repo, job["pr"], comment_id, "+1" if passed or approved else "-1"
            )

        if deploy and (passed or approved):
            execute(
                job["installation"],
                {
                    "repository": repository,
                    "issue_number": str(job["pr"]),
                    "comment_id": str(job["comment_id"]),
                    "head_sha": job["head_sha"],
                    "target_sha": job["base_sha"],
                },
            )
            complete(job, active=False)
        else:
            complete(job, active=True)


def work_once() -> bool:
    with connect() as lock:
        lock.autocommit = True
        candidates = lock.execute(
            "SELECT * FROM pr_security_job WHERE active AND dirty AND next_run<=now() "
            "ORDER BY next_run, comment_id LIMIT 16"
        ).fetchall()
        for item in candidates:
            key = json.dumps([item[k] for k in ("repository", "pr")])
            if not lock.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS ok", (key,)
            ).fetchone()["ok"]:
                continue
            job = lock.execute(
                "SELECT * FROM pr_security_job WHERE "
                + IDENTITY
                + " AND dirty AND next_run<=now()",
                item,
            ).fetchone()
            if job is None:
                continue
            try:
                process(job)
            except Exception:
                LOG.exception(
                    "Security gate job failed for %s#%s", job["repository"], job["pr"]
                )
                update_job(
                    job, "attempts=attempts+1,next_run=now()+interval '30 seconds'"
                )
            return True
    return False


async def run_worker():
    while True:
        try:
            worked = await asyncio.to_thread(work_once)
        except Exception:
            LOG.exception("Security gate queue unavailable")
            worked = False
        if not worked:
            await asyncio.sleep(3)
