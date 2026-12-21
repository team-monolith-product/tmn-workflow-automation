from gspread.urls import DRIVE_FILES_API_V3_URL

from api.google_sheets import _get_client


def list_drive_files(
    query: str,
    account: str,
    fields: str = "nextPageToken,files(id,name,modifiedTime,webViewLink)",
) -> list[dict]:
    client = _get_client(account)
    params = {
        "q": query,
        "pageSize": 1000,
        "supportsAllDrives": True,
        "includeItemsFromAllDrives": True,
        "fields": fields,
    }
    files: list[dict] = []
    while True:
        payload = client.http_client.request(
            "get", DRIVE_FILES_API_V3_URL, params=params
        ).json()
        files.extend(payload.get("files", []))
        token = payload.get("nextPageToken")
        if not token:
            return files
        params["pageToken"] = token
