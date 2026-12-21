"""
Google Sheets 쓰기 API 래퍼 함수

api/google_sheets.py 는 일부러 읽기 전용이다(봇이 사람 시트를 고치지 못하게).
쓰기는 이 모듈만 하고, 정산 전용 계정(FINANCE_SHEET_SERVICE_ACCOUNT_JSON)만 쓴다.
그 계정에는 니뿌봇이 적는 매출장만 편집자로 공유한다 -- 계정이 곧 쓸 수 있는
시트의 범위다. 봇 도구·카탈로그에는 연결하지 않는다.
"""

import json
import os
import threading

import gspread
from google.oauth2.service_account import Credentials

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
ACCOUNT = "FINANCE_SHEET_SERVICE_ACCOUNT_JSON"
# gspread 기본은 무한 대기다
TIMEOUT_SECONDS = 30

_client: gspread.Client | None = None
_client_lock = threading.Lock()


def _get_client() -> gspread.Client:
    global _client
    with _client_lock:
        if _client is None:
            info = json.loads(os.environ[ACCOUNT])
            credentials = Credentials.from_service_account_info(info, scopes=SCOPES)
            client = gspread.authorize(credentials)
            client.set_timeout(TIMEOUT_SECONDS)
            _client = client
        return _client


def get_values(spreadsheet_id: str, range_name: str) -> dict:
    """셀 값 조회 (values.get 응답 그대로)"""
    return _get_client().open_by_key(spreadsheet_id).values_get(range_name)


def post_values_batch_update(spreadsheet_id: str, data: list[dict]) -> dict:
    """여러 범위에 값 쓰기 (values.batchUpdate 응답 그대로)

    Args:
        spreadsheet_id: 시트 ID
        data: [{"range": "탭!A1:G1", "values": [[...]]}, ...]
    """
    return (
        _get_client()
        .open_by_key(spreadsheet_id)
        .values_batch_update({"valueInputOption": "USER_ENTERED", "data": data})
    )
