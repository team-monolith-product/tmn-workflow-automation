import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call
from uuid import uuid4

import psycopg
import pytest
from github import GithubException
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app import agents_policy, pr_human_prompt, pr_security, pr_self_review
from service.db import connect

ROOT = Path(__file__).resolve().parents[1]
HEAD = "b" * 40
BASE = "a" * 40
REPO = "team-monolith-product/example"


@pytest.fixture
def database(monkeypatch):
    dsn = os.getenv("PR_SECURITY_TEST_DSN")
    if not dsn:
        pytest.skip("PR_SECURITY_TEST_DSN is required for PostgreSQL integration")
    schema = "security_test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            monkeypatch.setenv(
                "KNOWLEDGE_DATABASE_URL",
                make_conninfo(dsn, options="-c search_path=" + schema),
            )
            with connect() as db:
                db.execute(
                    (ROOT / "migrations/knowledge/008_pr_security.sql").read_text()
                )
            yield
        finally:
            admin.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
            )


def test_delivery_replay_and_distinct_request(database):
    for command, comment in [
        ("review", 45),
        ("review", 45),
        ("deploy", 46),
        ("review", 47),
    ]:
        pr_security.enqueue(REPO, 5, BASE, HEAD, 9, comment, command)
    with connect() as db:
        assert db.execute("select count(*) n from pr_security_job").fetchone()["n"] == 3


def test_review_approval_is_current_and_human():
    pr = Mock()
    pr.head.sha = HEAD
    pr.user.id = 5
    pr.base.repo.get_collaborator_permission.return_value = "read"

    def r(user, state="APPROVED", sha=HEAD, kind="User"):
        return SimpleNamespace(
            commit_id=sha,
            user=SimpleNamespace(id=user, login=str(user), type=kind),
            state=state,
        )

    pr.get_reviews.return_value = [
        r(5),
        r(8, sha=BASE),
        r(22, kind="Bot"),
        r(4),
        r(4, "DISMISSED"),
    ]
    assert not pr_security.has_approval(pr)
    pr.get_reviews.return_value.append(r(12))
    assert not pr_security.has_approval(pr)
    pr.base.repo.get_collaborator_permission.return_value = "write"
    assert pr_security.has_approval(pr)


def event(action="submitted", head=HEAD):
    return {
        "repository": {"full_name": REPO},
        "action": action,
        "installation": {"id": 9},
        "pull_request": {"number": 5, "base": {"sha": BASE}, "head": {"sha": head}},
    }


@pytest.mark.parametrize(
    "action", ["opened", "reopened", "synchronize", "edited", "ready_for_review"]
)
def test_push_and_open_never_queue_reviews(action, monkeypatch):
    notify = Mock()
    monkeypatch.setattr(pr_security, "prepare_review", notify)
    should_notify = action in {"opened", "reopened", "synchronize"}
    assert (
        pr_security.refresh_requested_checks("pull_request", event(action))
        == should_notify
    )
    if should_notify:
        notify.assert_called_once_with(
            REPO, 5, 9, pushed_head=HEAD if action == "synchronize" else None
        )


def test_peer_review_without_request_cannot_start_a_judgment(database):
    assert not pr_security.refresh_requested_checks("pull_request_review", event())
    assert not pr_security.work_once()


@pytest.fixture
def github_gate(monkeypatch):
    from app import github_deploy
    from service.pr_security_review import CommitSecurityReview

    connection = Mock()
    client = Mock()
    client.__enter__ = Mock(return_value=connection)
    client.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(pr_security, "Github", lambda **kw: client)
    monkeypatch.setattr(pr_security, "authenticated", lambda *args: "opaque")
    monkeypatch.setattr(pr_security, "review_token", lambda *args: "read-only-token")
    hold = CommitSecurityReview(
        head_sha=HEAD,
        verdict="hold",
        summary="The change sends the record to an additional recipient.",
    )
    model = Mock(return_value=hold)
    monkeypatch.setattr(pr_security, "review_repository", model)
    deploy = Mock()
    monkeypatch.setattr(github_deploy, "execute", deploy)
    repo = connection.get_repo.return_value
    comment = repo.get_issue.return_value.get_comment.return_value
    comment.get_reactions.return_value = []
    comment.create_reaction.return_value.user.id = 123
    repo.get_branch.return_value.commit.sha = BASE
    repo.get_collaborator_permission.return_value = "write"
    pr = repo.get_pull.return_value
    pr.state = "open"
    pr.number = 5
    pr.labels = []
    pr.base.ref = "main"
    pr.base.sha = BASE
    pr.head.sha = HEAD
    pr.user.id = 2
    pr.commits = 1
    pr.get_commits.side_effect = lambda: [make_commit(pr.head.sha)]
    pr.base.repo.get_collaborator_permission.return_value = "write"
    pr.get_reviews.return_value = []
    checks = {}

    def create(**kwargs):
        check = Mock(id=len(checks) + 1, status=kwargs["status"])
        check.external_id = kwargs.get("external_id")
        check.head_sha = kwargs["head_sha"]
        check.app.id = pr_self_review.DEPLOY_APP_ID
        check.output = SimpleNamespace(**kwargs.get("output", {}))
        check.conclusion = kwargs.get("conclusion")

        def edit(**values):
            check.status = values["status"]
            check.output = SimpleNamespace(**values.get("output", {}))
            check.conclusion = values.get("conclusion")

        check.edit.side_effect = edit
        checks[check.id] = check
        return check

    repo.create_check_run.side_effect = create
    repo.get_check_run.side_effect = checks.__getitem__
    repo.get_commit.return_value.get_check_runs.side_effect = lambda **kwargs: [
        check for check in checks.values() if check.head_sha == pr.head.sha
    ]
    return SimpleNamespace(
        repo=repo, pr=pr, model=model, deploy=deploy, checks=checks, comment=comment
    )


