"""
짓다 운영 캘린더 서비스

노션 「짓다 해커톤 리드 관리」의 리드 파이프라인 DB를 그대로 따라가는
「짓다 운영 캘린더」 DB를 동기화한다. 캘린더 DB에는 사람이 직접 입력하는
자체 해커톤(구분=자체)도 함께 둔다. 동기화는 출처 ID가 있는 구분=리드 행만 건드린다.

보여주는 값은 해커톤명(없으면 기관명), 기관명, 인원, 시간뿐이다. 시간은 일정(날짜 칸)에
「시간 포함」으로 넣은 시작·종료 시각이다. 리드의 일정에 시각이 없고 진행시간 텍스트가
「9~5시」처럼 시작·종료 시각을 담고 있으면 동기화할 때 새 표의 일정에 시각을 채운다.
시각을 읽을 수 없는 텍스트(「1일(6H)」 등)는 시간 텍스트로 보조 표시한다.
DB 조회는 동작한 날짜(포함) 이후의 일정만 서버에서 걸러 가져온다. 예외는 하나로, 오늘 이후
범위에 행이 없는 리드 행사는 연기된 것일 수 있어 그 출처 ID의 행만 찾아본다.
"""

import os
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from notion_client import Client as NotionClient

from service.notion_transport import build_client

KST = ZoneInfo("Asia/Seoul")

LEAD_PAGE_ID = "37c1cc82-0da6-8195-aff1-d1412e698e36"
PIPELINE_DB_TITLE = "리드 파이프라인"
CALENDAR_DB_TITLE = "짓다 운영 캘린더"
LEAD_DATA_SOURCE_ENV = "HACKATHON_LEAD_DATA_SOURCE_ID"
CALENDAR_DATA_SOURCE_ENV = "HACKATHON_CALENDAR_DATA_SOURCE_ID"
MAX_BLOCK_DEPTH = 4

KIND_LEAD = "리드"
KIND_OWN = "자체"
EXCLUDED_STATUSES = {"무산", "보류", "취소"}


@dataclass(frozen=True)
class PropertyNames:
    """DB별 속성 이름"""

    date: str
    status: str
    size: str
    duration: str
    client: str | None = None


LEAD_PROPERTIES = PropertyNames(
    date="🗓 행사일정(확정)",
    status="진행상태",
    size="규모(명)",
    duration="진행시간(본대회)",
)

CALENDAR_PROPERTIES = PropertyNames(
    date="일정",
    status="진행상태",
    size="인원",
    duration="시간",
    client="기관명",
)
CALENDAR_TITLE = "해커톤명"
CALENDAR_KIND = "구분"
CALENDAR_SOURCE_ID = "출처 ID"
CALENDAR_LEAD_URL = "리드 카드"


@dataclass(frozen=True)
class HackathonEvent:
    """캘린더에 올라가는 해커톤 행사 하나"""

    title: str | None
    client: str | None
    date_raw: dict | None
    status: str
    size: int | None
    duration: str | None
    url: str
    kind: str = KIND_OWN
    source_id: str | None = None
    page_id: str | None = field(default=None, compare=False)
    created_time: str | None = field(default=None, compare=False)

    @property
    def display_name(self) -> str:
        """해커톤명. 없으면 기관명을 쓴다."""
        return self.title or self.client or "(이름 없음)"

    @property
    def start(self) -> date | None:
        """KST 기준 시작일"""
        if not self.date_raw:
            return None
        return _to_kst_date(self.date_raw["start"], self.date_raw.get("time_zone"))

    @property
    def end(self) -> date | None:
        """KST 기준 종료일. 종료가 없으면 시작일"""
        if not self.date_raw:
            return None
        value = self.date_raw["end"] or self.date_raw["start"]
        return _to_kst_date(value, self.date_raw.get("time_zone"))

    @property
    def start_time(self) -> time | None:
        """KST 기준 시작 시각. 일정에 시간을 넣지 않았으면 None"""
        if not self.date_raw:
            return None
        return _to_kst_time(self.date_raw["start"], self.date_raw.get("time_zone"))

    @property
    def end_time(self) -> time | None:
        """KST 기준 종료 시각. 종료가 없거나 시간을 넣지 않았으면 None"""
        if not self.date_raw or not self.date_raw["end"]:
            return None
        return _to_kst_time(self.date_raw["end"], self.date_raw.get("time_zone"))

    def signature(self) -> tuple:
        """동기화에서 바뀌었는지 비교하는 값"""
        return (
            self.title,
            self.client,
            (
                (
                    _normalize_when(
                        self.date_raw["start"], self.date_raw.get("time_zone")
                    ),
                    _normalize_when(
                        self.date_raw["end"], self.date_raw.get("time_zone")
                    ),
                )
                if self.date_raw
                else None
            ),
            self.status,
            self.size,
            self.duration,
        )


