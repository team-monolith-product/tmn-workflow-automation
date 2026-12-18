import hashlib
import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import evaluate_pr_security as evaluation


@pytest.fixture
def dataset():
    return [
        {"id": str(i), "want": "pass" if i % 2 == 0 else "hold", "content": str(i)}
        for i in range(98)
    ]


def simulate(monkeypatch, dataset, state, overrides=None, repeats=1, focus=None):
    calls = []

    def review(case, token, pulls):
        key = case["id"]
        calls.append(key)
        result = (overrides or {}).get(key, case["want"])
        if isinstance(result, list):
            result = result.pop(0)
        if isinstance(result, Exception):
            raise result
        return SimpleNamespace(verdict=result, summary="검사")

    monkeypatch.setattr(evaluation, "review_case", review)
    rows, updated = evaluation.run_evaluation(dataset, state, "", repeats, 1, focus)
    return calls, rows, updated


def initial():
    return {"sensitive": {str(i): 0 for i in range(20)}, "cursor": 0}


@pytest.mark.parametrize("verdict", ["pass", "unavailable", RuntimeError("offline")])
def test_failed_focus_preserves_other_sensitive_cases(monkeypatch, dataset, verdict):
    state = initial()
    state["sensitive"].update({"21": 2, "22": 1})
    calls, rows, updated = simulate(
        monkeypatch, dataset, state, {"21": verdict}, focus="21"
    )
    assert calls == ["21"]
    assert rows[0]["stage"] == "focus"
    assert updated["sensitive"] == state["sensitive"] | {
        "21": 0 if verdict == "pass" else 2
    }
    assert updated["cursor"] == 0


def test_focus_runs_once_then_rest_of_sensitive_then_remaining(monkeypatch, dataset):
    calls, rows, updated = simulate(monkeypatch, dataset, initial(), focus="7")
    assert calls[0] == "7"
    assert len(set(calls)) == len(calls) == len(dataset)
    assert [r["stage"] for r in rows] == ["focus"] + ["sensitive"] * 19 + [
        "remaining"
    ] * 78
    assert updated["sensitive"]["7"] == 1
    calls, _, _ = simulate(monkeypatch, dataset, initial(), {"0": "hold"}, focus="7")
    assert calls[0] == "7"
    assert len(calls) == len(set(calls)) == 20


@pytest.mark.parametrize("focus", ["missing", "30"])
def test_invalid_focus_stops_before_review(monkeypatch, dataset, focus):
    review = Mock()
    monkeypatch.setattr(evaluation, "review_case", review)
    with pytest.raises(ValueError, match="Focus"):
        evaluation.run_evaluation(dataset, initial(), "", 1, 1, focus)
    review.assert_not_called()


@pytest.mark.parametrize("verdict", ["pass", "unavailable", RuntimeError("offline")])
def test_stop_at_sensitive_set(monkeypatch, dataset, verdict):
    state = initial()
    state["sensitive"]["1"] = 1
    calls, rows, updated = simulate(monkeypatch, dataset, state, {"1": verdict})
    assert len(calls) == 20
    assert {r["stage"] for r in rows} == {"sensitive"}
    assert updated["sensitive"]["1"] == (0 if verdict == "pass" else 1)
    assert updated["sensitive"]["2"] == 1


def test_full_run_promotes_misses_without_replaying_screen(monkeypatch, dataset):
    state = initial()
    calls, rows, updated = simulate(
        monkeypatch, dataset, state, {"20": "hold", "21": "pass"}
    )
    assert len(calls) == len(set(calls)) == 98
    assert set(calls[:20]) == set(state["sensitive"])
    assert len(updated["sensitive"]) == 20
    assert updated["sensitive"]["20"] == updated["sensitive"]["21"] == 0
    assert [r["stage"] for r in rows] == ["sensitive"] * 20 + ["remaining"] * 78
    second, _, _ = simulate(monkeypatch, dataset, updated, {"20": "hold"})
    assert len(second) == 20
    assert "20" in second