@pytest.fixture
def gate(database, github_gate):
    return github_gate


@pytest.fixture
def prompt(github_gate, monkeypatch):
    from contextlib import nullcontext

    db = Mock()
    row = None

    def execute(statement, params):
        nonlocal row
        if statement.startswith("SELECT check_id,head_sha"):
            return Mock(fetchone=Mock(return_value=row))
        if statement.startswith("INSERT INTO pr_security_prompt"):
            row = dict(head_sha=params[2], base_ref=params[3], check_id=params[5])
        elif "pr_security_job" in statement:
            pytest.fail("A check update must not queue a security review")
        return None

    db.execute.side_effect = execute
    monkeypatch.setattr(pr_security, "connect", lambda: nullcontext(db))
    return github_gate


def make_commit(sha, message="Change assets\n\nHuman Prompt: 수정해줘"):
    commit = Mock(sha=sha, parents=[BASE])
    commit.commit.message = message
    return commit


def renovate(pr):
    pr.user.id = pr_self_review.RENOVATE_ID
    pr.user.type = "Bot"
    pr.head.repo.id = pr.base.repo.id = 1
    pr.commits = 1
    commit = make_commit(pr.head.sha, "Update dependency")
    commit.author.id = pr_self_review.RENOVATE_ID
    commit.committer.id = pr_self_review.GITHUB_WEB_FLOW_ID
    commit.commit.verification.verified = True
    pr.get_commits.side_effect = None
    pr.get_commits.return_value = [commit]
    return commit


def test_renovate_passes_both_checks_without_a_job(prompt):
    renovate(prompt.pr)
    assert pr_security.refresh_requested_checks("pull_request", event("opened"))
    assert [c.kwargs["name"] for c in prompt.repo.create_check_run.call_args_list] == [
        pr_security.CHECK,
        pr_self_review.CHECK,
    ]
    assert prompt.repo.create_check_run.call_args_list[0].kwargs["actions"] == []
    assert pr_security.prepare_review(REPO, 5, 9, comment_id=44, actor="dev")
    prompt.comment.create_reaction.assert_called_once_with("+1")
    assert len(prompt.checks) == 2
    for check in prompt.checks.values():
        assert check.conclusion == "success"
        assert check.output.title == "Renovate 면제"
    prompt.repo.create_label.assert_not_called()
    prompt.model.assert_not_called()
    prompt.deploy.assert_not_called()


def test_renovate_updates_existing_pending_checks(prompt):
    renovate(prompt.pr)
    assert pr_security.prepare_review(REPO, 5, 9)
    prompt.checks[1].output.title = pr_security.REQUEST_TITLE
    prompt.checks[1].conclusion = "action_required"
    del prompt.checks[2]
    assert pr_security.prepare_review(REPO, 5, 9)
    assert prompt.checks[1].conclusion == prompt.checks[2].conclusion == "success"
    assert prompt.checks[1].edit.call_args.kwargs["actions"] == []


@pytest.mark.parametrize(
    "case",
    [
        "other_bot",
        "fork",
        "unsigned",
        "committer",
        "author",
        "missing",
        "stale",
        "mixed",
    ],
)
def test_only_verified_renovate_changes_are_exempt(prompt, case, monkeypatch):
    pr = prompt.pr
    commit = renovate(pr)
    if case == "other_bot":
        pr.user.id = 55
    elif case == "fork":
        pr.head.repo.id = 2
    elif case == "unsigned":
        commit.commit.verification.verified = False
    elif case == "committer":
        commit.committer.id = 55
    elif case == "author":
        commit.author = None
    elif case == "missing":
        pr.commits = 2
    elif case == "stale":
        commit.sha = BASE
    elif case == "mixed":
        pr.commits = 2
        pr.get_commits.return_value.insert(0, make_commit("f" * 40))
    monkeypatch.setattr(
        pr_human_prompt,
        "git_messages",
        lambda *args: [(pr.head.sha, "dev@example.com", "Update dependency")]
        * pr.commits,
    )
    assert pr_security.prepare_review(REPO, 5, 9)
    assert prompt.checks[1].conclusion == "failure"
    assert prompt.checks[2].conclusion == "action_required"


