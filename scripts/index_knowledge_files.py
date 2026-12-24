import argparse
import sys
import time
from pathlib import Path
from typing import Any

import psycopg
from dotenv import load_dotenv
from notion_client import Client
from notion_client.errors import APIErrorCode, APIResponseError
from openai import OpenAI
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service.db import connect
from service.knowledge.attachments import (
    Attachment,
    FileUnavailable,
    Reading,
    notion_files,
    read_file,
    slack_files,
)
from service.knowledge.ingest import sync_files
from service.knowledge.notion import build_fetch_node, refresh_attachment
from service.knowledge.notion_events import resolve_root
from service.notion_markdown import page_to_markdown
from service.notion_transport import get_notion_client

RETRY_DELAYS = (60, 600, 3600)

PENDING = """
SELECT i.id, i.indexed_at
FROM item i JOIN data_source d ON d.id = i.data_source_id
WHERE d.enabled AND i.metadata->>'file_state' IN ('discover','extract','luna')
  AND COALESCE((i.metadata->>'retry_at')::bigint, 0) <= extract(epoch FROM now())
ORDER BY (i.metadata->>'file_state' = 'discover'), i.indexed_at, i.id LIMIT 30
"""

ACTIVE = """
FROM item i JOIN data_source d ON d.id = i.data_source_id
WHERE i.id = %(id)s AND i.indexed_at = %(indexed_at)s AND d.enabled
  AND i.metadata->>'file_state' IN ('discover','extract','luna')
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
    if any(
        node and (node.get("archived") or node.get("in_trash"))
        for node in cache.values()
    ):
        return None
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
    luna: OpenAI,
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
    job = metadata["file_state"]
    attempt = metadata.pop("attempt", 0)
    metadata.pop("retry_at", None)
    metadata.pop("error", None)
    metadata.pop("failed_stage", None)
    result = None
    files = None
    error = None
    try:
        if job == "discover":
            files = discover(client, row)
            del metadata["file_state"]
        else:
            file = resolve_file(conn, client, row)
            if file is None:
                return bool(
                    conn.execute(
                        "DELETE FROM item WHERE id=%(id)s AND indexed_at=%(indexed_at)s",
                        item,
                    ).rowcount
                )
            previous = Reading.resume(row) if job == "luna" else None
            result = read_file(file, luna, check_active=check_active, previous=previous)
            metadata = result.metadata()
            error = result.error
    except Cancelled:
        return False
    except FileUnavailable:
        metadata.update(file_state="unavailable", error="file_not_found")
    except APIResponseError as exc:
        if exc.code == APIErrorCode.ObjectNotFound:
            metadata.update(file_state="unavailable", error="object_not_found")
        elif (
            exc.code == APIErrorCode.ValidationError
            and "external_object_instance_page" in str(exc)
        ):
            metadata.update(
                file_state="unsupported", error="external_object_instance_page"
            )
        else:
            error = str(exc.code)
    except Exception as exc:
        error = type(exc).__name__

    if error:
        if result and (
            result.state != job or result.pages > row["metadata"].get("pages", 0)
        ):
            attempt = 0
        attempt += 1
        metadata.update(error=error, attempt=attempt)
        if attempt <= len(RETRY_DELAYS):
            metadata["retry_at"] = int(time.time()) + RETRY_DELAYS[attempt - 1]
        else:
            metadata.update(file_state="failed", failed_stage=metadata["file_state"])
        print(f"첨부파일 색인 실패 item={item['id']} attempt={attempt} error={error}")

    with conn.transaction():
        if not conn.execute(
            "SELECT 1 FROM data_source WHERE id=%s AND enabled FOR SHARE",
            (row["data_source_id"],),
        ).fetchone():
            return False
        saved = conn.execute(
            """
            UPDATE item SET metadata=%(metadata)s, indexed_at=clock_timestamp(),
                raw_text=COALESCE(%(text)s,raw_text),
                llm_text=CASE WHEN %(text)s::text IS NULL THEN llm_text ELSE %(llm)s END
            WHERE id=%(id)s AND indexed_at=%(indexed_at)s
            """,
            {
                **item,
                "metadata": Jsonb(metadata),
                "text": result.raw_text if result else None,
                "llm": result.llm_text if result else None,
            },
        )
        if saved.rowcount and files is not None:
            sync_files(conn, item["id"], files)
        return bool(saved.rowcount)


def main(*, dry_run: bool = False) -> None:
    deadline = time.monotonic() + 50
    with connect() as conn:
        conn.autocommit = True
        if dry_run:
            print([row["id"] for row in conn.execute(PENDING)])
            return
        if not conn.execute(
            "SELECT pg_try_advisory_lock(hashtext('index_knowledge_files')) AS locked"
        ).fetchone()["locked"]:
            return
        notion = get_notion_client()
        with OpenAI(timeout=90, max_retries=0) as luna:
            while time.monotonic() < deadline:
                items = conn.execute(PENDING).fetchall()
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