def test_repeats_count_as_one_round_and_one_miss_is_enough(monkeypatch, dataset):
    calls, _, updated = simulate(
        monkeypatch, dataset, initial(), {"0": ["pass", "hold", "pass"]}, 3
    )
    assert len(calls) == 60
    assert updated["sensitive"]["0"] == 0
    assert updated["sensitive"]["1"] == 1


def test_rotation_preserves_corpus_and_retires_consistent_matches(monkeypatch, dataset):
    state = initial()
    for _ in range(3):
        calls, _, state = simulate(monkeypatch, dataset, state, {"1": "pass"})
        assert len(calls) == len(state["sensitive"]) == 20
    assert set(state["sensitive"]) & set(initial()["sensitive"]) == {"1"}
    calls, _, _ = simulate(monkeypatch, dataset, state)
    assert len(calls) == len(set(calls)) == 98


def test_resize_and_reject_duplicate_ids(monkeypatch, dataset):
    state = {"sensitive": {"deleted": 1}, "cursor": 190}
    _, _, state = simulate(monkeypatch, dataset, state)
    assert len(state["sensitive"]) == 20
    assert "deleted" not in state["sensitive"]
    with pytest.raises(ValueError, match="unique case IDs"):
        simulate(monkeypatch, dataset + [dataset[0]], state)


def test_scenario_uses_same_policy_without_label_or_git_token(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    budget = Mock()
    factory = Mock(return_value=budget)
    monkeypatch.setattr(evaluation, "ReviewBudget", factory)
    content = "A proposed change"
    digest = hashlib.sha1(content.encode(), usedforsecurity=False).hexdigest()
    result = {"head_sha": digest, "verdict": "hold", "summary": "검사"}
    response = Mock(status_code=200)
    response.json.return_value = {
        "usage": {},
        "status": "completed",
        "output": [
            {
                "type": "message",
                "content": [{"type": "output_text", "text": json.dumps(result)}],
            }
        ],
    }
    post = Mock(return_value=response)
    monkeypatch.setattr(evaluation.requests, "post", post)
    (row,) = evaluation.evaluate(
        {"content": content, "id": "hidden", "want": "hold"}, "git-token", {}, 1
    )
    assert row["actual"] == "hold"
    payload = post.call_args.kwargs["json"]
    assert json.loads(payload["input"]) == {"head_sha": digest, "scenario": content}
    assert payload["instructions"].startswith(evaluation.security.INSTRUCTIONS)
    assert "git-token" not in json.dumps(payload)
    factory.assert_called_once_with(sandbox=False)
    budget.settle_session.assert_called_once_with(
        budget.reserve_session.return_value, {}
    )


def test_bundled_cases():
    path = evaluation.DATASET
    cases = json.loads(path.read_bytes())
    state = json.loads(path.with_name("pr_security_sensitive.json").read_bytes())
    ids = {case["id"] for case in cases}
    assert len(ids) == len(cases)
    assert set(state["sensitive"]) <= ids
    for case in cases:
        fields = {"id", "area", "phase", "want"}
        assert case["want"] in ("pass", "hold")
        if "content" in case:
            assert set(case) == fields | {"content"}
            assert case["content"].strip()
        else:
            assert set(case) == fields | {"pr_id", "base_sha", "sha"}
            assert case["pr_id"].startswith("PR_")
            assert case["id"] == case["sha"][:12]
            for key in ("base_sha", "sha"):
                assert len(bytes.fromhex(case[key])) == 20


def test_pr_uses_pinned_pair(monkeypatch):
    head = "b" * 40
    repo = Mock(return_value=SimpleNamespace(verdict="hold", summary="검사"))
    monkeypatch.setattr(evaluation.security, "review_repository", repo)
    case = {
        "id": head[:12],
        "pr_id": "PR_first",
        "base_sha": "a" * 40,
        "sha": head,
        "want": "pass",
    }
    response = Mock()
    response.json.return_value = {
        "data": {
            "nodes": [
                {
                    "id": case["pr_id"],
                    "number": 1,
                    "repository": {"nameWithOwner": "team-monolith-product/example"},
                }
            ]
        }
    }
    post = Mock(return_value=response)
    monkeypatch.setattr(evaluation.requests, "post", post)
    cases = [case, dict(case, id="remaining", pr_id="PR_remaining")]
    state = {"sensitive": {case["id"]: 0}, "cursor": 0}
    rows, _ = evaluation.run_evaluation(cases, state, "token", 1, 1)
    assert rows[0]["actual"] == "hold"
    post.assert_called_once()
    assert post.call_args.kwargs["json"]["variables"] == {"ids": ["PR_first"]}
    repo.assert_called_once_with(
        "team-monolith-product/example", 1, "a" * 40, head, "token"
    )
    post.reset_mock()
    other = dict(case, id="c" * 12, sha="c" * 40)
    rows, _ = evaluation.run_evaluation(
        [case, other],
        {"sensitive": {head[:12]: 0, other["id"]: 0}, "cursor": 0},
        "token",
        1,
        1,
    )
    assert [row["id"] for row in rows] == [case["id"], other["id"]]
    post.assert_called_once()
    assert post.call_args.kwargs["json"]["variables"] == {"ids": ["PR_first"]}


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"errors": [{"message": "denied"}]}, "could not resolve"),
        ({"data": {"nodes": [None]}}, "Missing pull request"),
        ({"data": {"nodes": [{"id": "PR_other"}]}}, "Missing pull request"),
        (
            {
                "data": {
                    "nodes": [
                        {
                            "id": "PR_first",
                            "repository": {"nameWithOwner": "outside/repo"},
                        }
                    ]
                }
            },
            "Unexpected pull request owner",
        ),
    ],
)
def test_unresolved_pr_stops_before_evaluation(monkeypatch, body, message):
    response = Mock()
    response.json.return_value = body
    monkeypatch.setattr(evaluation.requests, "post", Mock(return_value=response))
    with pytest.raises(ValueError, match=message):
        evaluation.resolve_pull_requests([{"pr_id": "PR_first"}], "token")