def test_human_push_to_renovate_branch_requires_both_checks(prompt):
    commit = renovate(prompt.pr)
    assert pr_security.prepare_review(REPO, 5, 9)
    prompt.pr.head.sha = commit.sha = "d" * 40
    commit.author.id = 8
    assert pr_security.refresh_requested_checks(
        "pull_request", event("synchronize", commit.sha)
    )
    assert prompt.checks[3].conclusion == "failure"
    assert prompt.checks[4].conclusion == "action_required"


def test_self_review_label_tracks_current_head_independently(prompt):
    from github import UnknownObjectException

    prompt.repo.get_label.side_effect = UnknownObjectException(404, {}, {})
    assert pr_security.refresh_requested_checks("pull_request", event("opened"))
    prompt.repo.create_label.assert_called_once()
    check = prompt.checks[2]
    assert check.conclusion == "action_required"
    assert "반영" in check.output.summary
    assert "gh pr" not in check.output.summary
    label = {"name": "self-reviewed"}
    assert not pr_security.refresh_requested_checks(
        "pull_request", {**event("labeled"), "label": {"name": "other"}}
    )
    prompt.pr.labels = [SimpleNamespace(**label)]
    assert pr_security.refresh_requested_checks(
        "pull_request", {**event("labeled"), "label": label}
    )
    assert check.conclusion == "success"
    prompt.pr.labels = []
    assert pr_security.refresh_requested_checks(
        "pull_request", {**event("unlabeled"), "label": label}
    )
    assert check.conclusion == "action_required"
    prompt.pr.labels = [SimpleNamespace(**label)]
    prompt.pr.head.sha = "c" * 40
    assert pr_security.refresh_requested_checks(
        "pull_request", event("synchronize", prompt.pr.head.sha)
    )
    assert prompt.checks[4].conclusion == "action_required"
    assert pr_security.refresh_requested_checks(
        "pull_request", {**event("labeled"), "label": label}
    )
    assert pr_security.refresh_requested_checks(
        "pull_request", event("synchronize", prompt.pr.head.sha)
    )
    prompt.pr.remove_from_labels.assert_called_once_with("self-reviewed")
    assert prompt.checks[4].conclusion == "success"
    assert len(prompt.checks) == 4
    prompt.checks[1].edit.assert_not_called()
    prompt.checks[3].edit.assert_not_called()


@pytest.mark.parametrize("has_security_prompt", [False, True])
def test_backfill_clears_labels_without_a_self_review_check(
    prompt, has_security_prompt
):
    if has_security_prompt:
        assert pr_security.prepare_review(REPO, 5, 9)
        del prompt.checks[2]

    label = {"name": "self-reviewed"}
    prompt.pr.labels = [SimpleNamespace(**label)]
    prompt.pr.remove_from_labels.side_effect = lambda *_: prompt.pr.labels.clear()
    assert pr_security.prepare_review(REPO, 5, 9)
    check = prompt.checks[2]
    assert check.conclusion == "action_required"
    assert pr_security.refresh_requested_checks("pull_request", event("synchronize"))
    assert check.conclusion == "action_required"

    prompt.pr.labels = [SimpleNamespace(**label)]
    assert pr_security.refresh_requested_checks(
        "pull_request", {**event("labeled"), "label": label}
    )
    assert pr_security.refresh_requested_checks("pull_request", event("synchronize"))
    assert check.conclusion == "success"
    prompt.pr.remove_from_labels.assert_called_once_with("self-reviewed")


def peer_review(pr):
    pr.get_reviews.return_value = [
        SimpleNamespace(
            commit_id=HEAD,
            user=SimpleNamespace(id=3, login="peer", type="User"),
            state="APPROVED",
        )
    ]


def test_managed_prefix_is_checked_before_ai_and_deployment(gate):
    pr = gate.pr
    pr.base.repo.fork = False
    pr.base.repo.default_branch = pr.base.ref
    pr.base.repo.owner.login = REPO.split("/", maxsplit=1)[0]
    pr.changed_files = 1
    pr.get_files.return_value = [
        SimpleNamespace(filename="AGENTS.md", previous_filename=None)
    ]
    text = agents_policy.render("v1", "")
    base = dict(text=text, byteSize=len(text), isTruncated=False, isBinary=False)
    files = {"base": base, "head": None, "override": None}
    pr.base.repo.requester.graphql_query.return_value = {}, {
        "data": {"repository": files}
    }
    assert pr_security.prepare_review(REPO, 5, 9)
    assert gate.checks[1].output.title == agents_policy.TITLE
    peer_review(pr)
    pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 45, "deploy")
    assert pr_security.work_once()
    gate.model.assert_not_called()
    gate.deploy.assert_not_called()
    files["head"] = base
    assert pr_security.prepare_review(REPO, 5, 9)
    assert gate.checks[1].output.title == pr_security.REQUEST_TITLE


