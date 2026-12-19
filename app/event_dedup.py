from cachetools import TTLCache

# 5분 TTL, 최대 1000개 이벤트 추적
_processed_events: TTLCache = TTLCache(maxsize=1000, ttl=300)


def is_duplicate_event(body: dict) -> bool:
    """이미 처리 중이거나 처리된 이벤트인지 확인합니다.

    Args:
        body: Slack 이벤트 body (event_id 포함)

    Returns:
        True이면 중복 이벤트이므로 스킵해야 합니다.
    """
    event_id = body.get("event_id")
    if not event_id:
        return False

    key = (body.get("api_app_id"), event_id)
    if key in _processed_events:
        return True

    _processed_events[key] = True
    return False
