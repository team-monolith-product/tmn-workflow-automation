"""
Google Drive API 래퍼 함수
"""

from gspread.urls import DRIVE_FILES_API_V3_URL

from api.google_sheets import _get_client


def list_drive_files(
    query: str,
    account: str,
    fields: str = "nextPageToken,files(id,name,modifiedTime,webViewLink)",
) -> list[dict]:
    """서비스 계정이 볼 수 있는 드라이브 파일을 Drive 검색식으로 찾는다.

    계정에 공유된 폴더만 보인다. 그 계정의 GCP 프로젝트에 Drive API 가 켜져 있어야 한다.
    공유 드라이브 플래그가 없으면 공유 드라이브 파일이 0개로 나온다.

    Args:
        query: Drive files.list 의 q 값 (예: "'<폴더ID>' in parents and trashed=false")
        account: 자격증명 환경변수 이름 (api.google_sheets 의 *_ACCOUNT)
        fields: 응답 필드

    Returns:
        list[dict]: files 항목을 모든 페이지에서 모은 것
    """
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
