import base64
import json
from unittest.mock import Mock

from service import pr_security_source as source


def action(name, arguments):
    return {
        "name": name,
        "turn_id": "turn_review",
        "call_id": "call_source",
        "arguments": arguments,
    }


def test_repository_source_searches_organization_and_pins_reads(monkeypatch):
    sha = "a" * 40
    token = Mock(return_value="test-installation-token")
    lookup = source.RepositorySource("team-monolith-product/frontend", token)
    get = Mock(
        side_effect=[
            Mock(**{"json.return_value": {"visibility": "private"}}),
            Mock(
                **{
                    "json.return_value": {
                        "items": [
                            {
                                "repository": {
                                    "full_name": "team-monolith-product/backend",
                                    "name": "backend",
                                },
                                "path": "src/api.py",
                            },
                            {
                                "repository": {
                                    "full_name": "another-owner/backend",
                                    "name": "backend",
                                },
                                "path": "src/api.py",
                            },
                        ]
                    }
                }
            ),
            Mock(**{"json.return_value": {"visibility": "private"}}),
            Mock(**{"json.return_value": {"sha": sha}}),
            Mock(
                **{
                    "json.return_value": {
                        "type": "file",
                        "encoding": "base64",
                        "size": 6,
                        "content": base64.b64encode(b"source").decode(),
                    }
                }
            ),
        ]
    )
    monkeypatch.setattr(source.httpx, "get", get)

    search = lookup.tool_result(action("search_repository_code", {"query": "handler"}))
    assert search["success"]
    assert json.loads(search["output"]) == {
        "results": [{"repository": "backend", "path": "src/api.py"}]
    }

    read = lookup.tool_result(
        action(
            "read_repository_file",
            {"repository": "backend", "path": "src/api.py", "ref": "develop"},
        )
    )
    assert read["success"]
    assert json.loads(read["output"]) == {
        "repository": "backend",
        "path": "src/api.py",
        "commit": sha,
        "content": "source",
    }

    assert lookup.used_private_support
    _, search_call, _, resolve, contents = get.call_args_list
    assert search_call.kwargs["params"]["q"] == "handler org:team-monolith-product"
    assert resolve.args[0].endswith("/team-monolith-product/backend/commits/develop")
    assert contents.kwargs["params"] == {"ref": sha}
    token.assert_called_once_with()


def test_public_review_cannot_search_or_read_private_source(monkeypatch):
    lookup = source.RepositorySource("team-monolith-product/frontend", Mock())
    private_match = {
        "repository": {
            "full_name": "team-monolith-product/backend",
            "name": "backend",
            "private": True,
        },
        "path": "src/api.py",
    }
    get = Mock(
        side_effect=[
            {"visibility": "public"},
            {"items": [private_match]},
            {"visibility": "private"},
        ]
    )
    monkeypatch.setattr(lookup, "get", get)

    search = lookup.tool_result(action("search_repository_code", {"query": "handler"}))
    assert json.loads(search["output"]) == {"results": []}
    assert get.call_args.kwargs["q"] == "handler org:team-monolith-product"

    result = lookup.tool_result(
        action("read_repository_file", {"repository": "backend", "path": "src/api.py"})
    )
    assert not result["success"]
    assert not lookup.used_private_support
    assert get.call_count == 3
    assert get.call_args.args == ("/repos/team-monolith-product/backend",)


def test_repository_argument_cannot_replace_search_scope():
    token = Mock()
    lookup = source.RepositorySource("team-monolith-product/frontend", token)
    result = lookup.tool_result(
        action("search_repository_code", {"query": "handler org:another-owner"})
    )
    assert not result["success"]
    token.assert_not_called()
