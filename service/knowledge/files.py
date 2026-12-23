from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from service.db import connect, fetch_all, fetch_one
from service.knowledge.attachments import Attachment, slack_files
from service.knowledge.extract_file import IMAGES

KST = ZoneInfo("Asia/Seoul")
CANDIDATES = 200
READY = ("indexed", "partial", "truncated")

EXTENSIONS: dict[str, list[str]] = {
    "pdf": [".pdf"],
    "excel": [".xlsx", ".xls", ".csv", ".tsv"],
    "word": [".docx", ".doc"],
    "hwp": [".hwp", ".hwpx"],
    "ppt": [".pptx", ".ppt"],
    "image": sorted(IMAGES | {".heic", ".svg"}),
    "video": [".mp4", ".mov", ".webm"],
    "zip": [".zip"],
    "html": [".html", ".htm"],
}

TERMS = """
term AS (
    SELECT * FROM unnest(%(groups)s::int[], %(words)s::text[], %(patterns)s::text[])
        AS t(grp, word, pattern)
)"""

MATCHED = """
hit AS (
    SELECT i.id, t.grp, 4 AS weight FROM term t
        JOIN item i ON lower(i.title) LIKE t.pattern WHERE i.type = 'file'
    UNION ALL
    SELECT i.id, t.grp, 2 FROM term t
        JOIN item i ON lower(i.raw_text) LIKE t.pattern WHERE i.type = 'file'
    UNION ALL
    SELECT i.id, t.grp, 2 FROM term t
        JOIN item i ON lower(i.llm_text) LIKE t.pattern WHERE i.type = 'file'
    UNION ALL
    SELECT f.id, t.grp, 1 FROM term t
        JOIN item p ON lower(p.raw_text) LIKE t.pattern
        JOIN item f ON f.parent_id = p.id
    WHERE p.type = 'slack_thread'
),
ranked AS (
    SELECT id, count(*) AS matched, sum(weight) AS score
    FROM (SELECT id, grp, max(weight) AS weight FROM hit GROUP BY id, grp) g
    GROUP BY id
)"""

UNMATCHED = """
ranked AS (SELECT id, 0 AS matched, 0 AS score FROM item WHERE type = 'file')"""

FOUND = """
top AS (
    SELECT f.id, f.title, f.parent_id, split_part(f.raw->>'key', ':', 1) AS file_id,
        d.name AS channel, r.matched,
        r.score + (d.external_id = %(here)s)::int
            - (f.title ~* %(image_regex)s)::int AS score
    FROM ranked r
    JOIN item f ON f.id = r.id
    JOIN item p ON p.id = f.parent_id AND p.type = 'slack_thread'
    JOIN data_source d ON d.id = f.data_source_id AND d.enabled
    WHERE (%(regex)s::text IS NULL OR f.title ~* %(regex)s)
      AND (%(channel)s::text IS NULL OR lower(d.name) LIKE %(channel)s)
      AND (%(emails)s::text[] IS NULL OR p.metadata->'participants' ?| %(emails)s)
      AND (%(since)s::timestamptz IS NULL OR p.source_updated_at >= %(since)s)
      AND (%(until)s::timestamptz IS NULL OR p.source_created_at < %(until)s)
    ORDER BY r.matched DESC, score DESC, p.source_updated_at DESC
    LIMIT %(candidates)s
),
uploaded AS (
    SELECT t.*, p.external_id AS thread, p.title AS thread_title,
        m.message->>'user' AS user_id, m.message->>'ts' AS ts,
        to_timestamp((m.message->>'ts')::float8) AS uploaded_at
    FROM top t
    JOIN item p ON p.id = t.parent_id
    CROSS JOIN LATERAL (
        SELECT x AS message FROM jsonb_array_elements(p.raw) x
        WHERE x->'files' @> jsonb_build_array(jsonb_build_object('id', t.file_id))
        LIMIT 1
    ) m
),
page AS (
    SELECT * FROM uploaded
    WHERE (%(user_ids)s::text[] IS NULL OR user_id = ANY(%(user_ids)s))
      AND (%(since)s::timestamptz IS NULL OR uploaded_at >= %(since)s)
      AND (%(until)s::timestamptz IS NULL OR uploaded_at < %(until)s)
    ORDER BY matched DESC, score DESC, uploaded_at DESC
    LIMIT %(limit)s
)"""

