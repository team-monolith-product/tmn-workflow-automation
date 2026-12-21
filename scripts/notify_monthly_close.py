"""
매달 마지막 영업일 강사비·단기인력비 월 마감 안내 — 카마카마봇이 사업운영 채널에 발송

스케줄러가 평일 15시에 부르고, 오늘이 그 달 마지막 영업일일 때만 보낸다.
서류 마감은 다음 달 5일(10일 원천세 신고 5일 전), 주말·공휴일이면 직전 영업일.

사용:
    python scripts/notify_monthly_close.py --dry-run --today 2026-12-31
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import argparse
from datetime import date, datetime, timedelta, timezone

from dotenv import load_dotenv

from service import kamakama
from service.settlement_calendar import (
    WEEKDAY,
    last_business_day,
    monthly_close_deadline,
)

load_dotenv()

KST = timezone(timedelta(hours=9))

MESSAGE = """<!channel> :calendar: *{m}월 강사비·단기인력비 마감 안내*

{m}월분 강사비·단기인력(일용직) 지급 자료는 *{d}까지* 정리해 주세요.
{m}월에 진행된 강사·보조강사·단기인력 건이 대상입니다.

• 시트 *강사료지급 탭*에 지급 대상·금액 기입
• 증빙(계약서·출결/활동확인·통장사본·신분증)을 사업 증빙 폴더(투입구)에 업로드

{d}까지 접수된 건 기준으로 지급계산서 작성·원천세 신고·이체가 진행되며, 이후 제출분은 다음 달로 넘어갑니다.
누락·특이사항은 이 스레드나 하영님 DM으로 알려주세요."""


def build_message(year: int, month: int) -> str:
    """월 마감 안내 본문"""
    deadline = monthly_close_deadline(year, month)
    return MESSAGE.format(
        m=month,
        d=f"{deadline.month}월 {deadline.day}일({WEEKDAY[deadline.weekday()]})",
    )


def main(dry_run: bool = False, today: date | None = None):
    """오늘이 그 달 마지막 영업일이면 마감 안내를 보낸다

    Args:
        dry_run: True 면 보내지 않고 출력만
        today: 날짜 강제 (시험용)
    """
    today = today or datetime.now(KST).date()
    last = last_business_day(today.year, today.month)
    if today != last:
        print(f"{today} 월 마감 안내일 아님 (이번 달 마지막 영업일 {last})")
        return

    text = build_message(today.year, today.month)
    if dry_run:
        print(f"[dry-run] 채널 {kamakama.close_channel()}\n{text}")
        return
    kamakama.get_client().chat_postMessage(channel=kamakama.close_channel(), text=text)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="강사비·단기인력비 월 마감 안내")
    parser.add_argument("--dry-run", action="store_true", help="전송 없이 콘솔 출력")
    parser.add_argument(
        "--today", type=date.fromisoformat, help="날짜 강제 (YYYY-MM-DD)"
    )
    args = parser.parse_args()
    main(dry_run=args.dry_run, today=args.today)
