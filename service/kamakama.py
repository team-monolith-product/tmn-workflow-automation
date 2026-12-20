"""
카마카마봇(정산팀 봇) 공용 설정

토큰·받는 사람은 환경변수에서 읽는다. 값이 없으면 KeyError 로 바로 멈춘다 —
조용히 다른 봇·다른 사람으로 보내지 않게.
"""

import json
import os

from slack_sdk import WebClient


def get_client() -> WebClient:
    """카마카마봇 슬랙 클라이언트"""
    return WebClient(token=os.environ["KAMAKAMA_BOT_TOKEN"])


def admin_user_id() -> str:
    """정산 담당(하영님) 슬랙 ID — DM 알림·승인 권한"""
    return os.environ["KAMAKAMA_DM_USER"]


def business_channels() -> dict[str, str]:
    """사업 이름 → 채널 ID. KAMAKAMA_CHANNELS="동행=C...,기업연계=C..." 형식"""
    raw = os.environ["KAMAKAMA_CHANNELS"]
    return dict(pair.split("=", 1) for pair in raw.split(",") if pair.strip())


def budget_sheets() -> list[dict]:
    """예산 집행률을 볼 사업 시트. name·id·tab.

    KAMAKAMA_BUDGET_SHEETS='[{"name": "동행", "id": "<시트ID>", "tab": "예산 집행 현황"}]'
    name 은 KAMAKAMA_CHANNELS 의 키와 같다. 시트 ID 를 공개 저장소에 두지 않으려고 env 로 받는다.
    """
    return json.loads(os.environ["KAMAKAMA_BUDGET_SHEETS"])


def close_channel() -> str:
    """강사비·단기인력 월 마감 안내를 보낼 채널 ID (사업운영 채널)"""
    return os.environ["KAMAKAMA_CLOSE_CHANNEL"]
