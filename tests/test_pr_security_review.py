import json
from unittest.mock import Mock

import pytest

from service import pr_security_review as security

HEAD = "a" * 40


def body(verdict="pass", findings=None):
    return {
        "status": "completed",
        "service_tier": "flex",
        "usage": {
            "input_tokens": 100,
            "output_tokens": 30,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        },
        "output": [
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": json.dumps(
                            {
                                "verdict": verdict,
                                "findings": findings or [],
                                "summary": "Terra review conclusion.",
                            }
                        ),
                    }
                ],
            }
        ],
    }


def responses(monkeypatch, result):
    counter, completed = Mock(), Mock()
    counter.json.return_value = {"input_tokens": 100}
    completed.json.return_value = result
    post = Mock(side_effect=[counter, completed] * 5)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(security.requests, "post", post)
    return post


def test_count_reserve_and_settle(monkeypatch):
    budget = Mock()
    post = responses(monkeypatch, body())
    result = security.review(HEAD, "proposed change", "existing policy", budget)
    assert result.head_sha == HEAD and result.verdict == "pass"
    assert result.summary == "Terra review conclusion."
    count, call = post.call_args_list[:2]
    assert len(post.call_args_list) == 8
    assert [
        inv.kwargs["json"]["reasoning"]["effort"] for inv in post.call_args_list[1::2]
    ] == ["medium", "high", "medium", "medium"]
    assert count.args[0].endswith("/input_tokens")
    payload = call.kwargs["json"]
    assert payload["model"] == "gpt-6.1-terra" and payload["store"] is False
    assert payload["service_tier"] == "flex" and "existing policy" in payload["input"]
    assert budget.reserve.call_count == 4
    assert budget.settle.call_count == 4
    budget.settle.assert_called_with(budget.reserve.return_value, body()["usage"], True)


@pytest.mark.parametrize(
    "result",
    [
        body("hold"),
        body("pass", [{"file": "x", "line": 1, "impact": "risk"}]),
        {"status": "incomplete", "output": [], "usage": body()["usage"]},
    ],
)
def test_incomplete_or_inconsistent_cannot_pass(monkeypatch, result):
    responses(monkeypatch, result)
    with pytest.raises((ValueError, security.ReviewUnavailable)):
        security.review(HEAD, "diff", "", Mock())


@pytest.mark.parametrize("sha,diff", [("bad", "change"), (HEAD, "")])
def test_invalid_input_is_never_billed(sha, diff):
    budget = Mock()
    with pytest.raises(ValueError):
        security.review(sha, diff, "", budget)
    budget.reserve.assert_not_called()


def test_new_request_reads_unchanged_parts_again(monkeypatch):
    monkeypatch.setattr(security, "DIRECT_BYTES", 1)
    budget = Mock()
    calls = []

    def model(instructions, material, schema, budget, limit, **options):
        calls.append((schema, material))
        if schema is security.Evidence:
            return security.Evidence(facts=material)
        return security.SecurityVerdict(
            verdict="pass", findings=[], summary="Change is safe."
        )

    monkeypatch.setattr(security, "model_call", model)
    first = "diff --git a/one b/one\n+first\n"
    second = "diff --git a/two b/two\n+second\n"
    security.review(HEAD, first + second, "", budget)
    security.review("b" * 40, first + second.replace("second", "changed"), "", budget)
    assert [s for s, _ in calls].count(security.Evidence) == 4
    assert [s for s, _ in calls].count(security.SecurityVerdict) == 8
    assert "first" in calls[-1][1] and "changed" in calls[-1][1]


def test_no_silent_partial_review(monkeypatch):
    monkeypatch.setattr(security, "DIRECT_BYTES", 1)
    monkeypatch.setattr(security, "MAX_NEW_BYTES", 30)
    budget = Mock()
    with pytest.raises(security.ReviewUnavailable):
        security.review(HEAD, "test\n" + "a" * 100, "", budget)
    budget.reserve.assert_not_called()


def test_one_large_source_line_is_reviewed_without_losing_bytes():
    line = "+" + "가1234567" * 18000 + "final marker\n"
    chunks = list(security.parts("diff --git a/a b/a\n" + line))
    assert len(chunks) > 1
    assert "".join(chunk.split("\n", 2)[2] for chunk in chunks) == line
    assert max(len(chunk.encode()) for chunk in chunks) <= security.PART_BYTES


@pytest.mark.parametrize(
    "sequence,outcome",
    [
        (["pass", "hold", "hold"], "hold"),
        (["hold", "pass", "pass", "pass", "pass"], "pass"),
        (["pass", "pass", "pass", "hold", "hold"], "hold"),
    ],
)
def test_repeated_decisions_require_corroboration(monkeypatch, sequence, outcome):
    finding = security.SecurityFinding(
        file="rules", line=2, impact="recipient gained access"
    )
    model = Mock(
        side_effect=[
            security.SecurityVerdict(
                verdict=v,
                findings=[finding] if v == "hold" else [],
                summary=f"Conclusion for {v}.",
            )
            for v in sequence
        ]
    )
    monkeypatch.setattr(security, "model_call", model)
    result = security.review(HEAD, "complete change", "", Mock())
    assert result.verdict == outcome
    assert result.summary == f"Conclusion for {outcome}."
    assert model.call_count == len(sequence)
    assert all(call.args[1] == "complete change" for call in model.call_args_list)
