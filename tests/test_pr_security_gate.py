import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app import pr_security
from service.db import connect
from service.review_budget import BudgetExhausted, ReviewBudget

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


def test_budget_is_shared_atomic_and_settlement_is_idempotent(database, monkeypatch):
    import service.review_budget as module

    ceiling = (
        module.SANDBOX_SESSION_CENTS * module.NANODOLLARS_PER_CENT
        + module.SANDBOX_NANODOLLARS
    )
    monkeypatch.setattr(module, "MONTHLY_NANODOLLARS", 2 * ceiling)
    budget = ReviewBudget()

    def reservation(_):
        try:
            return budget.reserve_session()
        except BudgetExhausted:
            return None

    with ThreadPoolExecutor(6) as pool:
        calls = [c for c in pool.map(reservation, range(8)) if c]
    assert len(calls) == 2
    usage = {
        "input_tokens": 1000,
        "output_tokens": 0,
        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 1000},
    }
    for _ in range(2):
        budget.settle_session(calls[0], usage)
    with connect() as db:
        assert (
            db.execute("SELECT nanodollars FROM pr_security_spend").fetchone()[
                "nanodollars"
            ]
            == ceiling + module.SANDBOX_NANODOLLARS + 625_000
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


def test_sandbox_session_uses_the_shared_review_budget(database, monkeypatch):
    import service.review_budget as module

    ceiling = (
        module.SANDBOX_SESSION_CENTS * module.NANODOLLARS_PER_CENT
        + module.SANDBOX_NANODOLLARS
    )
    monkeypatch.setattr(module, "MONTHLY_NANODOLLARS", ceiling)
    budget = ReviewBudget()
    session = budget.reserve_session()
    with pytest.raises(BudgetExhausted):
        budget.reserve_session()
    budget.settle_session(
        session,
        {
            "input_tokens": 1000,
            "output_tokens": 0,
            "input_tokens_details": {"cached_tokens": 0},
        },
    )
    with connect() as db:
        cost = db.execute("SELECT reserved,billed FROM pr_security_call").fetchone()
    assert cost["reserved"] == ceiling
    assert cost["billed"] == module.SANDBOX_NANODOLLARS + 625_000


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
        notify.assert_called_once_with(REPO, 5, 9)


def test_peer_review_without_request_cannot_start_a_judgment(database):
    assert not pr_security.refresh_requested_checks("pull_request_review", event())
    assert not pr_security.work_once()


@pytest.fixture
def gate(database, monkeypatch):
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
    repo.get_branch.return_value.commit.sha = BASE
    repo.get_collaborator_permission.return_value = "write"
    pr = repo.get_pull.return_value
    pr.state = "open"
    pr.base.ref = "main"
    pr.base.sha = BASE
    pr.head.sha = HEAD
    pr.user.id = 2
    pr.base.repo.get_collaborator_permission.return_value = "write"
    pr.get_reviews.return_value = []
    checks = {}

    def create(**kwargs):
        check = Mock(id=len(checks) + 1, status=kwargs["status"])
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
    return SimpleNamespace(repo=repo, pr=pr, model=model, deploy=deploy, checks=checks)


def peer_review(pr):
    pr.get_reviews.return_value = [
        SimpleNamespace(
            commit_id=HEAD,
            user=SimpleNamespace(id=3, login="peer", type="User"),
            state="APPROVED",
        )
    ]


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
    pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 45, "review")
    assert pr_security.work_once()
    peer_review(gate.pr)
    assert pr_security.refresh_requested_checks("pull_request_review", event())
    assert pr_security.work_once()
    assert gate.checks[1].conclusion == "success"
    gate.pr.get_reviews.return_value = []
    assert pr_security.refresh_requested_checks(
        "pull_request_review", event("dismissed")
    )
    assert pr_security.work_once()
    assert gate.checks[1].conclusion == "action_required"
    gate.deploy.assert_not_called()
    gate.model.assert_called_once()


def test_each_command_even_on_identical_head_gets_fresh_review(gate):
    target = "c" * 40
    gate.repo.get_branch.return_value.commit.sha = target
    for n, command in enumerate(["review", "review", "deploy", "deploy"]):
        pr_security.enqueue(
            REPO, 5, target if command == "deploy" else BASE, HEAD, 9, 45 + n, command
        )
        assert pr_security.work_once()
    assert gate.model.call_count == 4
    assert [c.args[2] for c in gate.model.call_args_list] == [
        BASE,
        BASE,
        target,
        target,
    ]
    assert [c.kwargs["name"] for c in gate.repo.create_check_run.call_args_list] == [
        pr_security.CHECK
    ] * 2 + ["Deploy security review"] * 2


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


