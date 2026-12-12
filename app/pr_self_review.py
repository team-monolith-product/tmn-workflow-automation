from github import GithubException, UnknownObjectException
from github.PullRequest import PullRequest
from github.Repository import Repository

CHECK = "자가 리뷰"
LABEL = "self-reviewed"
HELP = (
    "자가 리뷰를 마치고 필요한 수정 사항을 반영한 뒤 `self-reviewed` 라벨을 추가하세요."
)
RENOVATE_ID = 294194866
GITHUB_WEB_FLOW_ID = 19864447
DEPLOY_APP_ID = 5231745
EXEMPT = {"title": "Renovate 면제", "summary": "사내 Renovate 봇이 작성한 변경입니다."}


def is_renovate(pr: PullRequest) -> bool:
    if (
        pr.user.id != RENOVATE_ID
        or pr.user.type != "Bot"
        or not pr.head.repo
        or pr.head.repo.id != pr.base.repo.id
    ):
        return False
    commits = list(pr.get_commits())
    return (
        0 < len(commits) == pr.commits
        and commits[-1].sha == pr.head.sha
        and all(
            c.author is not None
            and c.author.id == RENOVATE_ID
            and c.committer is not None
            and c.committer.id == GITHUB_WEB_FLOW_ID
            and c.commit.verification.verified is True
            and len(c.parents) == 1
            for c in commits
        )
    )


def ensure_label(repo: Repository) -> None:
    try:
        repo.get_label(LABEL)
        return
    except UnknownObjectException:
        pass
    try:
        repo.create_label(LABEL, "0E8A16", "자가 리뷰 및 필요한 수정 사항 반영 완료")
    except GithubException as error:
        if error.status != 422:
            raise
        repo.get_label(LABEL)


def sync_check(
    repo: Repository, pr: PullRequest, *, exempt: bool, reset: bool, existing: bool
) -> None:
    labeled = any(label.name.lower() == LABEL for label in pr.labels)
    if reset and labeled:
        try:
            pr.remove_from_labels(LABEL)
        except UnknownObjectException:
            pass
        labeled = False
    if exempt:
        output = EXEMPT
    elif labeled:
        output = {"title": "자가 리뷰 완료", "summary": "자가 리뷰 및 수정 반영 완료"}
    else:
        output = {"title": "자가 리뷰 필요", "summary": HELP}
    conclusion = "success" if exempt or labeled else "action_required"
    external_id = f"self-review/{pr.number}"
    if existing:
        for check in repo.get_commit(pr.head.sha).get_check_runs(check_name=CHECK):
            if check.external_id == external_id and check.app.id == DEPLOY_APP_ID:
                if (
                    check.conclusion != conclusion
                    or check.output.title != output["title"]
                ):
                    check.edit(status="completed", conclusion=conclusion, output=output)
                return
    if not exempt and not labeled:
        ensure_label(repo)
    repo.create_check_run(
        name=CHECK,
        head_sha=pr.head.sha,
        status="completed",
        conclusion=conclusion,
        output=output,
        external_id=external_id,
    )
