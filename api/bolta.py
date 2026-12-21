"""
볼타(Bolta) 세금계산서 API 래퍼 함수

니뿌봇이 쓴다. 키는 BOLTA_TEST_KEY / BOLTA_LIVE_KEY 환경변수에서 읽는다.
live 키로 발행하면 국세청에 실제로 전송되고 되돌릴 수 없다. 어느 키를 쓸지는
부르는 쪽이 live 인자로 정한다 -- 이 모듈은 기본값으로 live 를 고르지 않는다.

볼타는 오류도 JSON 본문으로 준다(예: 400 "존재하지 않는 요청입니다"). 발행 거절과
응답 유실을 부르는 쪽이 갈라야 하므로 (HTTP 상태, 본문) 을 그대로 돌려준다.
"""

import base64
import os

import requests

BASE_URL = "https://xapi.bolta.io"
TIMEOUT_SECONDS = 30
# 없으면 볼타 앞단(Cloudflare)이 403(1010)으로 막은 적이 있다(하영님 PC).
USER_AGENT = "teammonolith-finance/1.0"


def _headers(live: bool, extra: dict | None = None) -> dict:
    key = os.environ["BOLTA_LIVE_KEY" if live else "BOLTA_TEST_KEY"]
    prefix = "live_" if live else "test_"
    if not key.startswith(prefix):
        # 키를 바꿔 넣는 실수로 연습이 실발행이 되거나 그 반대가 되는 것을 막는다
        raise ValueError(f"볼타 키가 {prefix} 로 시작하지 않습니다")
    token = base64.b64encode(f"{key}:".encode()).decode()
    return {
        "Authorization": f"Basic {token}",
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        **(extra or {}),
    }


def _call(
    method: str,
    path: str,
    live: bool,
    body: dict | None = None,
    headers: dict | None = None,
    params: dict | None = None,
) -> tuple[int, dict | None]:
    response = requests.request(
        method,
        BASE_URL + path,
        headers=_headers(live, headers),
        json=body,
        params=params,
        timeout=TIMEOUT_SECONDS,
    )
    return response.status_code, response.json() if response.content else None


def post_tax_invoice_issue(
    spec: dict, client_reference_id: str, live: bool
) -> tuple[int, dict | None]:
    """세금계산서 발행 요청

    Args:
        spec: 볼타 발행 본문 (date·purpose·taxType·supplier·supplied·items)
        client_reference_id: 요청 관리번호. 볼타는 한 번 쓴 번호를 다시 받지 않는다.
            응답을 못 받았을 때 get_tax_invoice_issue_status 로 상태를 찾는 열쇠다
        live: True 면 국세청 실발행

    Returns:
        tuple[int, dict | None]: HTTP 상태, 본문 (성공이면 issuanceKey 포함)
    """
    return _call(
        "POST",
        "/v1/taxInvoices/issue",
        live,
        body=spec,
        headers={"Bolta-Client-Reference-Id": client_reference_id},
    )


def get_tax_invoice(issuance_key: str, live: bool) -> tuple[int, dict | None]:
    """발행 결과 조회 (국세청 승인번호 ntsTransactionId 등)"""
    return _call("GET", f"/v1/taxInvoices/{issuance_key}", live)


def get_tax_invoice_pdf(issuance_key: str, live: bool) -> tuple[int, dict | None]:
    """PDF 다운로드 주소 조회. status 가 READY 일 때 downloadUrl 이 있고 5분 뒤 만료된다"""
    return _call("GET", f"/v1/taxInvoices/{issuance_key}/pdf", live)


def get_tax_invoice_issue_status(
    client_reference_id: str, live: bool
) -> tuple[int, dict | None]:
    """요청 관리번호로 처리 상태 조회 (발행 응답을 못 받았을 때)"""
    return _call(
        "GET",
        "/v1/taxInvoices/issue/status",
        live,
        params={"clientReferenceId": client_reference_id},
    )