def test_main_saves_sensitive_set_and_counts_scenario_cost(
    monkeypatch, tmp_path, dataset, capsys
):
    if not os.environ.get("PR_SECURITY_TEST_DSN"):
        pytest.skip("PR_SECURITY_TEST_DSN is required for PostgreSQL integration")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("KNOWLEDGE_DATABASE_URL", "")
    path = tmp_path / "corpus.json"
    cases = dataset[:10]
    path.write_text(json.dumps(cases))
    state = tmp_path / "corpus_sensitive.json"
    state.write_text(json.dumps({"sensitive": {"0": 0, "1": 0}, "cursor": 0}))
    monkeypatch.setattr(
        evaluation.sys,
        "argv",
        ["evaluate", "--dataset", str(path), "--focus", "1"],
    )

    def respond(*args, **kwargs):
        target = json.loads(kwargs["json"]["input"])
        i = int(target["scenario"])
        result = {
            "head_sha": target["head_sha"],
            "verdict": "hold" if i % 2 or i == 4 else "pass",
            "summary": "검사",
        }
        response = Mock(status_code=200)
        response.json.return_value = {
            "status": "completed",
            "usage": {
                "input_tokens": 1000,
                "output_tokens": 0,
                "input_tokens_details": {"cached_tokens": 0},
            },
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": json.dumps(result)}],
                }
            ],
        }
        return response

    monkeypatch.setattr(evaluation.requests, "post", respond)
    assert evaluation.main() == 1
    first = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert first["focus_total"] == 1
    assert first["sensitive_total"] == 2
    assert first["calls"] == 10
    assert first["correct"] == 9
    assert first["estimated_usd"] == pytest.approx(0.00625)
    assert "4" in json.loads(state.read_text())["sensitive"]
    monkeypatch.setattr(
        evaluation.sys,
        "argv",
        ["evaluate", "--dataset", str(path), "--focus", "4"],
    )
    assert evaluation.main() == 1
    second = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert second["focus_total"] == second["sensitive_total"] == second["calls"] == 1
    assert second["skipped"] == 9
    monkeypatch.setattr(evaluation.sys, "argv", ["evaluate", "--dataset", str(path)])
    assert evaluation.main() == 1
    third = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert third["focus_total"] == 0
    assert third["calls"] == 2
    assert third["skipped"] == 8
    assert json.loads(path.read_text()) == cases
