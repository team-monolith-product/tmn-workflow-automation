"""
노션 API 호출을 한도 아래로 묶는 httpx 전송 계층입니다.

노션은 커넥션당 평균 초당 3회를 허용하고 넘으면 429를 돌려줍니다. 호출 지점에서
워커 수로 지키려 하면 어긋납니다. 페이지 하나를 마크다운으로 바꾸는 데도
자식이 있는 블록마다 blocks.children.list를 부르므로, "페이지 3개 동시"가
"초당 3회"가 아닙니다. 실측에서 표본 2,851행 중 1,616건이 429였고, 본문 조회
실패는 본문 0자로 취급되어 문서형 데이터베이스가 표로 잘못 판정됐습니다.

전송 계층에 두면 notion_to_md 내부 호출까지 한 계량기를 지납니다. 호출자는
동시성을 신경 쓰지 않아도 됩니다.
"""

import os
import threading
import time

import httpx
from cachetools import cached
from notion_client import Client

REQUESTS_PER_SECOND = 2.5

# 다시 칠 상태. 429는 한도 초과이고 5xx는 노션 쪽 일시 장애입니다.
#
# 5xx를 여기서 받는 이유는 열거 때문입니다. 권한 안 8.5만 페이지를 search로
# 850여 번에 나눠 받는데, 그중 한 번이 504면 한 페이지도 적재하기 전에 회차가
# 끝납니다. 2026-08-06에 실제로 그렇게 죽었습니다.
RETRY_STATUSES = {429, 502, 503, 504}

# 다시 칠 횟수. 한도는 평균이라 짧은 초과는 기다리면 풀립니다.
MAX_RETRIES = 5

# Retry-After가 없을 때 기다릴 시간. 5xx에는 이 헤더가 없어 회마다 배로
# 늘립니다. 같은 간격으로 다섯 번 치면 5초 안에 다 쓰는데, 게이트웨이가
# 그 안에 돌아오는 일은 드뭅니다.
DEFAULT_RETRY_AFTER = 1.0


class ThrottledTransport(httpx.HTTPTransport):
    """호출 간격을 벌리고 429와 5xx를 기다렸다 다시 칩니다.

    간격은 프로세스 전체에서 하나로 셉니다. 스레드풀로 동시에 불러도 실제
    호출은 여기서 줄을 섭니다.
    """

    def __init__(
        self,
        requests_per_second: float = REQUESTS_PER_SECOND,
        max_retries: int = MAX_RETRIES,
        **kwargs,
    ) -> None:
        """
        Args:
            requests_per_second: 초당 허용 호출 수
            max_retries: RETRY_STATUSES를 맞았을 때 다시 칠 횟수
            kwargs: httpx.HTTPTransport에 그대로 넘길 인자
        """
        super().__init__(**kwargs)
        self._interval = 1 / requests_per_second
        self._max_retries = max_retries
        self._lock = threading.Lock()
        self._next_at = 0.0

    def _wait_turn(self) -> None:
        """자기 차례가 올 때까지 기다립니다."""
        while True:
            with self._lock:
                now = time.monotonic()
                delay = self._next_at - now
                if delay <= 0:
                    self._next_at = now + self._interval
                    return
            time.sleep(delay)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """
        Args:
            request: 보낼 요청

        Returns:
            httpx.Response: 응답. 재시도를 다 쓰면 마지막 응답을 그대로
                돌려줍니다. 호출자가 상태를 보고 올립니다
        """
        read_only = request.method == "GET" or (
            request.method == "POST"
            and request.url.path.endswith(("/search", "/query"))
        )
        for attempt in range(self._max_retries + 1):
            self._wait_turn()
            response = super().handle_request(request)
            if response.status_code not in RETRY_STATUSES or (
                not read_only and response.status_code != 429
            ):
                return response

            retry_after = response.headers.get("Retry-After")
            delay = (
                float(retry_after) if retry_after else DEFAULT_RETRY_AFTER * 2**attempt
            )
            if response.status_code == 429:
                with self._lock:
                    self._next_at = max(self._next_at, time.monotonic() + delay)
            if attempt == self._max_retries:
                return response
            response.close()
            if response.status_code != 429:
                time.sleep(delay)
        return response


@cached(cache={}, condition=threading.Condition())
def get_notion_client() -> Client:
    return Client(
        auth=os.environ["NOTION_TOKEN"].strip(),
        notion_version="2025-09-03",
        client=httpx.Client(transport=ThrottledTransport()),
    )
