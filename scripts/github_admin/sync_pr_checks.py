"""배포 후 기존 열린 PR의 보안 검사와 자가 리뷰 상태를 동기화합니다."""

from github import Auth, Github, GithubIntegration

from app.github_deploy import app_auth
from app.pr_security import prepare_review

ORG = "team-monolith-product"


def main() -> None:
    with GithubIntegration(auth=app_auth(), timeout=12) as app:
        installation = app.get_org_installation(ORG).id
        token = app.get_access_token(installation, {"pull_requests": "read"}).token
    with Github(auth=Auth.Token(token), timeout=12) as github:
        targets = [
            (issue.repository_url.rsplit("/", 1)[-1], issue.number)
            for issue in github.search_issues(f"org:{ORG} is:pr is:open")
        ]
    for name, number in targets:
        repository = f"{ORG}/{name}"
        if prepare_review(repository, number, installation):
            print(f"{repository}#{number}")


if __name__ == "__main__":
    main()
