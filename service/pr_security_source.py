import base64
import binascii
import json
from collections.abc import Callable
from functools import cached_property
from typing import Annotated
from urllib.parse import quote

import httpx
from github import GithubException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

ORGANIZATION = "team-monolith-product"
GITHUB_API = "https://api.github.com"
MAX_SOURCE_SIZE = 128_000

RepositoryName = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$")]


class SearchRepositoryCode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=160, pattern=r"^[a-zA-Z0-9_./? -]+$")
    repository: RepositoryName | None = None


class ReadRepositoryFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repository: RepositoryName
    path: str = Field(min_length=1, max_length=512)
    ref: str = Field(default="HEAD", pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_./-]{0,127}$")


REPOSITORY_TOOLS = [
    {
        "type": "function",
        "name": "search_repository_code",
        "description": (
            "Search company repositories by plain code keywords. "
            "Optionally pass a repository name without its owner."
        ),
        "parameters": SearchRepositoryCode.model_json_schema(),
    },
    {
        "type": "function",
        "name": "read_repository_file",
        "description": (
            "Read a company repository's text file at a branch, tag, or commit. "
            "Use just the repository name and its relative file path. Returns the "
            "resolved commit; reuse it for related reads."
        ),
        "parameters": ReadRepositoryFile.model_json_schema(),
    },
]


class RepositorySource:
    def __init__(self, repository: str, issue_token: Callable[[], str]):
        self.repository = repository
        self.issue_token = issue_token
        self.used_private_support = False
        self.visibilities: dict[str, str] = {}

    @cached_property
    def token(self) -> str:
        return self.issue_token()

    def get(self, path: str, **params) -> dict:
        response = httpx.get(
            f"{GITHUB_API}{path}",
            params=params,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
            },
            timeout=10,
        )
        response.raise_for_status()
        return response.json()

    def visibility(self, repository: str) -> str:
        repository = repository.lower()
        if repository not in self.visibilities:
            self.visibilities[repository] = self.get(f"/repos/{repository}")[
                "visibility"
            ]
        return self.visibilities[repository]

    def search(self, args: SearchRepositoryCode) -> dict:
        if not args.query.strip():
            raise ValueError("Search requires a keyword.")
        scope = (
            f"repo:{ORGANIZATION}/{args.repository}"
            if args.repository
            else f"org:{ORGANIZATION}"
        )
        allow_private = self.visibility(self.repository) == "private"
        data = self.get(
            "/search/code",
            q=f"{args.query.strip()} {scope}",
            per_page=10 if allow_private else 30,
        )
        matches = [
            item
            for item in data["items"]
            if item["repository"]["full_name"].lower().startswith(f"{ORGANIZATION}/")
            and (allow_private or not item["repository"].get("private", True))
        ][:10]
        self.used_private_support |= any(
            item["repository"].get("private", True)
            and item["repository"]["full_name"].lower() != self.repository.lower()
            for item in matches
        )
        return {
            "results": [
                {"repository": item["repository"]["name"], "path": item["path"]}
                for item in matches
            ]
        }

    def read(self, args: ReadRepositoryFile) -> dict:
        if (
            any(part in {"", ".", ".."} for part in args.path.split("/"))
            or "\\" in args.path
            or any(ord(char) < 32 for char in args.path)
        ):
            raise ValueError("A relative repository file path is required.")
        full_name = f"{ORGANIZATION}/{args.repository}"
        repository = f"/repos/{full_name}"
        supporting = full_name.lower() != self.repository.lower()
        review_visibility = self.visibility(self.repository)
        visibility = self.visibility(full_name)
        if review_visibility != "private" and visibility != "public":
            raise ValueError(
                "This review can read public supporting repositories only."
            )
        ref = self.get(f"{repository}/commits/{quote(args.ref, safe='')}")["sha"]
        blob = self.get(f"{repository}/contents/{quote(args.path)}", ref=ref)
        if (
            not isinstance(blob, dict)
            or blob["type"] != "file"
            or blob["encoding"] != "base64"
            or blob["size"] > MAX_SOURCE_SIZE
        ):
            raise ValueError("The source must be a text file up to 128 KB.")
        source = base64.b64decode(blob["content"]).decode()
        if "\0" in source:
            raise ValueError("The source must be a text file.")
        self.used_private_support |= supporting and visibility != "public"
        return {
            "repository": args.repository,
            "path": args.path,
            "commit": ref,
            "content": source,
        }

    def tool_result(self, action: dict) -> dict:
        result = {
            "type": "agent.session.input.tool_result",
            "turn_id": action["turn_id"],
            "call_id": action["call_id"],
        }
        try:
            args = action["arguments"]
            if action["name"] == "search_repository_code":
                data = self.search(SearchRepositoryCode.model_validate(args))
            elif action["name"] == "read_repository_file":
                data = self.read(ReadRepositoryFile.model_validate(args))
            else:
                return {**result, "success": False, "error": "Unknown repository tool."}
        except ValidationError:
            return {
                **result,
                "success": False,
                "error": "Invalid repository tool arguments.",
            }
        except (binascii.Error, UnicodeError):
            return {
                **result,
                "success": False,
                "error": "The source must be a text file.",
            }
        except ValueError as error:
            return {**result, "success": False, "error": str(error)}
        except (httpx.HTTPError, GithubException):
            return {
                **result,
                "success": False,
                "error": "GitHub source is unavailable to the review installation.",
            }
        return {
            **result,
            "success": True,
            "output": json.dumps(data, ensure_ascii=False),
        }
