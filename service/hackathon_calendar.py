"""
짓다 운영 캘린더 서비스

노션 「짓다 해커톤 리드 관리」의 리드 파이프라인 DB를 그대로 따라가는
「짓다 운영 캘린더」 DB를 만들고 동기화한다. 캘린더 DB에는 사람이 직접
입력하는 자체 해커톤(구분=자체)도 함께 둔다. 동기화는 구분=리드 행만 건드린다.
"""

import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from notion_client import Client as NotionClient

KST = ZoneInfo("Asia/Seoul")

LEAD_PAGE_ID = "37c1cc82-0da6-8195-aff1-d1412e698e36"
PIPELINE_DB_TITLE = "리드 파이프라인"
CALENDAR_DB_TITLE = "짓다 운영 캘린더"
CALENDAR_PARENT_PAGE_ID = os.environ.get(
    "HACKATHON_CALENDAR_PARENT_PAGE_ID", "42a1cc82-0da6-80ed-9147-d067852edd39"
)

LOOKBACK_DAYS = 7
KIND_LEAD = "리드"
KIND_OWN = "자체"
EXCLUDED_STATUSES = {"무산", "보류", "취소"}


@dataclass(frozen=True)
class PropertyNames:
    """DB별 속성 이름"""

    date: str
    status: str
    assignee: str
    size: str
    duration: str
    place: str
    client: str | None = None


LEAD_PROPERTIES = PropertyNames(
    date="🗓 행사일정(확정)",
    status="진행상태",
    assignee="담당",
    size="규모(명)",
    duration="진행시간(본대회)",
    place="📍 행사 장소",
)

CALENDAR_PROPERTIES = PropertyNames(
    date="일정",
    status="진행상태",
    assignee="담당",
    size="규모(명)",
    duration="시간",
    place="장소",
    client="행사 업체",
)
CALENDAR_TITLE = "행사 이름"
CALENDAR_KIND = "구분"
CALENDAR_SOURCE_ID = "출처 ID"
CALENDAR_LEAD_URL = "리드 카드"


@dataclass(frozen=True)
class HackathonEvent:
    """캘린더에 올라가는 해커톤 행사 하나"""

    title: str
    client: str | None
    date_raw: dict | None
    status: str
    assignees: list[dict]
    size: int | None
    duration: str | None
    place: str | None
    url: str
    kind: str = KIND_OWN
    source_id: str | None = None
    page_id: str | None = field(default=None, compare=False)

    @property
    def start(self) -> date | None:
        """KST 기준 시작일"""
        return _to_kst_date(self.date_raw["start"]) if self.date_raw else None

    @property
    def end(self) -> date | None:
        """KST 기준 종료일. 종료가 없으면 시작일"""
        if not self.date_raw:
            return None
        return _to_kst_date(self.date_raw["end"] or self.date_raw["start"])

    def signature(self) -> tuple:
        """동기화에서 바뀌었는지 비교하는 값"""
        return (
            self.title,
            self.client,
            (self.date_raw["start"], self.date_raw["end"]) if self.date_raw else None,
            self.status,
            tuple(a["id"] for a in self.assignees),
            self.size,
            self.duration,
            self.place,
        )


def _to_kst_date(value: str) -> date:
    """노션 날짜 문자열(날짜 또는 시각 포함)을 KST 날짜로 바꾼다."""
    if "T" not in value:
        return date.fromisoformat(value)
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.date()
    return parsed.astimezone(KST).date()


def _plain_text(prop: dict) -> str | None:
    """title·rich_text·select·status·number 속성을 문자열로 바꾼다."""
    kind = prop["type"]
    if kind in ("title", "rich_text"):
        text = "".join(part["plain_text"] for part in prop[kind])
        return text or None
    if kind in ("select", "status"):
        return prop[kind]["name"] if prop[kind] else None
    if kind == "number":
        return None if prop["number"] is None else str(prop["number"])
    raise ValueError(f"지원하지 않는 속성 타입: {kind}")


