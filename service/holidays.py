from datetime import date
from threading import Condition

from cachetools import TTLCache, cached
from requests import RequestException

from api.data_go_kr import get_rest_de_info


@cached(cache=TTLCache(maxsize=36, ttl=6 * 3600), condition=Condition())
def _fetch_holidays(year: int, month: int) -> frozenset[date]:
    data = get_rest_de_info(year, month)
    items = data["response"]["body"]["items"]
    if not items:
        return frozenset()
    entries = items["item"]
    if isinstance(entries, dict):
        entries = [entries]
    return frozenset(
        date.fromisoformat(str(entry["locdate"]))
        for entry in entries
        if entry["isHoliday"] == "Y"
    )


def get_public_holidays(year: int, month: int) -> frozenset[date]:
    try:
        holidays = _fetch_holidays(year, month)
    except (RequestException, KeyError, TypeError, ValueError) as exc:
        print(f"[holidays] {year}-{month:02d} 공휴일 조회 실패 ({type(exc).__name__})")
        holidays = frozenset()

    if month == 5:
        return holidays | {date(year, 5, 1)}
    if (year, month) == (2026, 8):
        return holidays | {date(2026, 8, 17)}
    return holidays
