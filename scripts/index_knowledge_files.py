import argparse
import os
import sys
import time
from pathlib import Path
from typing import Any

import psycopg
from dotenv import load_dotenv
from notion_client import Client
from openai import OpenAI
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service.db import connect
from service.knowledge.attachments import (
    MODEL,
    Attachment,
    Reading,
    notion_files,
    read_file,
    slack_files,
)
from service.knowledge.ingest import compute_content_hash, sync_files
from service.knowledge.notion import build_fetch_node, refresh_attachment
from service.knowledge.notion_events import resolve_root
from service.notion_markdown import page_to_markdown
from service.notion_transport import get_notion_client

PENDING = """
SELECT i.id, i.indexed_at
FROM item i JOIN data_source d ON d.id = i.data_source_id
WHERE d.enabled AND i.metadata ? 'file_job'
  AND (%(luna)s OR i.metadata->>'file_job' <> 'luna')
  AND COALESCE((i.metadata->>'retry_at')::bigint, 0) <= extract(epoch FROM now())
ORDER BY i.indexed_at, i.id LIMIT 30
"""

ACTIVE = """
FROM item i JOIN data_source d ON d.id = i.data_source_id
WHERE i.id = %(id)s AND i.indexed_at = %(indexed_at)s AND d.enabled
  AND i.metadata ? 'file_job'
"""


class Cancelled(Exception):
    pass


def load_page(client: Client, page_id: str, root_id: str) -> dict[str, Any] | None:
    page = client.pages.retrieve(page_id)
    if page.get("archived") or page.get("in_trash"):
        return None
    cache = {}
    root = resolve_root(page, build_fetch_node(client, cache), cache)
    if root is None:
        raise ValueError("unresolved root")
    return page if root["id"] == root_id else None


def discover(client: Client, row: dict[str, Any]) -> list[Attachment]:
    if row["source"] == "slack":
        return slack_files(row["raw"])
    page = load_page(client, row["external_id"], row["root_id"])
    if page is None:
        return []
    blocks = []
    page_to_markdown(client, page["id"], file_blocks=blocks)
    return notion_files(page, blocks)


def resolve_file(
    conn: psycopg.Connection, client: Client, row: dict[str, Any]
) -> Attachment | None:
    parent = conn.execute(
        "SELECT external_id, raw FROM item WHERE id = %s", (row["parent_id"],)
    ).fetchone()
    if parent is None:
        raise Cancelled
    key = row["raw"]["key"]
    if row["source"] == "slack":
        return next((f for f in slack_files(parent["raw"]) if f.key == key), None)
    page = load_page(client, parent["external_id"], row["root_id"])
    if page is None:
        return None
    return refresh_attachment(client, page, key, row["raw"].get("block_id"))


def process(
    conn: psycopg.Connection,
    client: Client,
    item: dict[str, Any],
    luna: OpenAI | None = None,
) -> bool:
    row = conn.execute(
        "SELECT i.*, d.source, d.external_id AS root_id " + ACTIVE, item
    ).fetchone()
    if row is None:
        return False

    def check_active() -> None:
        if not conn.execute("SELECT 1 " + ACTIVE, item).fetchone():
            raise Cancelled

    metadata = row["metadata"]
    job = metadata.pop("file_job")
    attempt = metadata.pop("attempt", 0)
    metadata.pop("retry_at", None)
    metadata.pop("error", None)
    result = None
    files = None
    error = None
    try:
        if job == "discover":
            files = discover(client, row)
        else:
            file = resolve_file(conn, client, row)
            if file is None:
                return bool(
                    conn.execute(
                        "DELETE FROM item WHERE id=%(id)s AND indexed_at=%(indexed_at)s",
                        item,
                    ).rowcount
                )
            previous = (
                Reading("luna", row["raw_text"], row["llm_text"], metadata["pages"])
                if job == "luna"
                else None
            )
            result = read_file(file, luna, check_active=check_active, previous=previous)
            metadata.update(state=result.state, pages=result.pages)
            if result.state == "luna":
                metadata["file_job"] = "luna"
            if result.pages:
                metadata["model"] = MODEL
            error = result.error
    except Cancelled:
        return False
    except Exception as exc:
        error = type(exc).__name__
        metadata["file_job"] = job

    if error:
        attempt += 1
        metadata.update(error=error, attempt=attempt)
        if attempt < 4:
            metadata["retry_at"] = int(time.time()) + 60 * 10**attempt
        else:
            metadata.pop("file_job", None)
            metadata["state"] = "failed"
        print(f"첨부파일 색인 실패 item={item['id']} attempt={attempt} error={error}")

    with conn.transaction():
        if not conn.execute(
            "SELECT 1 " + ACTIVE + " FOR SHARE OF d FOR UPDATE OF i", item
        ).fetchone():
            return False
        if result is not None:
            conn.execute(
                """
                UPDATE item SET raw_text=%s,llm_text=%s,content_hash=%s WHERE id=%s
            """,
                (
                    result.raw_text,
                    result.llm_text,
                    compute_content_hash(result.raw_text),
                    item["id"],
                ),
            )
        if files is not None:
            sync_files(conn, item["id"], files)
        conn.execute(
            "UPDATE item SET metadata=%s,indexed_at=clock_timestamp() WHERE id=%s",
            (Jsonb(metadata), item["id"]),
        )
    return True


def main(*, dry_run: bool = False) -> None:
    deadline = time.monotonic() + 50
    enabled = os.getenv("KNOWLEDGE_FILE_LUNA") == "1"
    with connect() as conn:
        conn.autocommit = True
        if dry_run:
            print([row["id"] for row in conn.execute(PENDING, {"luna": enabled})])
            return
        if not conn.execute(
            "SELECT pg_try_advisory_lock(hashtext('index_knowledge_files')) AS locked"
        ).fetchone()["locked"]:
            return
        luna = OpenAI(timeout=90, max_retries=0) if enabled else None
        notion = get_notion_client()
        while time.monotonic() < deadline:
            items = conn.execute(PENDING, {"luna": enabled}).fetchall()
            if not items:
                return
            for item in items:
                if time.monotonic() >= deadline:
                    return
                process(conn, notion, item, luna)


if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    main(dry_run=parser.parse_args().dry_run)