def test_missing_prompts_are_reported_together_before_requesting_review(prompt):
    pr = prompt.pr
    pr.get_commits.side_effect = None
    pr.get_commits.return_value = [
        make_commit("1" * 40, "Human Prompt: only in subject"),
        make_commit("2" * 40, "Title\n\nDetails\nHuman Prompt: 첫 줄\n둘째 줄"),
        make_commit("3" * 40, "Title\n\nHuman Prompt:  \n\t"),
        make_commit("4" * 40, "Title\r\n\r\nHuman Prompt:\r\n작업 요청"),
        make_commit(HEAD, "Title\n\nMissing Human Prompt: inline"),
    ]
    pr.commits = len(pr.get_commits.return_value)
    assert pr_security.refresh_requested_checks("pull_request", event("opened"))
    check = prompt.checks[1]
    assert check.conclusion == "failure"
    assert check.output.title == "❌ Human Prompt 누락"
    assert check.output.summary.startswith("대상 커밋: 1111111, 3333333, bbbbbbb\n")
    assert "모든 ai 파일이 중앙을 기준점으로 삼도록 통일해줘." in check.output.summary
    assert prompt.repo.create_check_run.call_args_list[0].kwargs["actions"] == []
    assert pr_security.prepare_review(REPO, 5, 9, comment_id=44, actor="dev")
    prompt.comment.create_reaction.assert_called_once_with("-1")
    check.edit.assert_not_called()
    pr.head.sha = "d" * 40
    pr.get_commits.return_value = [make_commit(pr.head.sha)]
    pr.commits = 1
    assert pr_security.refresh_requested_checks(
        "pull_request", event("synchronize", pr.head.sha)
    )
    assert prompt.checks[3].output.title == pr_security.REQUEST_TITLE


def test_all_commits_beyond_the_pr_api_limit_are_checked(prompt, monkeypatch):
    pr = prompt.pr
    messages = [
        (f"{i:07x}" + "0" * 33, "dev@example.com", "No prompt") for i in range(7000)
    ]
    messages.append((HEAD, "dev@example.com", "Missing as well"))
    pr.commits = len(messages)
    monkeypatch.setattr(pr_human_prompt, "git_messages", lambda *args: messages)
    assert pr_security.prepare_review(REPO, 5, 9)
    pr.get_commits.assert_not_called()
    output = prompt.checks[1].output
    assert len(output.summary.encode()) < 65536
    assert output.summary.splitlines()[0] == "대상 커밋: " + ", ".join(
        sha[:7] for sha, _, _ in messages[:-1]
    )
    assert output.text == f"대상 커밋 (계속): {HEAD[:7]}"


@pytest.mark.parametrize("command", ["deploy", "review"])
def test_missing_prompt_blocks_queued_work_even_with_approval(gate, command):
    peer_review(gate.pr)
    gate.pr.get_commits.side_effect = lambda: [make_commit(HEAD, "Missing")]
    pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 45, command)
    assert pr_security.work_once()
    assert gate.checks[1].conclusion == "failure"
    assert gate.checks[1].output.title == pr_human_prompt.TITLE
    assert not pr_security.refresh_requested_checks("pull_request_review", event())
    assert not pr_security.work_once()
    gate.model.assert_not_called()
    gate.deploy.assert_not_called()


@pytest.mark.parametrize("command", ["review", "deploy"])
def test_missing_prompt_after_base_change_preserves_peer_requirement(gate, command):
    from service.pr_security_review import CommitSecurityReview

    if command == "review":
        assert pr_security.prepare_review(REPO, 5, 9, comment_id=45, actor="dev")
    else:
        pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 45, "deploy")
    assert pr_security.work_once()
    held = gate.checks[1]
    assert held.output.title == pr_security.NEEDS_PEER

    gate.pr.base.sha = "c" * 40
    if command == "deploy":
        gate.pr.base.ref = "release"
    gate.pr.commits = 2
    gate.pr.get_commits.side_effect = lambda: [
        make_commit("d" * 40, "Missing"),
        make_commit(HEAD),
    ]
    edited = {**event("edited"), "changes": {"base": {}}}
    assert pr_security.refresh_requested_checks("pull_request", edited)
    assert pr_security.work_once()
    assert any(
        check.conclusion == "failure" and check.output.title == pr_human_prompt.TITLE
        for check in gate.checks.values()
    )
    gate.model.assert_called_once()
    gate.deploy.assert_not_called()

    gate.pr.base.ref = "main"
    gate.pr.base.sha = BASE
    gate.pr.commits = 1
    gate.pr.get_commits.side_effect = lambda: [make_commit(HEAD)]
    pr_security.refresh_requested_checks("pull_request", edited)
    gate.model.return_value = CommitSecurityReview(
        head_sha=HEAD, verdict="pass", summary="Access remains limited."
    )
    pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 46, "deploy")
    assert pr_security.work_once()
    gate.deploy.assert_not_called()
    assert held.output.title == pr_security.NEEDS_PEER
    assert gate.checks[len(gate.checks)].output.title == pr_security.NEEDS_PEER
    peer_review(gate.pr)
    assert pr_security.refresh_requested_checks("pull_request_review", event())
    assert pr_security.work_once()
    gate.deploy.assert_called_once()