def test_fresh_pr_review_publishes_pass_after_a_held_check(gate):
    from service.pr_security_review import CommitSecurityReview

    inputs = {
        "repository": REPO,
        "issue_number": "5",
        "comment_id": "45",
        "actor": "dev",
        "command": "review",
    }
    pr_security.queue_request(9, inputs)
    assert pr_security.work_once()
    assert gate.checks[1].conclusion == "action_required"

    gate.model.return_value = CommitSecurityReview(
        head_sha=HEAD,
        verdict="pass",
        summary="Access remains limited.",
    )
    pr_security.queue_request(9, {**inputs, "comment_id": "46"})
    assert pr_security.work_once()

    assert gate.model.call_count == 2
    assert gate.checks[1].conclusion == "action_required"
    assert gate.checks[2].status == "completed"
    assert gate.checks[2].conclusion == "success"
    assert gate.checks[2].output.title == pr_security.AI_PASS
    gate.deploy.assert_not_called()


def test_fresh_pass_does_not_bypass_held_change_via_deploy(gate):
    from service.pr_security_review import CommitSecurityReview

    pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 45, "review")
    assert pr_security.work_once()
    gate.model.return_value = CommitSecurityReview(
        head_sha=HEAD,
        verdict="pass",
        summary="Access remains limited.",
    )
    pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 46, "deploy")
    assert pr_security.work_once()
    assert gate.model.call_count == 2
    assert gate.checks[2].conclusion == "action_required"
    gate.deploy.assert_not_called()
    peer_review(gate.pr)
    pr_security.refresh_requested_checks("pull_request_review", event())
    while pr_security.work_once():
        pass
    gate.deploy.assert_called_once()
    assert gate.model.call_count == 2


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


def test_placeholder_button_and_result_share_one_check(gate):
    for action in ("opened", "opened", "synchronize", "reopened"):
        assert pr_security.refresh_requested_checks("pull_request", event(action))
    create = gate.repo.create_check_run
    create.assert_called_once()
    args = create.call_args.kwargs
    assert args["actions"] == [pr_security.REQUEST_ACTION]
    assert len(args["actions"][0]["identifier"]) <= 20
    assert args["output"]["title"] == pr_security.REQUEST_TITLE
    assert pr_security.REVIEW_COMMAND in args["output"]["summary"]
    assert args["conclusion"] == "action_required" and args["head_sha"] == HEAD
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
    assert gate.checks[1].edit.call_args.kwargs["actions"] == []
    peer_review(gate.pr)
    assert pr_security.refresh_requested_checks("pull_request_review", event())
    assert pr_security.work_once()
    assert gate.checks[1].conclusion == "success"
    gate.model.assert_called_once()
    create.assert_called_once()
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
    gate.model.assert_called_once()
    gate.repo.create_check_run.assert_called_once()


def test_old_button_never_requests_review_for_new_commit(gate):
    assert pr_security.refresh_requested_checks("pull_request", event("opened"))
    gate.pr.head.sha = "d" * 40
    assert not pr_security.refresh_requested_checks("check_run", button())
    assert pr_security.refresh_requested_checks(
        "pull_request", event("synchronize", gate.pr.head.sha)
    )
    assert not pr_security.refresh_requested_checks("check_run", button())
    assert not pr_security.work_once()
    assert gate.repo.create_check_run.call_count == 2
    assert pr_security.refresh_requested_checks(
        "check_run", button(2, gate.pr.head.sha)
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
    assert gate.checks[2].output.title == pr_security.REQUEST_TITLE
    assert not pr_security.work_once()
    assert not pr_security.refresh_requested_checks("check_run", button())
    assert pr_security.refresh_requested_checks("check_run", button(2))


@pytest.mark.parametrize("command", ["review", "deploy"])
def test_outside_comment_cannot_spend_budget_or_deploy(gate, command):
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


@pytest.mark.parametrize("verdict", ["pass", "hold", "unavailable"])
def test_check_publishes_terra_summary(gate, verdict):
    from service.pr_security_review import CommitSecurityReview

    summary = "The server-side authorization relevant to this change is described here."
    gate.model.return_value = CommitSecurityReview(
        head_sha=HEAD, verdict=verdict, summary=summary
    )

    pr_security.enqueue(REPO, 5, BASE, HEAD, 9, 45, "review")
    assert pr_security.work_once()
    check = gate.checks[1]
    assert check.output.summary == summary
    assert check.conclusion == ("success" if verdict == "pass" else "action_required")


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
