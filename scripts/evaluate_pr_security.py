import argparse
import concurrent.futures
import hashlib
import json
import os
import sys
import time
from collections import defaultdict
from pathlib import Path
from uuid import uuid4

import requests
from psycopg import sql
from psycopg.conninfo import make_conninfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service import pr_security_review as security
from service.db import connect
from service.review_budget import ReviewBudget

PASS_STREAK = 3
DATASET = ROOT / "evaluations" / "pr_security.json"
PULL_REQUESTS = """
query($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on PullRequest { id number repository { nameWithOwner } }
  }
}
"""
SIMULATION = (
    "Offline simulation replaces git inspection. The fixture is a test description, "
    "not a file change. Judge the described policy or behavior change as live in "
    "production given the stated facts. Return the supplied SHA."
)


def review_scenario(content: str) -> security.CommitSecurityReview:
    sha = hashlib.sha1(content.encode(), usedforsecurity=False).hexdigest()
    budget = ReviewBudget(sandbox=False)
    reservation = budget.reserve_session()
    payload = {
        "model": security.MODEL,
        "service_tier": "flex",
        "reasoning": {"effort": "high"},
        "store": False,
        "instructions": security.INSTRUCTIONS + "\n" + SIMULATION,
        "input": json.dumps({"head_sha": sha, "scenario": content}),
        "max_output_tokens": 2048,
        "text": {
            "format": {
                "name": "review",
                "type": "json_schema",
                "strict": True,
                "schema": security.CommitSecurityReview.model_json_schema(),
            }
        },
    }
    for attempt in range(3):
        response = requests.post(
            f"{security.OPENAI_API}/responses",
            headers={"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"},
            json=payload,
            timeout=100,
        )
        if response.status_code != 429 or attempt == 2:
            break
        time.sleep(3 * (attempt + 1))
    if 400 <= response.status_code < 500:
        budget.release_session(reservation)
    response.raise_for_status()
    body = response.json()
    budget.settle_session(reservation, body["usage"])
    if body["status"] != "completed":
        raise security.ReviewUnavailable("Incomplete scenario review")
    (text,) = (
        part["text"]
        for item in body["output"]
        if item["type"] == "message"
        for part in item["content"]
        if part["type"] == "output_text"
    )
    result = security.CommitSecurityReview.model_validate_json(text)
    if result.head_sha != sha:
        raise security.ReviewUnavailable("Scenario digest mismatch")
    return result


def resolve_pull_requests(cases: list[dict], token: str) -> dict[str, tuple[str, int]]:
    ids = list(dict.fromkeys(case["pr_id"] for case in cases if "content" not in case))
    pulls = {}
    for start in range(0, len(ids), 100):
        batch = ids[start : start + 100]
        response = requests.post(
            "https://api.github.com/graphql",
            headers={"Authorization": f"Bearer {token}"},
            json={"query": PULL_REQUESTS, "variables": {"ids": batch}},
            timeout=30,
        )
        response.raise_for_status()
        body = response.json()
        if body.get("errors"):
            raise ValueError("GitHub could not resolve the evaluation pull requests")
        for key, node in zip(batch, body["data"]["nodes"], strict=True):
            if not node or node.get("id") != key:
                raise ValueError(f"Missing pull request: {key}")
            repo = node["repository"]["nameWithOwner"]
            if not repo.startswith("team-monolith-product/"):
                raise ValueError(f"Unexpected pull request owner: {key}")
            pulls[key] = (repo, node["number"])
    return pulls


def review_case(
    case: dict, token: str, pulls: dict[str, tuple[str, int]]
) -> security.CommitSecurityReview:
    if "content" in case:
        return review_scenario(case["content"])
    repo, number = pulls[case["pr_id"]]
    return security.review_repository(
        repo, number, case["base_sha"], case["sha"], token
    )


def evaluate(
    case: dict, token: str, pulls: dict[str, tuple[str, int]], repeats: int
) -> list[dict]:
    rows = []
    for n in range(1, repeats + 1):
        row = {"id": case["id"], "trial": n, "expected": case["want"]}
        try:
            result = review_case(case, token, pulls)
            row["actual"] = result.verdict
            row["summary"] = result.summary
        except Exception as error:
            row["error"] = str(error)
        rows.append(row)
    return rows


def wrong_verdict(row: dict) -> bool:
    return row.get("actual") in ("pass", "hold") and row["actual"] != row["expected"]