def _to_kst(value: str, time_zone: str | None) -> datetime:
    """시각이 있는 노션 날짜 문자열을 KST의 naive datetime으로 바꾼다.

    오프셋이 없으면 time_zone의 시각으로, time_zone도 없으면 KST 시각으로 본다.
    """
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        if not time_zone:
            return parsed
        parsed = parsed.replace(tzinfo=ZoneInfo(time_zone))
    return parsed.astimezone(KST).replace(tzinfo=None)


def _to_kst_date(value: str, time_zone: str | None) -> date:
    """노션 날짜 문자열(날짜 또는 시각 포함)을 KST 날짜로 바꾼다."""
    if "T" not in value:
        return date.fromisoformat(value)
    return _to_kst(value, time_zone).date()


def _normalize_when(value: str | None, time_zone: str | None) -> str | None:
    """같은 시각이 표기만 달라도 같게 비교하도록 KST 기준 문자열로 맞춘다."""
    if value is None or "T" not in value:
        return value
    return _to_kst(value, time_zone).isoformat(timespec="minutes")


def _to_kst_time(value: str, time_zone: str | None) -> time | None:
    """노션 날짜 문자열의 KST 시각. 시간을 넣지 않은 날짜면 None."""
    if "T" not in value:
        return None
    return _to_kst(value, time_zone).time()


def _plain_text(prop: dict) -> str | None:
    """노션 속성 값을 문자열로 바꾼다. 비어 있으면 None."""
    kind = prop["type"]
    if kind in ("title", "rich_text"):
        text = "".join(part["plain_text"] for part in prop[kind])
        return text or None
    if kind in ("select", "status"):
        return prop[kind]["name"] if prop[kind] else None
    if kind == "multi_select":
        return ", ".join(option["name"] for option in prop[kind]) or None
    if kind == "number":
        return None if prop["number"] is None else str(prop["number"])
    if kind == "formula":
        value = prop["formula"][prop["formula"]["type"]]
        return None if value is None else str(value)
    if kind in ("url", "phone_number", "email"):
        return prop[kind]
    raise ValueError(f"지원하지 않는 속성 타입: {kind}")


def _parse_size(text: str | None) -> int | None:
    """「40」「40명」「1,200명」처럼 적힌 인원에서 첫 숫자를 읽는다."""
    match = re.search(r"\d+", (text or "").replace(",", ""))
    return int(match.group()) if match else None


_DASH = r"\s*[~\-–]\s*"


def _hour24(hour: int, marker: str | None) -> int:
    """오전·오후 표시를 반영한 24시간제 시."""
    if marker == "오후" and hour < 12:
        return hour + 12
    if marker == "오전" and hour == 12:
        return 0
    return hour