def parse_event(page: dict, names: PropertyNames) -> HackathonEvent:
    """노션 페이지를 행사로 바꾼다. 일정이 비어 있어도 행사로 돌려준다.

    names.client가 없는 DB(리드 파이프라인)는 제목이 곧 고객·기관명이다.
    """
    props = page["properties"]
    title_prop = next(p for p in props.values() if p["type"] == "title")
    date_value = props[names.date]["date"]
    size = _plain_text(props[names.size]) if names.size in props else None
    assignees = (
        [
            {
                "id": u["id"],
                "name": u.get("name"),
                "email": (u.get("person") or {}).get("email"),
            }
            for u in props[names.assignee]["people"]
        ]
        if names.assignee in props
        else []
    )
    kind_prop = props.get(CALENDAR_KIND)
    source_prop = props.get(CALENDAR_SOURCE_ID)
    title = _plain_text(title_prop) or "(제목 없음)"
    client = _plain_text(props[names.client]) if names.client in props else title
    return HackathonEvent(
        title=title,
        client=client,
        date_raw=(
            {"start": date_value["start"], "end": date_value["end"]}
            if date_value
            else None
        ),
        status=_plain_text(props[names.status]) or "",
        assignees=assignees,
        size=int(float(size)) if size else None,
        duration=(
            _plain_text(props[names.duration]) if names.duration in props else None
        ),
        place=_plain_text(props[names.place]) if names.place in props else None,
        url=page["url"],
        kind=_plain_text(kind_prop) if kind_prop else KIND_LEAD,
        source_id=_plain_text(source_prop) if source_prop else page["id"],
        page_id=page["id"],
    )


def _text_prop(value: str | None) -> dict:
    return {"rich_text": [{"text": {"content": value}}] if value else []}


def to_calendar_properties(event: HackathonEvent) -> dict:
    """리드 행사를 캘린더 DB 행의 속성 값으로 바꾼다."""
    names = CALENDAR_PROPERTIES
    return {
        CALENDAR_TITLE: {"title": [{"text": {"content": event.title}}]},
        names.client: _text_prop(event.client),
        names.date: {"date": event.date_raw},
        names.status: {"select": {"name": event.status} if event.status else None},
        names.assignee: {"people": [{"id": a["id"]} for a in event.assignees]},
        names.size: {"number": event.size},
        names.duration: _text_prop(event.duration),
        names.place: _text_prop(event.place),
        CALENDAR_KIND: {"select": {"name": KIND_LEAD}},
        CALENDAR_SOURCE_ID: _text_prop(event.source_id),
        CALENDAR_LEAD_URL: {"url": event.url},
    }


def is_active(event: HackathonEvent) -> bool:
    """알림 대상인지 판단한다. 일정이 있고 무산·보류·취소가 아니어야 한다."""
    return event.date_raw is not None and event.status not in EXCLUDED_STATUSES


def new_notion_client() -> NotionClient:
    return NotionClient(auth=os.environ["NOTION_TOKEN"], notion_version="2025-09-03")


def _iter_pages(notion: NotionClient, data_source_id: str, **body):
    """DB 쿼리 결과를 100건씩 받아 페이지 하나씩 내준다. 전체를 메모리에 쌓지 않는다."""
    cursor = None
    while True:
        kwargs = {"data_source_id": data_source_id, "page_size": 100, **body}
        if cursor:
            kwargs["start_cursor"] = cursor
        resp = notion.data_sources.query(**kwargs)
        yield from resp["results"]
        if not resp["has_more"]:
            return
        cursor = resp["next_cursor"]


def find_pipeline_data_source_id(notion: NotionClient) -> str:
    """리드 관리 페이지 안의 「리드 파이프라인」 DB에서 data_source_id를 찾는다."""
    cursor = None
    while True:
        kwargs = {"block_id": LEAD_PAGE_ID, "page_size": 100}
        if cursor:
            kwargs["start_cursor"] = cursor
        resp = notion.blocks.children.list(**kwargs)
        for block in resp["results"]:
            if (
                block["type"] == "child_database"
                and PIPELINE_DB_TITLE in block["child_database"]["title"]
            ):
                database = notion.databases.retrieve(database_id=block["id"])
                return database["data_sources"][0]["id"]
        if not resp["has_more"]:
            raise RuntimeError(
                f"'{PIPELINE_DB_TITLE}' DB를 리드 관리 페이지에서 찾지 못했습니다."
            )
        cursor = resp["next_cursor"]


def find_calendar_data_source_id(notion: NotionClient) -> str | None:
    """제목으로 「짓다 운영 캘린더」 data_source를 찾는다. 없으면 None."""
    resp = notion.search(
        query=CALENDAR_DB_TITLE,
        filter={"property": "object", "value": "data_source"},
    )
    for item in resp["results"]:
        title = "".join(part["plain_text"] for part in item["title"])
        if title == CALENDAR_DB_TITLE and not item.get("in_trash"):
            return item["id"]
    return None


