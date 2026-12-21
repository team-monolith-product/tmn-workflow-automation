import json
import os
import threading

import gspread
from google.oauth2.service_account import Credentials

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
ACCOUNT = "FINANCE_SHEET_SERVICE_ACCOUNT_JSON"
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
    return _get_client().open_by_key(spreadsheet_id).values_get(range_name)


def post_values_batch_update(spreadsheet_id: str, data: list[dict]) -> dict:
    return (
        _get_client()
        .open_by_key(spreadsheet_id)
        .values_batch_update({"valueInputOption": "USER_ENTERED", "data": data})
    )


def get_data_validation(spreadsheet_id: str, range_name: str) -> dict:
    return (
        _get_client()
        .open_by_key(spreadsheet_id)
        .fetch_sheet_metadata(
            params={
                "ranges": range_name,
                "fields": "sheets.data.rowData.values.dataValidation",
            }
        )
    )


def get_values_batch(spreadsheet_id: str, ranges: list[str]) -> dict:
    return _get_client().open_by_key(spreadsheet_id).values_batch_get(ranges)
