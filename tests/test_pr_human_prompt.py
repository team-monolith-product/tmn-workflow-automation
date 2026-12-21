from unittest.mock import Mock

from app import pr_human_prompt


def test_only_actions_committer_is_exempt():
    actions = "41898282+github-actions[bot]@users.noreply.github.com"
    human = "dev@example.org"
    commits = []
    for index, (author, committer) in enumerate(
        [
            (human, actions),
            (actions, human),
            (human, "other[bot]@users.noreply.github.com"),
        ],
        1,
    ):
        commit = Mock(sha=str(index) * 40)
        commit.commit.message = "Update version"
        commit.commit.author.email = author
        commit.commit.committer.email = committer
        commits.append(commit)
    pr = Mock(commits=len(commits))
    pr.head.sha = commits[-1].sha
    pr.get_commits.return_value = commits
    result = pr_human_prompt.failure("org/repo", pr, "")
    assert result["summary"].splitlines()[0] == "대상 커밋: 2222222, 3333333"