def test_held_deploy_resumes_only_after_current_peer_approval(gate):
    pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 45, "deploy")
    assert pr_security.work_once()
    check = gate.checks[1]
    assert check.conclusion == "action_required"
    gate.deploy.assert_not_called()
    peer_review(gate.pr)
    assert pr_security.refresh_requested_checks("pull_request_review", event())
    assert pr_security.work_once()
    gate.model.assert_called_once()
    assert check.conclusion == "success"
    gate.repo.get_issue.assert_not_called()
    gate.deploy.assert_called_once_with(
        9,
        {
            "repository": REPO,
            "issue_number": "5",
            "head_sha": HEAD,
            "comment_id": "45",
            "target_sha": BASE,
        },
    )
    pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 45, "deploy")
    assert not pr_security.work_once()


def test_merge_approval_can_be_dismissed_without_model_or_deployment(gate):
    assert pr_security.prepare_review(REPO, 5, 9, comment_id=45, actor="dev")
    gate.repo.get_issue.assert_called_once_with(5)
    gate.repo.get_issue.return_value.get_comment.assert_called_once_with(45)
    gate.comment.create_reaction.assert_called_once_with("eyes")
    gate.comment.get_reactions.return_value = [
        Mock(id=1, content="eyes", user=Mock(id=123)),
        Mock(id=2, content="eyes", user=Mock(id=456)),
        Mock(id=3, content="heart", user=Mock(id=123)),
        Mock(id=4, content="-1", user=Mock(id=123)),
    ]
    assert pr_security.work_once()
    gate.comment.delete_reaction.assert_called_once_with(1)
    gate.comment.get_reactions.return_value = [
        Mock(id=4, content="-1", user=Mock(id=123)),
        Mock(id=5, content="-1", user=Mock(id=456)),
    ]
    peer_review(gate.pr)
    assert pr_security.refresh_requested_checks("pull_request_review", event())
    assert pr_security.work_once()
    assert gate.checks[1].conclusion == "success"
    gate.comment.delete_reaction.assert_called_with(4)
    gate.comment.get_reactions.return_value = [
        Mock(id=6, content="+1", user=Mock(id=123))
    ]
    gate.pr.get_reviews.return_value = []
    assert pr_security.refresh_requested_checks(
        "pull_request_review", event("dismissed")
    )
    assert pr_security.work_once()
    assert gate.checks[1].conclusion == "action_required"
    assert gate.comment.create_reaction.call_args_list == [
        call("eyes"),
        call("-1"),
        call("+1"),
        call("-1"),
    ]
    assert gate.comment.delete_reaction.call_args_list == [call(1), call(4), call(6)]
    gate.deploy.assert_not_called()
    gate.model.assert_called_once()


def test_cancelled_comment_review_marks_the_request(gate):
    assert pr_security.prepare_review(REPO, 5, 9, comment_id=45, actor="dev")
    gate.pr.head.sha = "c" * 40
    assert pr_security.work_once()
    assert gate.comment.create_reaction.call_args_list == [call("eyes"), call("-1")]
    gate.model.assert_not_called()


def test_deleted_comment_does_not_block_or_repeat_review(gate):
    gate.comment.create_reaction.side_effect = GithubException(404, {}, {})
    assert pr_security.prepare_review(REPO, 5, 9, comment_id=45, actor="dev")
    assert pr_security.work_once()
    assert gate.checks[1].conclusion == "action_required"
    assert not pr_security.work_once()
    gate.model.assert_called_once()


