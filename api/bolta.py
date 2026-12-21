import base64
import os

import requests

BASE_URL = "https://xapi.bolta.io"
TIMEOUT_SECONDS = 30
USER_AGENT = "teammonolith-finance/1.0"


def _headers(live: bool, extra: dict | None = None) -> dict:
    key = os.environ["BOLTA_LIVE_KEY" if live else "BOLTA_TEST_KEY"]
    prefix = "live_" if live else "test_"
    if not key.startswith(prefix):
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
    return _call(
        "POST",
        "/v1/taxInvoices/issue",
        live,
        body=spec,
        headers={"Bolta-Client-Reference-Id": client_reference_id},
    )


def get_tax_invoice(issuance_key: str, live: bool) -> tuple[int, dict | None]:
    return _call("GET", f"/v1/taxInvoices/{issuance_key}", live)


def get_tax_invoice_pdf(issuance_key: str, live: bool) -> tuple[int, dict | None]:
    return _call("GET", f"/v1/taxInvoices/{issuance_key}/pdf", live)


def get_tax_invoice_issue_status(
    client_reference_id: str, live: bool
) -> tuple[int, dict | None]:
    return _call(
        "GET",
        "/v1/taxInvoices/issue/status",
        live,
        params={"clientReferenceId": client_reference_id},
    )
