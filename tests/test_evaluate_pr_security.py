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


def simulate(monkeypatch, dataset, state, overrides=None, repeats=1):
    calls = []

    def review(case, token, bases):
        key = case["id"]
        calls.append(key)
        result = (overrides or {}).get(key, case["want"])
        if isinstance(result, list):
            result = result.pop(0)
        if isinstance(result, Exception):
            raise result
        return SimpleNamespace(verdict=result, summary="검사")

    monkeypatch.setattr(evaluation, "review_case", review)
    rows, updated = evaluation.run_evaluation(dataset, state, "", {}, repeats, 1)
    return calls, rows, updated


def initial():
    return {"sensitive": {str(i): 0 for i in range(20)}, "cursor": 0}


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
    assert len(second) == 20 and "20" in second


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
    with pytest.raises(ValueError):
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


def test_pr_uses_pinned_pair(monkeypatch):
    head = "b" * 40
    repo = Mock(return_value=SimpleNamespace(verdict="pass", summary="검사"))
    monkeypatch.setattr(evaluation.security, "review_repository", repo)
    case = {
        "id": "example",
        "repo": "example",
        "number": 1,
        "sha": head,
        "want": "pass",
    }
    (row,) = evaluation.evaluate(case, "token", {"example#1@" + head: "a" * 40}, 1)
    assert row["actual"] == "pass"
    repo.assert_called_once_with(
        "team-monolith-product/example", 1, "a" * 40, head, "token"
    )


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
    bases = tmp_path / "bases.json"
    bases.write_text("{}")
    state = tmp_path / "corpus_sensitive.json"
    state.write_text(json.dumps({"sensitive": {"0": 0, "1": 0}, "cursor": 0}))
    monkeypatch.setattr(
        evaluation.sys,
        "argv",
        ["evaluate", "--dataset", str(path), "--bases", str(bases)],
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
    assert first["calls"] == 10
    assert first["correct"] == 9
    assert first["estimated_usd"] == pytest.approx(0.00625)
    assert "4" in json.loads(state.read_text())["sensitive"]
    assert evaluation.main() == 1
    second = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert second["calls"] == 2
    assert second["skipped"] == 8
    assert json.loads(path.read_text()) == cases