def test_repeated_requests_share_one_review_per_base_and_head(gate):
    target = "c" * 40
    gate.repo.get_branch.return_value.commit.sha = target
    for n, command in enumerate(["review", "review", "deploy", "deploy"]):
        pr_security.enqueue(
            REPO, 5, target if command == "deploy" else BASE, HEAD, 9, 45 + n, command
        )
        assert pr_security.work_once() == (n != 3)
    assert gate.model.call_count == 2
    assert [c.args[2] for c in gate.model.call_args_list] == [BASE, target]
    assert [c.kwargs["name"] for c in gate.repo.create_check_run.call_args_list] == [
        pr_security.CHECK
    ] * 2 + [pr_security.DEPLOY_CHECK]
    peer_review(gate.pr)
    assert pr_security.refresh_requested_checks("pull_request_review", event())
    while pr_security.work_once():
        pass
    gate.deploy.assert_called_once()
    assert gate.model.call_count == 2


@pytest.mark.parametrize("changed", ["head", "target"])
def test_obsolete_deploy_does_not_start_review(gate, changed):
    pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 45, "deploy")
    if changed == "head":
        gate.pr.head.sha = "d" * 40
    else:
        gate.repo.get_branch.return_value.commit.sha = "d" * 40
    assert pr_security.work_once()
    gate.model.assert_not_called()
    gate.deploy.assert_not_called()


def test_push_during_review_cannot_publish_success_or_deploy(gate):
    def move(*args, **kwargs):
        gate.pr.head.sha = "c" * 40
        return gate.model.return_value

    gate.model.side_effect = move
    pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 45, "deploy")
    assert pr_security.work_once()
    assert gate.checks[1].conclusion == "cancelled"
    assert not pr_security.work_once()
    gate.deploy.assert_not_called()


@pytest.mark.parametrize("command", ["review", "deploy"])
@pytest.mark.parametrize("verdict", ["pass", "hold", "unavailable"])
def test_identical_change_reuses_result_across_requests(gate, command, verdict):
    gate.model.return_value.verdict = verdict
    assert pr_security.prepare_review(REPO, 5, 9, comment_id=45, actor="dev")
    assert pr_security.work_once()
    inputs = dict(
        repository=REPO, issue_number="5", comment_id="46", actor="dev", command=command
    )
    pr_security.queue_request(9, inputs)
    assert pr_security.work_once()
    first, second = gate.checks[1], gate.checks[3]
    assert second.output.summary == first.output.summary
    assert second.output.title == first.output.title
    assert second.conclusion == ("success" if verdict == "pass" else "action_required")
    if verdict != "pass":
        gate.deploy.assert_not_called()
        peer_review(gate.pr)
        assert pr_security.refresh_requested_checks("pull_request_review", event())
        while pr_security.work_once():
            pass
    assert gate.deploy.call_count == int(command == "deploy")
    gate.model.assert_called_once()


@pytest.mark.parametrize("command", ["review", "deploy"])
def test_request_pins_current_head_and_uses_its_own_destination(gate, command):
    target = "c" * 40
    gate.repo.get_branch.return_value.commit.sha = target
    inputs = {
        "repository": REPO,
        "issue_number": "5",
        "comment_id": "56",
        "actor": "dev",
        "command": command,
    }
    pr_security.queue_request(9, inputs)
    assert pr_security.work_once()
    gate.model.assert_called_once_with(
        REPO, 5, target if command == "deploy" else BASE, HEAD, "read-only-token"
    )
    if command == "review":
        gate.repo.get_branch.assert_not_called()
    gate.deploy.assert_not_called()


def button(check_id=1, head=HEAD, installation=9):
    return {
        "sender": {"login": "dev"},
        "action": "requested_action",
        "repository": {"full_name": REPO},
        "installation": {"id": installation},
        "requested_action": {"identifier": pr_security.REQUEST_ACTION["identifier"]},
        "check_run": {
            "id": check_id,
            "name": pr_security.CHECK,
            "head_sha": head,
            "pull_requests": [],
        },
    }


def rerequest(name=pr_security.CHECK, **fields):
    payload = button()
    payload.pop("requested_action")
    payload["action"] = "rerequested"
    payload["check_run"].update(name=name, app={"id": pr_self_review.DEPLOY_APP_ID})
    payload["check_run"].update(fields)
    return pr_security.refresh_requested_checks("check_run", payload)


def test_rerequest_starts_pending_check_and_refreshes_approval(gate):
    assert pr_security.prepare_review(REPO, 5, 9)
    assert rerequest()
    assert rerequest()
    assert pr_security.work_once()
    assert not pr_security.work_once()
    assert gate.checks[1].output.title == pr_security.NEEDS_PEER
    peer_review(gate.pr)
    assert rerequest()
    assert pr_security.work_once()
    assert gate.checks[1].output.title == pr_security.PEER_PASS
    gate.pr.get_reviews.return_value = []
    assert rerequest()
    assert pr_security.work_once()
    assert gate.checks[1].output.title == pr_security.NEEDS_PEER
    gate.model.assert_called_once()
    gate.deploy.assert_not_called()