SNIPPET = """
SELECT page.*, s.snippet FROM page
JOIN item f ON f.id = page.id
LEFT JOIN LATERAL (
    SELECT substring(b.body FROM greatest(1, strpos(lower(b.body), t.word) - 40)
        FOR 140) AS snippet
    FROM term t CROSS JOIN (VALUES (f.raw_text), (f.llm_text)) b(body)
    WHERE strpos(lower(b.body), t.word) > 0
    ORDER BY t.grp LIMIT 1
) s ON true
ORDER BY page.matched DESC, page.score DESC, page.uploaded_at DESC
"""

STORED = """
SELECT f.title, f.raw_text, f.llm_text, f.metadata, p.raw AS messages
FROM item f
JOIN item p ON p.id = f.parent_id AND p.type = 'slack_thread'
JOIN data_source d ON d.id = f.data_source_id AND d.enabled
WHERE f.type = 'file' AND split_part(f.raw->>'key', ':', 1) = %s
ORDER BY f.id DESC LIMIT 1
"""


def _like(word: str) -> str:
    escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _extension_regex(extensions: list[str]) -> str:
    return "(" + "|".join("\\" + ext for ext in extensions) + ")$"


def _midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=KST)


def find_files(
    keywords: list[list[str]],
    *,
    here: str,
    kind: str | None = None,
    channel: str | None = None,
    users: list[tuple[str, str]] | None = None,
    since: date | None = None,
    until: date | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """수집 중인 공개 채널에 올라온 파일을 관련도 순으로 찾습니다.

    Args:
        keywords: 개념별 검색어 묶음. 한 묶음 안의 말은 같은 뜻으로 칩니다
        here: 질문한 채널 ID. 같은 채널의 파일을 조금 앞에 둡니다
        kind: EXTENSIONS 의 키
        channel: 채널 이름 일부
        users: 올린 사람 후보의 (Slack 사용자 ID, 이메일)
        since: 이 날부터(KST)
        until: 이 날까지(KST)
        limit: 돌려줄 최대 개수

    Returns:
        list[dict[str, Any]]: 파일과 그 파일을 올린 메시지 정보
    """
    terms = [
        (group, word.strip().lower())
        for group, words in enumerate(keywords)
        for word in words
        if word.strip()
    ]
    sql = (
        "WITH"
        + ",".join([TERMS, MATCHED if terms else UNMATCHED, "\n" + FOUND.strip()])
        + SNIPPET
    )
    with connect(read_only=True) as conn:
        return fetch_all(
            conn,
            sql,
            {
                "groups": [group for group, _ in terms],
                "words": [word for _, word in terms],
                "patterns": [_like(word) for _, word in terms],
                "here": here,
                "image_regex": _extension_regex(EXTENSIONS["image"]),
                "regex": _extension_regex(EXTENSIONS[kind]) if kind else None,
                "channel": _like(channel.lower().lstrip("#")) if channel else None,
                "user_ids": [user_id for user_id, _ in users] if users else None,
                "emails": [email for _, email in users] if users else None,
                "since": _midnight(since) if since else None,
                "until": _midnight(until + timedelta(days=1)) if until else None,
                "candidates": CANDIDATES,
                "limit": limit,
            },
        )


def get_stored_file(file_id: str) -> tuple[Attachment, str] | None:
    """수집된 파일과 미리 뽑아 둔 글자를 돌려줍니다.

    Args:
        file_id: Slack 파일 ID

    Returns:
        tuple[Attachment, str] | None: 수집되지 않은 파일이면 None. 아직 판독이
            끝나지 않은 파일의 글자는 빈 문자열입니다
    """
    with connect(read_only=True) as conn:
        row = fetch_one(conn, STORED, (file_id,))
    if row is None:
        return None
    file = next(
        (f for f in slack_files(row["messages"]) if f.key.split(":")[0] == file_id),
        None,
    )
    if file is None:
        return None
    if row["metadata"].get("file_state") not in READY:
        return file, ""
    native, seen = row["raw_text"], row["llm_text"] or ""
    if Path(file.name).suffix.lower() == ".pdf":
        return file, seen or native
    return file, "\n".join(part for part in (native, seen) if part)
