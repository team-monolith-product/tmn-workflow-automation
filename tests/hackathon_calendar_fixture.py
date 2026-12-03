"""해커톤 캘린더 테스트가 함께 쓰는 노션 페이지 픽스처"""

from service import hackathon_calendar as svc
from service.hackathon_calendar import CALENDAR_PROPERTIES, LEAD_PROPERTIES


def rich(text):
    return {"type": "rich_text", "rich_text": [{"plain_text": text}] if text else []}


def _page(
    names, title_key, extra, *, title, start, end, status, size, duration, page_id
):
    page = {
        "id": page_id,
        "url": f"https://notion.so/{page_id}",
        "properties": {
            title_key: {
                "type": "title",
                "title": [{"plain_text": title}] if title else [],
            },
            names.date: {
                "type": "date",
                "date": {"start": start, "end": end} if start else None,
            },
            names.status: {
                "type": "select",
                "select": {"name": status} if status else None,
            },
            names.size: {"type": "number", "number": size},
            names.duration: rich(duration),
        },
    }
    page["properties"].update(extra)
    return page


def make_lead_page(
    title="A대 해커톤",
    start="2026-12-08",
    end=None,
    status="수주·계약",
    size=40,
    duration="4시간",
    page_id="lead-1",
):
    return _page(
        LEAD_PROPERTIES,
        "고객·기관명",
        {},
        title=title,
        start=start,
        end=end,
        status=status,
        size=size,
        duration=duration,
        page_id=page_id,
    )


def make_calendar_page(
    title="A대 해커톤",
    start="2026-12-08",
    end=None,
    status="수주·계약",
    size=40,
    duration="4시간",
    page_id="cal-1",
    kind="리드",
    source_id="lead-1",
    client="A대 해커톤",
):
    extra = {
        CALENDAR_PROPERTIES.client: rich(client),
        svc.CALENDAR_KIND: {"type": "select", "select": {"name": kind}},
        svc.CALENDAR_SOURCE_ID: rich(source_id),
    }
    return _page(
        CALENDAR_PROPERTIES,
        svc.CALENDAR_TITLE,
        extra,
        title=title,
        start=start,
        end=end,
        status=status,
        size=size,
        duration=duration,
        page_id=page_id,
    )
