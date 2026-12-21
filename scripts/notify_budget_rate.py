import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import argparse
from datetime import date, datetime, timedelta, timezone
from functools import partial

from dotenv import load_dotenv

from api.google_sheets import FINANCE_ACCOUNT, get_spreadsheet_values_batch
from service import kamakama
from service.budget_rate import analyze_budget, build_budget_message
from service.scheduled_notice import send_once
from service.settlement_calendar import is_first_settlement_day_of_month

load_dotenv()

KST = timezone(timedelta(hours=9))


def read_budget_tab(spreadsheet_id: str, tab: str) -> tuple[list[list], list[list]]:
    escaped = tab.replace("'", "''")
    ranges = [f"'{escaped}'!A:Z"]
    values = get_spreadsheet_values_batch(
        spreadsheet_id, ranges, account=FINANCE_ACCOUNT
    )["valueRanges"][0].get("values", [])
    formulas = get_spreadsheet_values_batch(
        spreadsheet_id, ranges, value_render_option="FORMULA", account=FINANCE_ACCOUNT
    )["valueRanges"][0].get("values", [])
    return values, formulas


def main(
    dry_run: bool = False,
    today: date | None = None,
    force: bool = False,
    only: str | None = None,
):
    today = today or datetime.now(KST).date()
    if not force and not is_first_settlement_day_of_month(today):
        print(f"{today} 이번 달 첫 정산일 아님")
        return

    channels = kamakama.business_channels()
    failures: list[tuple[str, Exception]] = []
    for sheet in kamakama.budget_sheets():
        name = sheet["name"]
        if only and only != name:
            continue
        notify = partial(notify_business, sheet, channels.get(name), today, dry_run)
        try:
            if dry_run:
                notify()
            else:
                send_once("budget_rate", f"{today:%Y-%m}:{name}", notify)
        except Exception as error:
            print(f"[{name}] 실패: {error!r}")
            failures.append((name, error))
    if failures:
        summary = ", ".join(f"{name}: {error!r}" for name, error in failures)
        raise RuntimeError(
            f"예산 집행률 알림 {len(failures)}개 사업 실패 — {summary}"
        ) from failures[0][1]


def notify_business(
    sheet: dict, channel: str | None, today: date, dry_run: bool
) -> None:
    name, spreadsheet_id, tab = sheet["name"], sheet["id"], sheet["tab"]
    values, formulas = read_budget_tab(spreadsheet_id, tab)
    items = analyze_budget(values, formulas)
    text = build_budget_message(name, spreadsheet_id, items, today)
    print(f"[{name}] 판정 {len(items)}항목 → 채널 {channel or '미등록(발송 생략)'}")
    if text is None or channel is None:
        return
    if dry_run:
        print(f"[dry-run]\n{text}")
        return
    kamakama.get_client().chat_postMessage(channel=channel, text=text)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="월 1회 예산 집행률 점검 알림")
    parser.add_argument("--dry-run", action="store_true", help="전송 없이 콘솔 출력")
    parser.add_argument(
        "--today", type=date.fromisoformat, help="날짜 강제 (YYYY-MM-DD)"
    )
    parser.add_argument("--force", action="store_true", help="첫 정산일 판정 건너뜀")
    parser.add_argument("--biz", help="한 사업만 (표시 이름)")
    args = parser.parse_args()
    main(dry_run=args.dry_run, today=args.today, force=args.force, only=args.biz)
