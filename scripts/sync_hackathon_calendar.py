"""
리드 파이프라인의 행사 일정을 노션 「짓다 운영 캘린더」에 동기화한다.

리드 DB는 읽기만 한다. 구분=리드 행만 덮어쓰고, 구분=자체(사람이 직접 입력한
해커톤)는 건드리지 않는다.

주기 작업으로 돌리지 않는다. 주간 계획과 전날 알림이 보내기 직전에 한 번씩 실행하며,
표를 바로 맞추고 싶을 때 직접 실행할 수도 있다.

실행: python scripts/sync_hackathon_calendar.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv

from service.hackathon_calendar import new_notion_client, sync_leads_to_calendar

load_dotenv()


def main() -> None:
    counts = sync_leads_to_calendar(new_notion_client())
    print(
        "[sync_hackathon_calendar] "
        f"생성 {counts['created']} · 수정 {counts['updated']} · "
        f"변경 없음 {counts['unchanged']} · 제거 {counts['removed']}"
    )


if __name__ == "__main__":
    main()
