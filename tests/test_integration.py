import os

import pytest
from dotenv import load_dotenv

from api import redash

load_dotenv()

pytestmark = [
    pytest.mark.external,
    pytest.mark.skipif(
        not os.environ.get("REDASH_BASE_URL"), reason="REDASH_BASE_URL 미설정"
    ),
]


async def test_list_dashboards():
    result = await redash.list_dashboards()
    assert isinstance(result["results"], list)


async def test_search_queries():
    result = await redash.search_queries(query="", page=1, page_size=5)
    assert isinstance(result["results"], list)
    assert len(result["results"]) <= 5
