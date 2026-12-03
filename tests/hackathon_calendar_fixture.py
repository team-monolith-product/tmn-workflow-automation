"""해커톤 캘린더 테스트가 함께 쓰는 노션 페이지 픽스처"""

from service import hackathon_calendar as svc
from service.hackathon_calendar import CALENDAR_PROPERTIES, LEAD_PROPERTIES


def _build_page(
    names, extra, *, title, start, end, status, email, size, place, duration, page_id
):
    page = {
        "id": page_id,
        "url": f"https://notion.so/{page_id}",
        "properties": {
            "이름": {"type": "title", "title": [{"plain_text": title}]},
            names.date: {
                "type": "date",
                "date": {"start": start, "end": end} if start else None,
            },
            names.status: {
                "type": "select",
                "select": {"name": status} if status else None,
            },
            names.assignee: {
                "type": "people",
                "people": [{"id": "u1", "name": "세윤", "person": {"email": email}}],
            },
            names.size: {"type": "number", "number": size},
            names.duration: {
                "type": "rich_text",
                "rich_text": [{"plain_text": duration}] if duration else [],
            },
            names.place: {
                "type": "rich_text",
                "rich_text": [{"plain_text": place}] if place else [],
            },
        },
    }
    page["properties"].update(extra)
    return page


def make_lead_page(
    title="A대 해커톤",
    start="2026-12-08",
    end=None,
    status="수주·계약",
    email="ksy@team-mono.com",
    size=40,
    place="서울 A대",
    duration="4시간",
    page_id="lead-1",
):
    return _build_page(
        LEAD_PROPERTIES,
        {},
        title=title,
        start=start,
        end=end,
        status=status,
        email=email,
        size=size,
        place=place,
        duration=duration,
        page_id=page_id,
    )


def make_calendar_page(
    title="A대 해커톤",
    start="2026-12-08",
    end=None,
    status="수주·계약",
    email="ksy@team-mono.com",
    size=40,
    place="서울 A대",
    duration="4시간",
    page_id="cal-1",
    kind="리드",
    source_id="lead-1",
    client="A대 해커톤",
):
    extra = {
        svc.CALENDAR_PROPERTIES.client: {
            "type": "rich_text",
            "rich_text": [{"plain_text": client}] if client else [],
        },
        svc.CALENDAR_KIND: {"type": "select", "select": {"name": kind}},
        svc.CALENDAR_SOURCE_ID: {
            "type": "rich_text",
            "rich_text": [{"plain_text": source_id}] if source_id else [],
        },
    }
    return _build_page(
        CALENDAR_PROPERTIES,
        extra,
        title=title,
        start=start,
        end=end,
        status=status,
        email=email,
        size=size,
        place=place,
        duration=duration,
        page_id=page_id,
    )
