import json
import time
from collections.abc import Iterable
from datetime import date, datetime
from typing import Any

import psycopg

from service.db import connect

DEFAULT_CHAR_LIMIT = 8_000
MAX_CHAR_LIMIT = 50_000

FETCH_SIZE = 100

SCHEMA_GUIDE = """
스키마(PostgreSQL):
- data_source(id, source, external_id, name, enabled): 데이터 출처.
  source는 출처 유형, external_id는 해당 출처의 식별자.
- item(id, type, parent_id, data_source_id, external_id, url, title, author, source_created_at,
  source_updated_at, raw jsonb, raw_text, llm_text, char_len, metadata jsonb, indexed_at): 수집 항목.
  type은 slack_thread, notion_page, drive_sheet, file이다. 파일은 별도 행이며 parent_id가 원글의 item.id다.
  파일의 title은 파일명이다.
  metadata->>'file_state'가 처리 상태다. partial은 일부 항목 누락, truncated는 길이 제한을 뜻한다.
  출처는 data_source_id로 연결해 enabled가 true인 항목을 조회한다.
  drive_sheet는 시트 단위이며 raw_text에 시트명·탭명·머리행이 있다.
  metadata->'tabs'에는 탭별 gid·columns가 있다. 셀 값은 read_sheet로 조회한다.
- query_log(actor, tool, query, filters, latency_ms, created_at): SQL 실행 기록.
- sms_log(id, ref_key, message_key, channel_id, project, thread_ts, sender,
  content, message_type, approved_by, sent_at, scheduled_at, phone, name,
  change_word jsonb): 수신자별 문자 발송 기록. ref_key는 발송 식별자.
  sent_at은 발송 접수 시각, scheduled_at은 예약 발송 시각(timestamptz, 세션 UTC).
  content는 치환 전 문안, change_word의 var1~var8은 [*1*]~[*8*] 치환값.
  name은 미사용 시 NULL, 치환값 누락 시 빈 문자열. phone은 하이픈 없는 번호.
  project는 발송 당시 사업명. channel_id는 슬랙 채널 ID.
- ops_mail_message(id, direction, counterpart, from_address, to_addresses text[],
  subject, body_text, channel_id, sent_by, auto_reply, received_at, created_at):
  우리 메일 주소가 주고받은 메일 한 통당 한 행. 주소마다 채널이 하나라
  channel_id가 주소를 가린다. 보낸 메일은 from_address에도 우리 주소가 있어,
  어느 channel_id가 어느 주소인지는 direction = 'out' 행의 from_address로 안다.
  비공개 채널 주소의 메일과 스레드는 이 질의에서 보이지 않는다.
  direction은 in(받음)·out(보냄). counterpart는 상대방 주소(소문자).
  sent_by는 보낸 메일의 [보내기]를 누른 슬랙 사용자 ID. auto_reply는 부재중 등 자동응답.
  메일 시각은 COALESCE(received_at, created_at). channel_id는 메일을 올린 슬랙 채널 ID.
- ops_mail_thread(channel_id, counterpart, thread_ts, created_at): 상대방별 슬랙 스레드.
  같은 상대의 메일은 방향과 상관없이 이 스레드에 쌓인다. 먼저 보낸 상대는 회신 전까지 행이 없다.
  ops_mail_message와 (channel_id, counterpart)로 잇는다.
- revenue_transactions(year, issued_on, status, customer, item, quantity, unit_price,
  amount, tax, total, category, subcategory, note, school_level, edu_office,
  budget_sources text[], terms text[], program_name, program_client,
  program_budget, program_our_revenue, program_stage): 매출장 한 행당 한 거래.
  year는 탭의 귀속연도, issued_on은 발행일. status는 issued(발행)·planned(예정).
  amount는 공급가액, tax는 세액, total은 세금 포함 금액.
  category·subcategory는 상품 분류. school_level·edu_office·budget_sources·terms는
  고객 단위 CRM 정보이며, program_*은 사업 단위 CRM 정보다.
  같은 고객·사업의 정보가 여러 거래에 반복된다. 미매칭 필드는 NULL이다.

실행: SELECT·WITH·VALUES 단일 문장, 읽기 전용.
검색에는 (lower(raw_text) LIKE '%검색어%' OR lower(llm_text) LIKE '%검색어%' OR lower(title) LIKE '%검색어%')를 쓴다.
raw_text(원문)와 llm_text(판독문)는 항상 별도 열로 SELECT한다. 발췌 시 별칭을 구분한다.
lower(raw_text), lower(llm_text), lower(title)에 GIN(pg_bigm) 인덱스가 있다.
""".strip()


LOG_QUERY = """
INSERT INTO query_log (actor, tool, query, filters, latency_ms)
VALUES (%(actor)s, %(tool)s, %(query)s, %(filters)s, %(latency_ms)s)
"""

QUERY_TOOL_DESCRIPTION = f"""
사내 지식베이스의 슬랙 대화·매출 등에 읽기 전용 SQL을 실행합니다.

인자:
- sql: 실행할 SQL
- char_limit: 돌려받을 글자 수 상한. 기본 {DEFAULT_CHAR_LIMIT}, 최대 {MAX_CHAR_LIMIT}.
  초과 시 결과가 잘립니다.

{SCHEMA_GUIDE}
""".strip()


def format_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    elif isinstance(value, (datetime, date)):
        value = value.isoformat()
    return str(value).replace("\n", " ")


def render_rows(
    rows: Iterable[dict[str, Any]], char_limit: int
) -> tuple[str, int, bool]:
    lines: list[str] = []
    length = 0
    row_count = 0

    for row in rows:
        if not lines:
            header = " | ".join(row.keys())
            lines.append(header)
            length += len(header)

        line = " | ".join(format_value(value) for value in row.values())
        lines.append(line)
        length += len(line) + 1
        row_count += 1

        if length > char_limit:
            rendered = "\n".join(lines)[:char_limit]
            return (
                (
                    f"{rendered}\n"
                    f"…{char_limit}자에서 잘렸습니다({row_count}행까지 읽음)."
                ),
                row_count,
                True,
            )

    if not lines:
        return "결과가 없습니다.", 0, False

    return "\n".join(lines), row_count, False


def run_query(
    sql: str, actor: str, tool: str, char_limit: int = DEFAULT_CHAR_LIMIT
) -> str:
    budget = min(char_limit, MAX_CHAR_LIMIT)
    filters: dict[str, Any] = {"char_limit": budget}

    started = time.monotonic()
    try:
        with connect(read_only=True) as conn:
            # 이름 있는 커서는 문장 하나만 받는다. 질의가 COMMIT 으로 읽기 전용
            # 트랜잭션을 끝내고 쓰기를 하지 못하도록 함 (012_ops_mail_private.sql 의
            # 비공개 행 정책이 이 트랜잭션 모드로 행을 가린다)
            with conn.cursor(name="knowledge_query") as cur:
                cur.itersize = FETCH_SIZE
                cur.execute(sql)
                rendered, row_count, truncated = render_rows(cur, budget)
        filters |= {"rows": row_count, "truncated": truncated}
    except psycopg.Error as error:
        rendered = f"질의가 실패했습니다: {error}"
        filters |= {"error": str(error).strip()}

    _log_query(actor, tool, sql, filters, int((time.monotonic() - started) * 1000))
    return rendered


def _log_query(
    actor: str, tool: str, sql: str, filters: dict[str, Any], latency_ms: int
) -> None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            LOG_QUERY,
            {
                "actor": actor,
                "tool": tool,
                "query": sql,
                "filters": json.dumps(filters, ensure_ascii=False),
                "latency_ms": latency_ms,
            },
        )
