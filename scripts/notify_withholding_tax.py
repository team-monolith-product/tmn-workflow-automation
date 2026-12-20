"""
매월 원천세 납부기한 알림 — 카마카마봇이 정산 담당(하영님)에게 DM

계기: 9월분 원천세(10/12 기한)를 납부서를 받고도 안 내서 12월에 가산세 약 41만 고지.
기한이 지나면 미납 항목이 홈택스 납부 목록에서 사라져 다음 납부 때도 안 보였다.

발송일 = 납부기한 당일(매월 10일, 주말·공휴일이면 다음 영업일).

사용:
    python scripts/notify_withholding_tax.py --dry-run --today 2027-01-11
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import argparse
from datetime import date, datetime, timedelta, timezone

from dotenv import load_dotenv

from service import kamakama
from service.settlement_calendar import withholding_due_date

load_dotenv()

KST = timezone(timedelta(hours=9))


def build_message(due: date) -> str:
    """원천세 알림 본문 (기한 당일에 보낸다)"""
    previous_month = (due.replace(day=1) - timedelta(days=1)).month
    return (
        f":rotating_light: *{previous_month}월분 원천세 납부기한 오늘입니다*\n\n"
        + "세무사무실 카톡 납부서 확인하고 오늘 내 주세요.\n"
        + "• 국세(근로·기타·사업소득세) → 홈택스 납부\n"
        + "• 지방소득세 → 위택스 납부\n\n"
        + "기한 지나면 홈택스 목록에서 사라졌다가 1~2달 뒤 가산세 붙어 고지돼요(9월분 약 41만 선례)."
    )


def main(dry_run: bool = False, today: date | None = None):
    """오늘이 이번 달 원천세 알림일이면 담당자에게 DM

    Args:
        dry_run: True 면 보내지 않고 출력만
        today: 날짜 강제 (시험용)
    """
    today = today or datetime.now(KST).date()
    due = withholding_due_date(today.year, today.month)
    if due != today:
        print(f"{today} 원천세 알림일 아님 (기한 {due})")
        return

    text = build_message(due)
    if dry_run:
        print(f"[dry-run] 담당자 DM\n{text}")
        return
    kamakama.get_client().chat_postMessage(channel=kamakama.admin_user_id(), text=text)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="원천세 납부기한 알림")
    parser.add_argument("--dry-run", action="store_true", help="전송 없이 콘솔 출력")
    parser.add_argument(
        "--today", type=date.fromisoformat, help="날짜 강제 (YYYY-MM-DD)"
    )
    args = parser.parse_args()
    main(dry_run=args.dry_run, today=args.today)
