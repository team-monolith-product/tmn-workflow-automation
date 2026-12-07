"""
GitHub API 관련 서비스 레이어입니다.
"""

import os

# PyGithub 라이브러리에서 필요한 클래스 임포트
from github import Auth, Github, GithubIntegration


def get_github_client() -> Github:
    with GithubIntegration(
        auth=Auth.AppAuth(
            os.environ["DEPLOY_APP_CLIENT_ID"], os.environ["DEPLOY_APP_PRIVATE_KEY"]
        )
    ) as app:
        installation = app.get_org_installation("team-monolith-product")
        return app.get_github_for_installation(installation.id)
