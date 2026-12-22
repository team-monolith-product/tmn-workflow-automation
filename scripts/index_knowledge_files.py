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
    current_notion_files,
    read_file,
    slack_files,
)
from service.knowledge.ingest import compute_content_hash
from service.notion_transport import get_notion_client

PENDING = """
SELECT i.id, i.data_source_id, i.external_id, i.indexed_at, i.metadata, i.raw, d.source
FROM item i JOIN data_source d ON d.id = i.data_source_id
WHERE d.enabled AND d.source IN ('slack', 'notion')
  AND (i.type = 'notion_page' OR (i.type = 'slack_thread' AND i.raw @? '$[*].files[*]'))
  AND (NOT i.metadata ? 'file_index'
       OR i.metadata->'file_index' ? 'retry_at'
       OR i.metadata->'file_index' ? 'needs_luna')
  AND (NOT i.metadata ? 'file_index'
       OR (i.metadata #>> '{file_index,retry_at}')::bigint <= extract(epoch FROM now())
       OR (%(luna)s AND i.metadata->'file_index' ? 'needs_luna'))
ORDER BY i.indexed_at DESC, i.id DESC
LIMIT 30
"""

SAVE_FILE = """
INSERT INTO item (type, parent_id, data_source_id, external_id, url, title, author,
    source_created_at, source_updated_at, raw, raw_text, llm_text, metadata, content_hash, distill_state)
SELECT 'file', id, data_source_id, %(external_id)s, COALESCE(NULLIF(%(url)s,''), url),
    %(name)s, author, source_created_at, source_updated_at, %(raw)s, %(text)s,
    %(llm)s, %(metadata)s, %(hash)s, 'skipped'
FROM item WHERE id = %(parent)s
ON CONFLICT (data_source_id, external_id) DO UPDATE SET
    url = EXCLUDED.url, title = EXCLUDED.title, source_updated_at = EXCLUDED.source_updated_at,
    raw = EXCLUDED.raw, raw_text = EXCLUDED.raw_text, llm_text = EXCLUDED.llm_text,
    metadata = EXCLUDED.metadata, content_hash = EXCLUDED.content_hash, indexed_at = clock_timestamp()
"""
FINISHED = {"indexed", "empty", "truncated", "name_only", "too_large"}


def save_file(
    conn: psycopg.Connection, parent: int, file: Attachment, result: Reading
) -> None:
    metadata = {
        "state": (
            "indexed" if result.llm_text and result.state == "empty" else result.state
        )
    }
    if result.luna_state:
        metadata.update(luna_state=result.luna_state, model=MODEL, pages=result.pages)
    conn.execute(
        SAVE_FILE,
        {
            "parent": parent,
            "external_id": f"file:{parent}:{file.key}",
            "url": file.permalink,
            "name": file.name,
            "raw": Jsonb({"key": file.key, "name": file.name}),
            "text": result.raw_text,
            "llm": result.llm_text,
            "hash": compute_content_hash(result.raw_text),
            "metadata": Jsonb(metadata),
        },
    )


def process(
    conn: psycopg.Connection,
    client: Client,
    item: dict[str, Any],
    luna: OpenAI | None = None,
) -> bool:
    params = {
        "id": item["id"],
        "source_id": item["data_source_id"],
        "version": item["indexed_at"],
    }
    if not conn.execute(
        """
        SELECT 1 FROM item i JOIN data_source d ON i.data_source_id=d.id
        WHERE i.id=%(id)s AND i.indexed_at=%(version)s AND d.enabled
        """,
        params,
    ).fetchone():
        return False
    index: dict[str, Any] = {}
    previous = item["metadata"].get("file_index", {})
    existing = {
        row["key"]: row
        for row in conn.execute(
            """SELECT raw->>'key' AS key, title, metadata,
                  CASE WHEN metadata->>'luna_state' NOT IN ('done','truncated') THEN llm_text END AS partial
              FROM item WHERE parent_id=%s""",
            (item["id"],),
        )
    }
    failed = False
    files = None
    try:
        files = (
            slack_files(item["raw"])
            if item["source"] == "slack"
            else current_notion_files(client, item)
        )
    except Exception as error:
        index["error"] = type(error).__name__
        failed = True
    updates = []
    renames = []
    for file in files or []:
        old = existing.get(file.key)
        if old and old["metadata"]["state"] in FINISHED:
            if old["title"] != file.name:
                renames.append(file)
            status = old["metadata"].get("luna_state")
            if status in {None, "done", "truncated"}:
                continue
            if luna is None:
                index["needs_luna"] = True
                continue
        result = read_file(
            file,
            luna,
            pages=old["metadata"].get("pages", 0) if old else 0,
            previous=old["partial"] if old else None,
        )
        if result.luna_state == "pending":
            index["needs_luna"] = True
        if result.state not in FINISHED or result.luna_state not in {
            None,
            "done",
            "truncated",
            "pending",
        }:
            failed = True
            if (
                old
                and old["metadata"]["state"] in FINISHED
                and result.state not in FINISHED
            ):
                continue
        updates.append((file, result))
    if failed:
        attempt = previous.get("attempt", 0) + 1
        index["attempt"] = attempt
        if attempt < 4:
            index["retry_at"] = int(time.time()) + 60 * 10**attempt
        print(
            f"첨부파일 색인 실패 item={item['id']} attempt={attempt} error={index.get('error', 'file')}"
        )
    with conn.transaction():
        active = conn.execute(
            "SELECT id FROM data_source WHERE id=%(source_id)s AND enabled FOR SHARE",
            params,
        ).fetchone()
        if (
            not active
            or not conn.execute(
                """
            UPDATE item SET metadata=jsonb_set(metadata,'{file_index}',%(index)s)
            WHERE id=%(id)s AND indexed_at=%(version)s AND data_source_id=%(source_id)s
            """,
                {**params, "index": Jsonb(index)},
            ).rowcount
        ):
            return False
        if files is not None:
            conn.execute(
                "DELETE FROM item WHERE parent_id=%s AND NOT (raw->>'key'=ANY(%s::text[]))",
                (item["id"], [file.key for file in files]),
            )
        for file in renames:
            conn.execute(
                """
                UPDATE item SET title=%(name)s, raw=jsonb_set(raw,'{name}',to_jsonb(%(name)s::text)),
                    indexed_at=clock_timestamp()
                WHERE parent_id=%(id)s AND raw->>'key'=%(key)s
                """,
                {"name": file.name, "id": item["id"], "key": file.key},
            )
        for file, result in updates:
            save_file(conn, item["id"], file, result)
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
        luna = OpenAI(timeout=90, max_retries=1) if enabled else None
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
