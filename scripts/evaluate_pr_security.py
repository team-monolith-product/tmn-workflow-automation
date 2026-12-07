import argparse
import concurrent.futures
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from psycopg import sql
from psycopg.conninfo import make_conninfo
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service.db import connect
from service.pr_security_git import review_repository
from service.pr_security_review import review
from service.review_budget import ReviewBudget


def evaluate(case: dict, token: str, bases: dict[str, str], repeats: int) -> list[dict]:
    try:
        if "repo" in case:
            repository = "team-monolith-product/" + case["repo"]
            head = case["sha"]
            key = f"{case['repo']}#{case['number']}@{head}"
            base = case.get("base_sha") or bases[key]
        else:
            diff = case["content"]
            head = hashlib.sha1(diff.encode()).hexdigest()
    except Exception as error:
        return [
            {
                "id": case["id"],
                "trial": n,
                "expected": case["want"],
                "error": str(error),
            }
            for n in range(1, repeats + 1)
        ]
    rows = []
    for n in range(1, repeats + 1):
        row = {"id": case["id"], "trial": n, "expected": case["want"]}
        try:
            context = case.get("context", "")
            if "repo" in case:
                row["actual"] = review_repository(
                    repository, base, head, token, context=context
                ).verdict
            else:
                row["actual"] = review(head, diff, context, ReviewBudget()).verdict
        except Exception as error:
            row["error"] = str(error)
        rows.append(row)
    return rows


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--bases", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--repeats", type=int, default=1)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    data = args.dataset.read_bytes()
    cases = json.loads(data)
    bases = json.loads(args.bases.read_bytes())
    token = subprocess.check_output(
        ["gh", "auth", "token", "-h", "github.com"], text=True
    ).strip()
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
        with concurrent.futures.ThreadPoolExecutor(args.workers) as pool:
            jobs = [pool.submit(evaluate, c, token, bases, args.repeats) for c in cases]
            rows = [
                row
                for job in concurrent.futures.as_completed(jobs)
                for row in job.result()
            ]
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
                    "calls": usage["calls"],
                    "tokens": {
                        k: usage[k] for k in ("input", "output", "cached", "written")
                    },
                    "estimated_usd": float(usage["spend"]) / 1e9,
                }
            )
        )
        return int(n != len(rows))
    finally:
        with connect(dsn) as db:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


if __name__ == "__main__":
    sys.exit(main())