def parse_time_range(text: str | None) -> tuple[time, time] | None:
    """「9~5시」「10:00~14:00」「오전 10시~오후 5시」에서 시작·종료 시각을 읽는다.

    시작 시각을 확신할 수 없으면 None이다. 「1일(6H)」「1박 2일」처럼 길이만 있는 텍스트,
    오전·오후 표시 없이 6시 이전에 시작하는 「3~5시」「1:30~5:00」은 읽지 않는다.

    Args:
        text: 진행시간 텍스트

    Returns:
        tuple[time, time] | None: 시작·종료 시각. 읽을 수 없으면 None
    """
    if not text:
        return None
    match = re.search(
        rf"(오전|오후)?\s*(\d{{1,2}}):(\d{{2}}){_DASH}(오전|오후)?\s*(\d{{1,2}}):(\d{{2}})",
        text,
    )
    if match:
        s_mark, sh, sm, e_mark, eh, em = match.groups()
        return _resolve_hours(int(sh), int(sm), s_mark, int(eh), int(em), e_mark)
    match = re.search(
        rf"(오전|오후)?\s*(\d{{1,2}})\s*시(?!간)(?:\s*(\d{{1,2}})\s*분)?{_DASH}"
        rf"(오전|오후)?\s*(\d{{1,2}})\s*시(?!간)(?:\s*(\d{{1,2}})\s*분)?",
        text,
    )
    if match:
        s_mark, sh, sm, e_mark, eh, em = match.groups()
        return _resolve_hours(
            int(sh), int(sm or 0), s_mark, int(eh), int(em or 0), e_mark
        )
    match = re.search(rf"(오전|오후)?\s*(\d{{1,2}}){_DASH}(\d{{1,2}})\s*시(?!간)", text)
    if match:
        mark, sh, eh = match.groups()
        return _resolve_hours(int(sh), 0, mark, int(eh), 0, mark)
    return None


def _resolve_hours(
    sh: int, sm: int, s_mark: str | None, eh: int, em: int, e_mark: str | None
) -> tuple[time, time] | None:
    start_hour = _hour24(sh, s_mark)
    end_hour = _hour24(eh, e_mark)
    if s_mark is None and start_hour < 6:
        return None
    afternoon_end = start_hour <= 12 or s_mark == "오후"
    if (
        e_mark is None
        and afternoon_end
        and end_hour <= start_hour
        and end_hour + 12 < 24
    ):
        end_hour += 12
    return _valid_range(start_hour, sm, end_hour, em)


def _valid_range(sh: int, sm: int, eh: int, em: int) -> tuple[time, time] | None:
    if not (0 <= sh < 24 and 0 <= eh < 24 and 0 <= sm < 60 and 0 <= em < 60):
        return None
    start, end = time(sh, sm), time(eh, em)
    return (start, end) if end > start else None


def fill_times_from_note(event: "HackathonEvent") -> "HackathonEvent":
    """일정에 시각이 없는 하루짜리 행사의 진행시간 텍스트에서 시각을 읽어 일정에 채운다.

    여러 날 행사, 이미 시각이 있는 일정, 시각을 읽을 수 없는 텍스트는 그대로 둔다.

    Args:
        event: 리드에서 읽은 행사

    Returns:
        HackathonEvent: 시각을 채운 행사. 채울 수 없으면 받은 그대로
    """
    if event.date_raw is None or event.start_time or event.end_time:
        return event
    if event.start != event.end:
        return event
    parsed = parse_time_range(event.duration)
    if parsed is None:
        return event
    day = event.start.isoformat()
    start, end = parsed
    date_raw = {
        "start": f"{day}T{start:%H:%M}:00.000+09:00",
        "end": f"{day}T{end:%H:%M}:00.000+09:00",
        "time_zone": None,
    }
    return replace(event, date_raw=date_raw)


def parse_event(page: dict, names: PropertyNames) -> HackathonEvent:
    """노션 페이지를 행사로 바꾼다. 일정이 비어 있어도 행사로 돌려준다.

    names.client가 없는 DB(리드 파이프라인)는 제목이 곧 고객·기관명이다.

    Args:
        page: 노션 페이지 객체
        names: 해당 DB의 속성 이름

    Returns:
        HackathonEvent: 행사
    """
    props = page["properties"]
    title_prop = next(p for p in props.values() if p["type"] == "title")
    date_value = props[names.date]["date"]
    size = _plain_text(props[names.size]) if names.size in props else None
    kind_prop = props.get(CALENDAR_KIND)
    source_prop = props.get(CALENDAR_SOURCE_ID)
    title = _plain_text(title_prop)
    client = _plain_text(props[names.client]) if names.client in props else title
    return HackathonEvent(
        title=title,
        client=client,
        date_raw=(
            {
                "start": date_value["start"],
                "end": date_value["end"],
                "time_zone": date_value.get("time_zone"),
            }
            if date_value
            else None
        ),
        status=_plain_text(props[names.status]) or "",
        size=_parse_size(size),
        duration=(
            _plain_text(props[names.duration]) if names.duration in props else None
        ),
        url=page["url"],
        kind=(_plain_text(kind_prop) or KIND_OWN) if kind_prop else KIND_LEAD,
        source_id=_plain_text(source_prop) if source_prop else page["id"],
        page_id=page["id"],
        created_time=page.get("created_time"),
    )


