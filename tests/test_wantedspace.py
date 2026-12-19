from unittest.mock import Mock

import pytest

from api import wantedspace


def test_pagination_keeps_endpoint_and_filters(monkeypatch):
    monkeypatch.setenv("WANTEDSPACE_API_KEY", "original")
    first = Mock(status_code=200)
    first.json.return_value = {
        "results": [1],
        "next": "https://example.com/?page=2&key=other&date=other",
        "count": 2,
    }
    second = Mock(status_code=200)
    second.json.return_value = {"results": [2], "next": None, "count": 2}
    get = Mock(side_effect=[first, second])
    monkeypatch.setattr(wantedspace, "requests_get_with_retry", get)

    assert wantedspace.get_worktime("2026-12-01")["results"] == [1, 2]
    assert get.call_args.args == ("https://api.wantedspace.ai/tools/openapi/worktime/",)
    assert get.call_args.kwargs["params"] == {
        "date": "2026-12-01",
        "page": "2",
        "key": "original",
    }


@pytest.mark.parametrize("next_page", ["?page=2", None])
def test_invalid_page_sequence_fails(monkeypatch, next_page):
    response = Mock(status_code=200)
    response.json.return_value = {"results": [1], "next": next_page, "count": 3}
    get = Mock(side_effect=[response, response])
    monkeypatch.setattr(wantedspace, "requests_get_with_retry", get)

    with pytest.raises(ValueError, match="Wantedspace"):
        wantedspace.get_workevent(date="2026-12-01", type="month")
