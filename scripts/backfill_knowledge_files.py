import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import ExitStack
from typing import Any

import psycopg
from notion_client import Client
from openai import OpenAI

from scripts.index_knowledge_files import ELIGIBLE, process
from service.db import connect
from service.notion_transport import get_notion_client

WORKERS = {
    ("slack", True): 2,
    ("notion", True): 10,
    ("slack", False): 20,
    ("notion", False): 16,
}
BATCH = ELIGIBLE + """
  AND d.source = %s AND (i.metadata->>'file_state' = 'discover') = %s
  AND i.id <> ALL(%s::bigint[])
ORDER BY i.indexed_at, i.id LIMIT %s
"""


def run_item(notion: Client, luna: OpenAI, item: dict[str, Any]) -> bool:
    with connect() as conn:
        conn.autocommit = True
        return process(conn, notion, item, luna)


def backfill(conn: psycopg.Connection, notion: Client, luna: OpenAI) -> None:
    with ExitStack() as stack:
        pools = {
            key: stack.enter_context(ThreadPoolExecutor(n))
            for key, n in WORKERS.items()
        }
        active: dict[Future[bool], tuple[tuple[str, bool], int]] = {}
        next_poll = dict.fromkeys(WORKERS, 0.0)
        report = time.monotonic()
        saved = 0
        while True:
            now = time.monotonic()
            for key, n in WORKERS.items():
                ids = [item_id for lane, item_id in active.values() if key == lane]
                if len(ids) >= n or (active and now < next_poll[key]):
                    continue
                rows = conn.execute(BATCH, (*key, ids, 2 * n - len(ids))).fetchall()
                for row in rows:
                    active[pools[key].submit(run_item, notion, luna, row)] = (
                        key,
                        row["id"],
                    )
                next_poll[key] = now + (1 if rows else 5)
            if not active:
                return
            done, _ = wait(active, timeout=5, return_when=FIRST_COMPLETED)
            for task in done:
                active.pop(task)
                saved += task.result()
            if now - report >= 60:
                print(f"backfill saved={saved} outstanding={len(active)}")
                report = now


def main() -> None:
    with connect() as conn:
        conn.autocommit = True
        conn.execute("SELECT pg_advisory_lock(hashtext('index_knowledge_files'))")
        with OpenAI(timeout=90, max_retries=0) as luna:
            backfill(conn, get_notion_client(), luna)


if __name__ == "__main__":
    main()