def _text_prop(value: str | None) -> dict:
    return {"rich_text": [{"text": {"content": value}}] if value else []}


def to_calendar_properties(event: HackathonEvent) -> dict:
    """리드 행사를 캘린더 DB 행의 속성 값으로 바꾼다.

    Args:
        event: 리드 행사

    Returns:
        dict: 노션 페이지 속성 값
    """
    names = CALENDAR_PROPERTIES
    return {
        CALENDAR_TITLE: {"title": [{"text": {"content": event.display_name}}]},
        names.client: _text_prop(event.client),
        names.date: {
            "date": {k: v for k, v in event.date_raw.items() if k != "time_zone" or v}
        },
        names.status: {"select": {"name": event.status} if event.status else None},
        names.size: {"number": event.size},
        names.duration: _text_prop(event.duration),
        CALENDAR_KIND: {"select": {"name": KIND_LEAD}},
        CALENDAR_SOURCE_ID: _text_prop(event.source_id),
        CALENDAR_LEAD_URL: {"url": event.url},
    }


def is_active(event: HackathonEvent) -> bool:
    """알림 대상인지 판단한다. 일정이 있고 무산·보류·취소가 아니어야 한다.

    Args:
        event: 행사

    Returns:
        bool: 알림 대상 여부
    """
    return event.date_raw is not None and event.status not in EXCLUDED_STATUSES


def new_notion_client() -> NotionClient:
    """속도 제한을 지키는 전송 계층을 쓰는 노션 클라이언트를 만든다.

    Returns:
        NotionClient: 노션 클라이언트
    """
    return NotionClient(
        auth=os.environ["NOTION_TOKEN"],
        notion_version="2025-09-03",
        client=build_client(),
    )


def _iter_pages(notion: NotionClient, data_source_id: str, *, filter: dict):
    """필터에 맞는 DB 행을 100건씩 받아 하나씩 내준다. 전체를 메모리에 쌓지 않는다.

    전체 조회를 막으려고 filter는 반드시 넘겨야 한다.
    """
    cursor = None
    while True:
        kwargs = {"data_source_id": data_source_id, "page_size": 100, "filter": filter}
        if cursor:
            kwargs["start_cursor"] = cursor
        resp = notion.data_sources.query(**kwargs)
        yield from resp["results"]
        if not resp["has_more"]:
            return
        cursor = resp["next_cursor"]


def _iter_children(notion: NotionClient, block_id: str):
    """블록의 자식을 100건씩 받아 하나씩 내준다."""
    cursor = None
    while True:
        kwargs = {"block_id": block_id, "page_size": 100}
        if cursor:
            kwargs["start_cursor"] = cursor
        resp = notion.blocks.children.list(**kwargs)
        yield from resp["results"]
        if not resp["has_more"]:
            return
        cursor = resp["next_cursor"]


def _find_pipeline_database_id(
    notion: NotionClient, block_id: str, depth: int = 0
) -> str | None:
    """block_id 아래에서 「리드 파이프라인」 DB를 찾는다. 컬럼·토글 안까지 내려간다."""
    containers = []
    for block in _iter_children(notion, block_id):
        if (
            block["type"] == "child_database"
            and PIPELINE_DB_TITLE in block["child_database"]["title"]
        ):
            return block["id"]
        if block["has_children"] and block["type"] not in (
            "child_page",
            "child_database",
        ):
            containers.append(block["id"])
    if depth >= MAX_BLOCK_DEPTH:
        return None
    for container_id in containers:
        found = _find_pipeline_database_id(notion, container_id, depth + 1)
        if found:
            return found
    return None