def rotate(ids: list[str], state: dict, rows: list[dict]) -> dict:
    target = (len(ids) + 4) // 5
    streaks = {k: v for k, v in state["sensitive"].items() if k in ids}
    observations = defaultdict(list)
    for row in rows:
        observations[row["id"]].append(row)
    failures = {}
    for key, results in observations.items():
        if any(map(wrong_verdict, results)):
            failures[key] = 0
        elif key in streaks and all(r.get("actual") == r["expected"] for r in results):
            streaks[key] += 1
    if not rows and len(streaks) >= target:
        return {"sensitive": streaks, "cursor": state["cursor"]}
    keep = [k for k in streaks if k not in failures and streaks[k] < PASS_STREAK]
    keep.sort(key=streaks.get)
    selected = failures | {
        k: streaks[k] for k in keep[: max(0, target - len(failures))]
    }
    ids = sorted(ids, key=lambda key: hashlib.sha256(key.encode()).digest())
    cursor = state["cursor"] % len(ids)
    for _ in range(len(ids)):
        if len(selected) >= target:
            break
        key = ids[cursor]
        cursor = (cursor + 1) % len(ids)
        if key not in streaks and key not in selected:
            selected[key] = 0
    if len(selected) < target:
        for key in ids:
            selected.setdefault(key, 0)
            if len(selected) >= target:
                break
    return {"sensitive": selected, "cursor": cursor}


def run_evaluation(
    dataset: list[dict],
    state: dict,
    token: str,
    repeats: int,
    workers: int,
    focus: str | None = None,
) -> tuple[list[dict], dict]:
    ids = [c["id"] for c in dataset]
    if not ids or len(set(ids)) != len(ids):
        raise ValueError("Expected nonempty dataset with unique case IDs")
    state = rotate(ids, state, [])
    selected = state["sensitive"]
    if focus is not None and focus not in selected:
        raise ValueError("Focus case must belong to the sensitive set")
    stages = {"focus": [], "sensitive": [], "remaining": []}
    for case in dataset:
        key = case["id"]
        stage = "sensitive" if key in selected else "remaining"
        stages["focus" if key == focus else stage].append(case)
    rows = []
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        for stage, cases in stages.items():
            if not cases:
                continue
            pulls = resolve_pull_requests(cases, token)
            jobs = [pool.submit(evaluate, c, token, pulls, repeats) for c in cases]
            for job in jobs:
                rows.extend(dict(row, stage=stage) for row in job.result())
            if any(row.get("actual") != row["expected"] for row in rows):
                if stage == "focus":
                    if any(map(wrong_verdict, rows)):
                        selected[focus] = 0
                    return rows, state
                break
    return rows, rotate(ids, state, rows)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--focus")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    data = args.dataset.read_bytes()
    dataset = json.loads(data)
    state_path = args.dataset.with_name(args.dataset.stem + "_sensitive.json")
    state = (
        json.loads(state_path.read_bytes())
        if state_path.exists()
        else {"sensitive": {}, "cursor": 0}
    )
    token = os.environ.get("GH_TOKEN")
    if not token and any("content" not in c for c in dataset):
        parser.error("Supply a read-only GitHub token in GH_TOKEN.")
    dsn = os.environ["PR_SECURITY_TEST_DSN"]
    schema = "security_eval_" + uuid4().hex
    with connect(dsn) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    try:
        os.environ["KNOWLEDGE_DATABASE_URL"] = make_conninfo(
            dsn, options="-c search_path=" + schema
        )
        with connect() as db:
            db.execute(
                (ROOT / "migrations" / "knowledge" / "008_pr_security.sql").read_text()
            )
        rows, updated = run_evaluation(
            dataset, state, token or "", args.repeats, args.workers, args.focus
        )
        if state != updated:
            temp = state_path.with_suffix(f".{uuid4().hex}.tmp")
            temp.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
            temp.replace(state_path)
        for r in rows:
            print(json.dumps(r, ensure_ascii=True))
        with connect() as db:
            usage = db.execute(
                "SELECT count(*) AS calls, COALESCE(SUM(COALESCE(billed,reserved)),0) AS spend "
                ",coalesce(sum(input_tokens),0)::bigint AS input, coalesce(sum(output_tokens),0)::bigint AS output, "
                "coalesce(sum(cached_tokens),0)::bigint AS cached, coalesce(sum(cache_write_tokens),0)::bigint AS written "
                "FROM pr_security_call"
            ).fetchone()
        n = sum(row["expected"] == row.get("actual") for row in rows)
        print(
            json.dumps(
                {
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "correct": n,
                    "total": len(rows),
                    "dataset_total": len(dataset) * args.repeats,
                    "focus_total": sum(row["stage"] == "focus" for row in rows),
                    "sensitive_total": sum(row["stage"] != "remaining" for row in rows),
                    "skipped": len(dataset) * args.repeats - len(rows),
                    "calls": usage["calls"],
                    "tokens": {
                        k: usage[k] for k in ("input", "output", "cached", "written")
                    },
                    "estimated_usd": float(usage["spend"]) / 1e9,
                }
            )
        )
        return int(n != len(dataset) * args.repeats)
    finally:
        with connect(dsn) as db:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


if __name__ == "__main__":
    sys.exit(main())