def test_rerequest_deploy_checks_identity_permission_and_pinned_pair(gate):
    pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 45, "deploy")
    assert pr_security.work_once()
    name = pr_security.DEPLOY_CHECK
    assert not rerequest()
    assert not rerequest(name, app={"id": 32})
    assert not rerequest(name, id=99)
    assert not rerequest(name, head_sha="c" * 40)
    gate.pr.head.sha = "b" * 39 + "a"
    assert not rerequest(name)
    gate.pr.head.sha = HEAD
    gate.repo.get_collaborator_permission.return_value = "read"
    assert not rerequest(name)
    gate.repo.get_collaborator_permission.return_value = "write"
    gate.repo.get_branch.return_value.commit.sha = "d" * 40
    assert not rerequest(name)
    gate.repo.get_branch.return_value.commit.sha = BASE
    assert not pr_security.work_once()
    assert rerequest(name)
    assert pr_security.work_once()
    gate.deploy.assert_not_called()
    assert gate.checks[1].output.title == pr_security.NEEDS_PEER
    peer_review(gate.pr)
    assert rerequest(name)
    assert pr_security.work_once()
    assert not rerequest(name)
    assert not pr_security.work_once()
    gate.deploy.assert_called_once()
    gate.model.assert_called_once()


def test_same_change_queued_during_review_uses_first_result(gate):
    def concurrent_request(*args):
        pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 46, "deploy")
        assert not pr_security.work_once()
        return gate.model.return_value

    gate.model.side_effect = concurrent_request
    pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 45, "review")
    assert pr_security.work_once()
    assert pr_security.work_once()
    gate.model.assert_called_once()
    gate.deploy.assert_not_called()


def test_previous_peer_approval_cannot_be_reused_after_dismissal(gate):
    peer_review(gate.pr)
    pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 45, "review")
    assert pr_security.work_once()
    assert gate.checks[1].output.title == pr_security.PEER_PASS
    gate.pr.get_reviews.return_value = []
    pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 46, "deploy")
    assert pr_security.work_once()
    assert gate.checks[2].output.title == pr_security.NEEDS_PEER
    gate.deploy.assert_not_called()
    gate.model.assert_called_once()


def test_refresh_updates_request_help_once_without_starting_a_review(prompt):
    assert pr_security.prepare_review(REPO, 5, 9)
    check = prompt.checks[1]
    check.output.summary = "기존 안내"
    assert pr_security.prepare_review(REPO, 5, 9)
    assert pr_security.prepare_review(REPO, 5, 9)
    check.edit.assert_called_once()
    assert check.output.summary == pr_security.REQUEST_HELP
    assert check.edit.call_args.kwargs["actions"] == [pr_security.REQUEST_ACTION]
    prompt.model.assert_not_called()


def test_placeholder_button_and_result_share_one_check(gate):
    for action in ("opened", "opened", "synchronize", "reopened"):
        assert pr_security.refresh_requested_checks("pull_request", event(action))
    create = gate.repo.create_check_run
    assert create.call_count == 2
    args = create.call_args_list[0].kwargs
    assert args["actions"] == [pr_security.REQUEST_ACTION]
    assert len(args["actions"][0]["identifier"]) <= 20
    assert args["output"]["title"] == pr_security.REQUEST_TITLE
    assert pr_security.REVIEW_COMMAND in args["output"]["summary"]
    assert pr_security.REVIEW_NOTICE in args["output"]["summary"]
    assert "/deploy" in args["output"]["summary"]
    assert args["conclusion"] == "action_required"
    assert args["head_sha"] == HEAD
    assert not pr_security.work_once()
    gate.model.assert_not_called()
    assert not pr_security.refresh_requested_checks(
        "check_run", button(installation=89)
    )
    assert not pr_security.refresh_requested_checks("check_run", button(check_id=999))
    for _ in range(2):
        assert pr_security.refresh_requested_checks("check_run", button())
    assert pr_security.work_once()
    assert not pr_security.work_once()
    gate.model.assert_called_once()
    assert [c.kwargs["status"] for c in gate.checks[1].edit.call_args_list] == [
        "in_progress",
        "completed",
    ]
    assert gate.checks[1].output.title == pr_security.NEEDS_PEER
    assert (
        gate.checks[1].edit.call_args_list[0].kwargs["output"]
        == pr_security.REVIEW_IN_PROGRESS
    )
    assert gate.checks[1].edit.call_args.kwargs["actions"] == []
    assert pr_security.prepare_review(REPO, 5, 9)
    assert gate.checks[1].output.title == pr_security.NEEDS_PEER
    peer_review(gate.pr)
    assert pr_security.refresh_requested_checks("pull_request_review", event())
    assert pr_security.work_once()
    assert gate.checks[1].conclusion == "success"
    gate.model.assert_called_once()
    assert create.call_count == 2
    gate.repo.get_issue.assert_not_called()