def find_pipeline_data_source_id(notion: NotionClient) -> str:
    """리드 관리 페이지 안의 「리드 파이프라인」 DB에서 data_source_id를 찾는다.

    환경변수 HACKATHON_LEAD_DATA_SOURCE_ID가 있으면 탐색 없이 그 값을 쓴다.

    Args:
        notion: 노션 클라이언트

    Returns:
        str: 리드 파이프라인 data_source_id
    """
    override = os.environ.get(LEAD_DATA_SOURCE_ENV)
    if override:
        return override
    database_id = _find_pipeline_database_id(notion, LEAD_PAGE_ID)
    if database_id is None:
        raise RuntimeError(
            f"'{PIPELINE_DB_TITLE}' DB를 리드 관리 페이지에서 찾지 못했습니다. "
            f"{LEAD_DATA_SOURCE_ENV}로 data_source_id를 직접 지정할 수 있습니다."
        )
    database = notion.databases.retrieve(database_id=database_id)
    return database["data_sources"][0]["id"]


def find_calendar_data_source_id(notion: NotionClient) -> str | None:
    """제목으로 「짓다 운영 캘린더」 data_source를 찾는다. 없으면 None.

    환경변수 HACKATHON_CALENDAR_DATA_SOURCE_ID가 있으면 검색 없이 그 값을 쓴다.

    Args:
        notion: 노션 클라이언트

    Returns:
        str | None: 캘린더 data_source_id
    """
    override = os.environ.get(CALENDAR_DATA_SOURCE_ENV)
    if override:
        return override
    resp = notion.search(
        query=CALENDAR_DB_TITLE,
        filter={"property": "object", "value": "data_source"},
    )
    for item in resp["results"]:
        title = "".join(part["plain_text"] for part in item["title"])
        if title == CALENDAR_DB_TITLE and not item.get("in_trash"):
            return item["id"]
    return None


def require_calendar_data_source_id(notion: NotionClient) -> str:
    """캘린더 DB의 data_source_id를 돌려준다. 못 찾으면 만들지 않고 에러를 낸다.

    Args:
        notion: 노션 클라이언트

    Returns:
        str: 캘린더 data_source_id
    """
    data_source_id = find_calendar_data_source_id(notion)
    if data_source_id is None:
        raise RuntimeError(
            f"'{CALENDAR_DB_TITLE}' DB를 찾지 못했습니다. 노션에 DB가 있고 봇의 연동이 "
            f"연결돼 있는지 확인하거나 {CALENDAR_DATA_SOURCE_ENV}로 지정하세요."
        )
    return data_source_id


def _from_date_filter(property_name: str, since: date) -> dict:
    """since(포함) 이후 일정만 고르는 필터. 모든 조회의 하한이다."""
    return {"property": property_name, "date": {"on_or_after": since.isoformat()}}


def _find_row_by_source(
    notion: NotionClient, calendar_id: str, source_id: str
) -> HackathonEvent | None:
    """날짜와 상관없이 그 리드에서 온 행을 찾는다. 여러 개면 가장 먼저 만든 행."""
    pages = _iter_pages(
        notion,
        calendar_id,
        filter={
            "and": [
                {"property": CALENDAR_KIND, "select": {"equals": KIND_LEAD}},
                {"property": CALENDAR_SOURCE_ID, "rich_text": {"equals": source_id}},
            ]
        },
    )
    rows = (parse_event(page, CALENDAR_PROPERTIES) for page in pages)
    return min(rows, key=lambda row: row.created_time or "", default=None)


