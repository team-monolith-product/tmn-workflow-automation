import json
import os
import threading
import uuid

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials

READ_ACCOUNT = "KAMAKAMA_DRIVE_SERVICE_ACCOUNT_JSON"
WRITE_ACCOUNT = "FINANCE_SHEET_SERVICE_ACCOUNT_JSON"
READ_SCOPES = [
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/spreadsheets.readonly",
]
WRITE_SCOPES = ["https://www.googleapis.com/auth/drive"]
DRIVE_URL = "https://www.googleapis.com/drive/v3/files"
UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
SHEETS_URL = "https://sheets.googleapis.com/v4/spreadsheets"
TIMEOUT_SECONDS = 60

_sessions: dict[str, AuthorizedSession] = {}
_lock = threading.Lock()


def _session(account: str, scopes: list[str]) -> AuthorizedSession:
    with _lock:
        if account not in _sessions:
            info = json.loads(os.environ[account])
            credentials = Credentials.from_service_account_info(info, scopes=scopes)
            _sessions[account] = AuthorizedSession(credentials)
        return _sessions[account]


def _reader() -> AuthorizedSession:
    return _session(READ_ACCOUNT, READ_SCOPES)


def _get(url: str, params: dict) -> dict:
    response = _reader().get(url, params=params, timeout=TIMEOUT_SECONDS)
    response.raise_for_status()
    return response.json()


def get_files(query: str, drive_id: str, page_size: int) -> dict:
    return _get(
        DRIVE_URL,
        {
            "q": query,
            "corpora": "drive",
            "driveId": drive_id,
            "supportsAllDrives": True,
            "includeItemsFromAllDrives": True,
            "pageSize": page_size,
            "orderBy": "modifiedTime desc",
            "fields": "files(id,name,mimeType,modifiedTime,size,parents,webViewLink)",
        },
    )


def get_file(file_id: str) -> dict:
    return _get(
        f"{DRIVE_URL}/{file_id}",
        {
            "supportsAllDrives": True,
            "fields": "id,name,mimeType,size,driveId,parents,webViewLink",
        },
    )


def get_file_media(file_id: str) -> bytes:
    response = _reader().get(
        f"{DRIVE_URL}/{file_id}",
        params={"alt": "media", "supportsAllDrives": True},
        timeout=TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.content


def get_file_export(file_id: str, mime_type: str) -> bytes:
    response = _reader().get(
        f"{DRIVE_URL}/{file_id}/export",
        params={"mimeType": mime_type},
        timeout=TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.content


def get_spreadsheet(spreadsheet_id: str) -> dict:
    return _get(
        f"{SHEETS_URL}/{spreadsheet_id}",
        {"fields": "properties.title,sheets.properties(title,gridProperties)"},
    )


def get_values_batch(spreadsheet_id: str, ranges: list[str]) -> dict:
    return _get(
        f"{SHEETS_URL}/{spreadsheet_id}/values:batchGet",
        {"ranges": ranges, "valueRenderOption": "FORMATTED_VALUE"},
    )


def post_file_upload(name: str, parent_id: str, content: bytes, mime_type: str) -> dict:
    metadata = json.dumps({"name": name, "parents": [parent_id]})
    boundary = uuid.uuid4().hex
    body = (
        (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{metadata}\r\n--{boundary}\r\nContent-Type: {mime_type}\r\n\r\n"
        ).encode()
        + content
        + f"\r\n--{boundary}--".encode()
    )
    response = _session(WRITE_ACCOUNT, WRITE_SCOPES).post(
        UPLOAD_URL,
        params={
            "uploadType": "multipart",
            "supportsAllDrives": True,
            "fields": "id,name",
        },
        data=body,
        headers={"Content-Type": f"multipart/related; boundary={boundary}"},
        timeout=TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()