def test_comment_uses_button_check_when_webhooks_arrive_out_of_order(gate):
    inputs = {
        "repository": REPO,
        "issue_number": "5",
        "comment_id": "56",
        "actor": "dev",
        "command": "review",
    }
    pr_security.queue_request(9, inputs)
    assert pr_security.refresh_requested_checks("pull_request", event("opened"))
    assert pr_security.refresh_requested_checks("check_run", button())
    pr_security.queue_request(9, inputs)
    assert pr_security.work_once()
    assert not pr_security.work_once()
    assert gate.comment.create_reaction.call_args_list == [call("eyes"), call("-1")]
    gate.model.assert_called_once()
    assert gate.repo.create_check_run.call_count == 2


def test_old_button_never_requests_review_for_new_commit(gate):
    assert pr_security.refresh_requested_checks("pull_request", event("opened"))
    gate.pr.head.sha = "d" * 40
    assert not pr_security.refresh_requested_checks("check_run", button())
    assert pr_security.refresh_requested_checks(
        "pull_request", event("synchronize", gate.pr.head.sha)
    )
    assert not pr_security.refresh_requested_checks("check_run", button())
    assert not pr_security.work_once()
    assert gate.repo.create_check_run.call_count == 4
    assert pr_security.refresh_requested_checks(
        "check_run", button(3, gate.pr.head.sha)
    )
    assert pr_security.work_once()
    gate.model.assert_called_once_with(
        REPO, 5, BASE, gate.pr.head.sha, "read-only-token"
    )


def test_base_can_advance_before_click_and_moving_during_review_restores_button(gate):
    assert pr_security.refresh_requested_checks("pull_request", event("opened"))
    gate.pr.base.sha = "c" * 40
    assert pr_security.refresh_requested_checks("check_run", button())

    def advance(*args, **kwargs):
        gate.pr.base.sha = "d" * 40
        return gate.model.return_value

    gate.model.side_effect = advance
    assert pr_security.work_once()
    assert gate.checks[1].conclusion == "cancelled"
    assert gate.checks[3].output.title == pr_security.REQUEST_TITLE
    assert not pr_security.work_once()
    assert not pr_security.refresh_requested_checks("check_run", button())
    assert pr_security.refresh_requested_checks("check_run", button(3))


@pytest.mark.parametrize("command", ["review", "deploy"])
def test_outside_comment_cannot_request_review_or_deploy(gate, command):
    gate.repo.get_collaborator_permission.return_value = "read"
    pr_security.queue_request(
        9,
        {
            "repository": REPO,
            "issue_number": "5",
            "comment_id": "10",
            "actor": "visitor",
            "command": command,
        },
    )
    assert not pr_security.work_once()
    gate.deploy.assert_not_called()
    gate.model.assert_not_called()
    gate.repo.get_issue.assert_not_called()


@pytest.mark.parametrize("command", ["review", "deploy"])
@pytest.mark.parametrize("verdict", ["pass", "hold", "unavailable"])
def test_check_publishes_terra_summary(gate, verdict, command):
    from service.pr_security_review import CommitSecurityReview

    summary = "The server-side authorization relevant to this change is described here."
    gate.model.return_value = CommitSecurityReview(
        head_sha=HEAD, verdict=verdict, summary=summary
    )

    pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 45, command)
    assert pr_security.work_once()
    check = gate.checks[1]
    assert (
        gate.repo.create_check_run.call_args.kwargs["output"]
        == pr_security.REVIEW_IN_PROGRESS
    )
    assert check.output.summary == summary
    assert check.output.text == pr_security.REVIEW_NOTICE
    assert check.conclusion == ("success" if verdict == "pass" else "action_required")
    if command == "review":
        gate.comment.create_reaction.assert_called_once_with(
            "+1" if verdict == "pass" else "-1"
        )


@pytest.mark.parametrize("visibility", ["public", "private"])
def test_review_token_is_read_only_and_respects_repository_visibility(
    monkeypatch, visibility
):
    from app import github_deploy

    github = Mock()
    github.get_access_token.return_value.token = "review-token"
    integration = Mock()
    integration.__enter__ = Mock(return_value=github)
    integration.__exit__ = Mock(return_value=False)
    scoped = Mock(return_value="review-token")
    monkeypatch.setattr(
        pr_security, "GithubIntegration", Mock(return_value=integration)
    )
    monkeypatch.setattr(github_deploy, "app_auth", Mock())
    monkeypatch.setattr(github_deploy, "installation_token", scoped)

    assert pr_security.review_token(9, REPO, visibility) == "review-token"
    permissions = {"contents": "read", "pull_requests": "read"}
    if visibility == "private":
        github.get_access_token.assert_called_once_with(9, permissions)
        scoped.assert_not_called()
    else:
        scoped.assert_called_once_with(github, 9, REPO, permissions)
        github.get_access_token.assert_not_called()