def sync_leads_to_calendar(
    notion: NotionClient, today: date | None = None
) -> dict[str, int]:
    """동작한 날짜(포함) 이후의 리드 행사만 캘린더 DB(구분=리드)에 그대로 옮긴다.

    리드 쪽 행사 운영 캘린더처럼 확정 일정이 있고 무산·보류가 아닌 리드만 옮기며,
    해커톤명은 리드 카드 제목(기관명) 그대로 쓴다. 리드 DB와 캘린더 DB 모두 today
    이후 일정만 서버에서 걸러 읽고, 지난 행사는 읽지도 건드리지도 않는다. 다만 범위 안에
    행이 없는 행사는 출처 ID로 그 행만 찾아, 지난 날짜에서 연기됐다면 새 줄을 만들지
    않고 예전 행의 일정을 고친다.
    리드 DB는 읽기만 하며 구분=자체 행과 출처 ID가 없는 행은 건드리지 않는다.
    사람이 리드 행을 복제해 출처 ID가 겹치면 가장 먼저 만든 행만 동기화하고
    나머지는 건드리지 않는다.
    조회 범위의 리드 결과에 더는 없거나 무산·보류가 된 리드의 행은 휴지통으로
    보낸다(노션 휴지통에서 복구 가능).

    Args:
        notion: 노션 클라이언트
        today: 기준일. None이면 오늘(KST)

    Returns:
        dict[str, int]: created, updated, unchanged, removed 건수
    """
    today = today or datetime.now(KST).date()

    calendar_id = require_calendar_data_source_id(notion)
    existing = {}
    for page in _iter_pages(
        notion,
        calendar_id,
        filter={
            "and": [
                {"property": CALENDAR_KIND, "select": {"equals": KIND_LEAD}},
                _from_date_filter(CALENDAR_PROPERTIES.date, today),
            ]
        },
    ):
        row = parse_event(page, CALENDAR_PROPERTIES)
        if not row.source_id:
            continue
        kept = existing.get(row.source_id)
        if kept is None or (row.created_time or "") < (kept.created_time or ""):
            existing[row.source_id] = row

    counts = {"created": 0, "updated": 0, "unchanged": 0, "removed": 0}
    seen = set()
    lead_pages = _iter_pages(
        notion,
        find_pipeline_data_source_id(notion),
        filter=_from_date_filter(LEAD_PROPERTIES.date, today),
    )
    for page in lead_pages:
        lead = parse_event(page, LEAD_PROPERTIES)
        seen.add(lead.page_id)
        current = existing.get(lead.page_id)
        if lead.date_raw is not None and lead.end < today:
            continue
        if not is_active(lead):
            if current is not None:
                notion.pages.update(page_id=current.page_id, in_trash=True)
                counts["removed"] += 1
            continue
        if current is None:
            current = _find_row_by_source(notion, calendar_id, lead.page_id)
        mirrored = fill_times_from_note(
            replace(lead, title=lead.display_name, source_id=lead.page_id)
        )
        if current is None:
            notion.pages.create(
                parent={"type": "data_source_id", "data_source_id": calendar_id},
                properties=to_calendar_properties(mirrored),
            )
            counts["created"] += 1
        elif current.signature() != mirrored.signature():
            notion.pages.update(
                page_id=current.page_id, properties=to_calendar_properties(mirrored)
            )
            counts["updated"] += 1
        else:
            counts["unchanged"] += 1

    for source_id, row in existing.items():
        if source_id not in seen:
            notion.pages.update(page_id=row.page_id, in_trash=True)
            counts["removed"] += 1
    return counts


def fetch_calendar_events(
    notion: NotionClient, window_start: date, window_end: date
) -> list[HackathonEvent]:
    """KST 시작일이 [window_start, window_end]인 알림 대상 행사만 캘린더 DB에서 가져온다.

    노션의 날짜 필터가 시각 있는 일정을 어느 시간대 날짜로 비교하는지에 기대지 않도록
    서버에서는 앞뒤로 하루씩 넓혀 거르고, KST 시작일로 다시 거른다. window_start가
    호출 날짜 다음 날 이후이면 서버 조회 하한도 호출 날짜 이후다. 같은 리드에서 온
    행이 일정과 이름까지 같게 복제돼 있으면 한 번만 돌려준다.

    Args:
        notion: 노션 클라이언트
        window_start: 시작일 하한(포함)
        window_end: 시작일 상한(포함)

    Returns:
        list[HackathonEvent]: 알림 대상 행사
    """
    calendar_id = require_calendar_data_source_id(notion)
    date_property = CALENDAR_PROPERTIES.date
    one_day = timedelta(days=1)
    pages = _iter_pages(
        notion,
        calendar_id,
        filter={
            "and": [
                _from_date_filter(date_property, window_start - one_day),
                {
                    "property": date_property,
                    "date": {"on_or_before": (window_end + one_day).isoformat()},
                },
            ]
        },
    )
    events = {}
    for page in pages:
        event = parse_event(page, CALENDAR_PROPERTIES)
        if not is_active(event) or not window_start <= event.start <= window_end:
            continue
        key = (
            (event.source_id, event.signature()[2], event.display_name)
            if event.source_id
            else event.page_id
        )
        events.setdefault(key, event)
    return list(events.values())
