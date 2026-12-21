"""
주간 사업별 정산 알림 — 카마카마봇이 정산 담당(하영님)에게 DM

정산일은 금요일. 금요일이 공휴일이면 그 주의 직전 영업일에 보낸다. 스케줄러가 평일 10시에 부르고, 오늘이 정산일일 때만 보낸다.

사업별 마지막 감사일은 드라이브 감사 기록 폴더(KAMAKAMA_AUDIT_FOLDER_ID)의
파일 이름 "YYYY-MM-DD_감사_<사업>" 에서 읽는다. 폴더는 정산 전용 서비스 계정
(FINANCE_SHEET_SERVICE_ACCOUNT_JSON)에 공유되어 있어야 한다.

사용:
    python scripts/notify_weekly_settlement.py --dry-run
    python scripts/notify_weekly_settlement.py --dry-run --today 2026-12-18
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import argparse
import os
import re
from datetime import date, datetime, timedelta, timezone

from dotenv import load_dotenv

from api.google_drive import list_drive_files
from api.google_sheets import FINANCE_ACCOUNT
from service import kamakama
from service.settlement_calendar import WEEKDAY, weekly_send_day

load_dotenv()

KST = timezone(timedelta(hours=9))
# 정기 회차 대상 (선도교사 1·2권역은 정산 종료로 제외)
BUSINESSES = [
    "동행",
    "기업연계",
    "찾학컨",
    "K-STEM",
    "성동광진",
    "챌린지",
    "울산",
    "AI교육센터",
]
ALIAS = {"모두의AI챌린지": "챌린지"}
AUDIT_NAME_RE = re.compile(r"(\d{4}-\d{2}-\d{2})_(?:전체)?감사_(.+?)(?:\.\w+)?$")
STALE_DAYS = 7


def last_audits(file_names: list[str]) -> dict[str, date]:
    """감사 기록 파일 이름에서 사업별 마지막 감사 날짜를 뽑는다.

    Args:
        file_names: 드라이브 파일 이름 목록 (예: "2026-12-11_감사_동행.md")

    Returns:
        dict[str, date]: 사업 이름 → 마지막 감사일
    """
    last: dict[str, date] = {}
    for name in file_names:
        match = AUDIT_NAME_RE.match(name)
        if not match:
            continue
        business = re.sub(r"_(v\d+|최종|회차|재감사|행.*)$", "", match.group(2))
        business = ALIAS.get(business, business)
        day = date.fromisoformat(match.group(1))
        if business not in last or day > last[business]:
            last[business] = day
    return last


def fetch_audit_file_names(folder_id: str) -> list[str]:
    """감사 기록 폴더에서 이름에 '감사'가 든 파일 이름"""
    files = list_drive_files(
        f"'{folder_id}' in parents and name contains '감사' and trashed=false",
        account=FINANCE_ACCOUNT,
        fields="nextPageToken,files(name)",
    )
    return [f["name"] for f in files]


def build_message(today: date, audits: dict[str, date] | None) -> str:
    """주간 정산 알림 본문

    Args:
        today: 오늘
        audits: 사업별 마지막 감사일. None 이면 감사 기록 폴더가 설정되지 않은 것
    """
    lines = []
    for business in BUSINESSES:
        if audits is None:
            break
        day = audits.get(business)
        if day is None:
            lines.append(f":grey_question: {business} — 감사 기록 없음")
            continue
        gap = (today - day).days
        mark = ":warning:" if gap > STALE_DAYS else ":white_check_mark:"
        lines.append(
            f"{mark} {business} — 마지막 감사 {day.month}/{day.day} ({gap}일 전)"
        )
    if audits is None:
        body = "감사 기록 폴더(KAMAKAMA_AUDIT_FOLDER_ID)가 설정되지 않아 사업별 감사일은 빠졌어요."
    else:
        body = "\n".join(lines) + f"\n\n({STALE_DAYS}일 넘은 사업 :warning:)"
    return (
        f":bell: *{today.month}/{today.day}({WEEKDAY[today.weekday()]})"
        " 주간 사업별 정산 날입니다*\n\n" + body
    )


def main(dry_run: bool = False, today: date | None = None):
    """오늘이 이번 주 정산일이면 담당자에게 DM

    Args:
        dry_run: True 면 보내지 않고 출력만
        today: 날짜 강제 (시험용)
    """
    today = today or datetime.now(KST).date()
    send_day = weekly_send_day(today)
    if send_day != today:
        print(f"{today} 정산 알림일 아님 (이번 주 발송일 {send_day})")
        return

    folder_id = os.environ.get("KAMAKAMA_AUDIT_FOLDER_ID")
    audits = last_audits(fetch_audit_file_names(folder_id)) if folder_id else None
    text = build_message(today, audits)

    if dry_run:
        print(f"[dry-run] 담당자 DM\n{text}")
        return
    kamakama.get_client().chat_postMessage(channel=kamakama.admin_user_id(), text=text)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="주간 사업별 정산 알림")
    parser.add_argument("--dry-run", action="store_true", help="전송 없이 콘솔 출력")
    parser.add_argument(
        "--today", type=date.fromisoformat, help="날짜 강제 (YYYY-MM-DD)"
    )
    args = parser.parse_args()
    main(dry_run=args.dry_run, today=args.today)