def create_calendar_database(notion: NotionClient) -> str:
    """상위 페이지 아래에 캘린더 DB를 만들고 data_source_id를 돌려준다."""
    names = CALENDAR_PROPERTIES
    database = notion.databases.create(
        parent={"type": "page_id", "page_id": CALENDAR_PARENT_PAGE_ID},
        title=[{"type": "text", "text": {"content": CALENDAR_DB_TITLE}}],
        initial_data_source={
            "properties": {
                CALENDAR_TITLE: {"title": {}},
                names.client: {"rich_text": {}},
                names.date: {"date": {}},
                CALENDAR_KIND: {
                    "select": {
                        "options": [
                            {"name": KIND_LEAD, "color": "blue"},
                            {"name": KIND_OWN, "color": "green"},
                        ]
                    }
                },
                names.status: {"select": {}},
                names.assignee: {"people": {}},
                names.size: {"number": {"format": "number"}},
                names.duration: {"rich_text": {}},
                names.place: {"rich_text": {}},
                CALENDAR_LEAD_URL: {"url": {}},
                CALENDAR_SOURCE_ID: {"rich_text": {}},
            }
        },
    )
    return database["data_sources"][0]["id"]


def ensure_calendar_data_source_id(notion: NotionClient) -> str:
    """캘린더 DB가 없으면 만들고 data_source_id를 돌려준다."""
    return find_calendar_data_source_id(notion) or create_calendar_database(notion)


def _upcoming_filter(property_name: str, since: date) -> dict:
    return {"property": property_name, "date": {"on_or_after": since.isoformat()}}


def sync_leads_to_calendar(
    notion: NotionClient, today: date | None = None
) -> dict[str, int]:
    """오늘 이후의 리드 행사를 캘린더 DB(구분=리드)에 그대로 옮긴다.

    리드 쪽 행사 운영 캘린더처럼 확정 일정이 있고 무산·보류가 아닌 리드만 옮기며,
    제목은 리드 카드 제목(고객·기관명) 그대로 쓴다. 지난 행사는 읽지도 건드리지도
    않는다. 여러 날에 걸친 행사가 진행 중일 수 있어 시작일을 LOOKBACK_DAYS만큼
    거슬러 조회하되, 종료일이 오늘 이전이면 건너뛴다. 리드 DB는 읽기만 하고,
    구분=자체 행과 리드 DB는 건드리지 않는다. 조회 범위의 리드 결과에 더는 없거나
    무산·보류가 된 리드의 행은 휴지통으로 보낸다(노션 휴지통에서 복구 가능).

    Args:
        notion: 노션 클라이언트
        today: 기준일. None이면 오늘(KST)

    Returns:
        dict[str, int]: created, updated, unchanged, removed 건수
    """
    today = today or datetime.now(KST).date()
    since = today - timedelta(days=LOOKBACK_DAYS)

    lead_events = [
        parse_event(page, LEAD_PROPERTIES)
        for page in _iter_pages(
            notion,
            find_pipeline_data_source_id(notion),
            filter=_upcoming_filter(LEAD_PROPERTIES.date, since),
        )
    ]
    calendar_id = ensure_calendar_data_source_id(notion)
    existing = {
        e.source_id: e
        for e in (
            parse_event(page, CALENDAR_PROPERTIES)
            for page in _iter_pages(
                notion,
                calendar_id,
                filter={
                    "and": [
                        {"property": CALENDAR_KIND, "select": {"equals": KIND_LEAD}},
                        _upcoming_filter(CALENDAR_PROPERTIES.date, since),
                    ]
                },
            )
        )
    }

    counts = {"created": 0, "updated": 0, "unchanged": 0, "removed": 0}
    seen = set()
    for lead in lead_events:
        seen.add(lead.page_id)
        current = existing.get(lead.page_id)
        if lead.date_raw is not None and lead.end < today:
            continue
        if not is_active(lead):
            if current is not None:
                notion.pages.update(page_id=current.page_id, in_trash=True)
                counts["removed"] += 1
            continue
        mirrored = HackathonEvent(**{**lead.__dict__, "source_id": lead.page_id})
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
    """기간이 [window_start, window_end] 근처인 알림 대상 행사만 캘린더 DB에서 가져온다.

    여러 날에 걸친 행사가 window_start 전에 시작했을 수 있어 시작일을
    LOOKBACK_DAYS만큼 거슬러 조회한다. 정확한 겹침 판단은 호출자가 한다.
    지난 행사 전체를 읽지 않도록 시작일 상한·하한을 모두 서버에서 건다.
    """
    calendar_id = find_calendar_data_source_id(notion)
    if calendar_id is None:
        raise RuntimeError(
            f"'{CALENDAR_DB_TITLE}' DB가 없습니다. 동기화 작업이 먼저 DB를 만듭니다."
        )
    since = window_start - timedelta(days=LOOKBACK_DAYS)
    date_property = CALENDAR_PROPERTIES.date
    pages = _iter_pages(
        notion,
        calendar_id,
        filter={
            "and": [
                _upcoming_filter(date_property, since),
                {
                    "property": date_property,
                    "date": {"on_or_before": window_end.isoformat()},
                },
            ]
        },
    )
    events = (parse_event(page, CALENDAR_PROPERTIES) for page in pages)
    return [e for e in events if is_active(e)]
