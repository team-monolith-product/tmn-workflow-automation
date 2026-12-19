import asyncio
from functools import partial

import boto3
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from botocore.config import Config
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.messages import AIMessage
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

from api import athena, redash
from app.tools.athena_tools import (
    format_query_results_as_markdown,
    get_execute_athena_query_tool,
)
from app.tools.python_tools import get_execute_python_tool
from app.tools.redash_tools import (
    list_redash_dashboards,
    read_redash_dashboard,
    read_redash_query,
)

SQL = "SELECT id, name FROM customers"
OUTPUT = "s3://test-bucket/results/"


@pytest.fixture
async def redash_server(monkeypatch):
    responses = {}
    responses["/api/dashboards"] = {"results": [{"id": 7, "name": "고객"}]}
    responses["/api/dashboards/7"] = {
        "name": "고객",
        "widgets": [
            {"text": "고객 현황"},
            {"visualization": {"query": {"id": 42, "name": "가입자"}}},
        ],
    }
    responses["/api/queries/42"] = {"id": 42, "name": "가입자", "query": SQL}

    async def respond(request):
        if request.headers.get("Authorization") != "Key local-test":
            raise web.HTTPUnauthorized
        return web.json_response(responses[request.path_qs])

    app = web.Application()
    app.router.add_get("/api/{path:.*}", respond)
    async with TestServer(app) as server:
        monkeypatch.setenv("REDASH_BASE_URL", str(server.make_url("/")).rstrip("/"))
        monkeypatch.setenv("REDASH_API_KEY", "local-test")
        yield responses


@pytest.fixture
async def athena_server(monkeypatch):
    requests = []
    states = iter(["RUNNING", "SUCCEEDED"])

    async def start(request):
        requests.append(await request.json())
        return web.json_response({"QueryExecutionId": "job"})

    async def status(request):
        requests.append(request.path)
        return web.json_response(
            {"QueryExecution": {"Status": {"State": next(states)}}}
        )

    async def results(request):
        requests.append(request.path_qs)
        rows = [
            {"Data": [{"VarCharValue": value} for value in row]}
            for row in [("id", "name"), ("1", "Alice"), ("2", "Bob")]
        ]
        return web.json_response({"ResultSet": {"Rows": rows}})

    app = web.Application()
    app.router.add_post("/query-executions", start)
    app.router.add_get("/query-executions/job", status)
    app.router.add_get("/query-executions/job/results", results)
    async with TestServer(app) as server:
        session = boto3.Session(
            aws_access_key_id="local", aws_secret_access_key="local"
        )
        client = partial(
            session.client,
            endpoint_url=str(server.make_url("/")).rstrip("/"),
            config=Config(read_timeout=2, retries={"max_attempts": 0}, proxies={}),
        )
        monkeypatch.setattr(boto3, "client", client)
        monkeypatch.setenv("ATHENA_OUTPUT_LOCATION", OUTPUT)
        yield requests


async def test_dashboard_sql_reaches_athena(redash_server, athena_server):
    dashboards = await list_redash_dashboards.ainvoke({})
    assert "ID 7: 고객" in dashboards
    dashboard = await read_redash_dashboard.ainvoke({"dashboard_id": 7})
    assert "대시보드: 고객" in dashboard
    assert "고객 현황" in dashboard
    assert "Query ID 42: 가입자" in dashboard
    query = await read_redash_query.ainvoke({"query_id": 42})
    assert "가입자" in query
    sql = query.split("```sql\n")[1].split("\n```")[0]
    result = await get_execute_athena_query_tool().ainvoke(
        {"query": sql, "database": "analytics"}
    )

    assert result.splitlines() == [
        "| id | name |",
        "| --- | --- |",
        "| 1 | Alice |",
        "| 2 | Bob |",
    ]
    start, *rest = athena_server
    assert start["QueryString"] == SQL
    assert start["QueryExecutionContext"] == {"Database": "analytics"}
    assert start["ResultConfiguration"] == {"OutputLocation": OUTPUT}
    assert rest == [
        "/query-executions/job",
        "/query-executions/job",
        "/query-executions/job/results?MaxResults=1000",
    ]


async def test_python_tool_reads_athena_rows(athena_server):
    result = await get_execute_python_tool().ainvoke({"code": f"""
rows = execute_athena_query({SQL!r}, database="analytics")["ResultSet"]["Rows"]
print([row["Data"][1]["VarCharValue"] for row in rows[1:]])
"""})
    assert "['Alice', 'Bob']" in result
    assert athena_server[0]["QueryString"] == SQL
    assert athena_server[0]["QueryExecutionContext"] == {"Database": "analytics"}


async def test_dashboard_search_and_empty_list(redash_server):
    redash_server["/api/dashboards"] = {"results": []}
    redash_server["/api/dashboards?q=sales"] = {"results": [{"id": 42}]}
    assert await list_redash_dashboards.ainvoke({}) == "검색 결과가 없습니다."
    assert (await redash.list_dashboards(query="sales"))["results"] == [{"id": 42}]


def test_empty_athena_results():
    assert (
        format_query_results_as_markdown({"ResultSet": {"Rows": []}})
        == "결과가 없습니다."
    )


async def test_timeout_never_fetches_unfinished_results(athena_server):
    with pytest.raises(TimeoutError):
        await athena.execute_and_wait(SQL, "analytics", max_wait_seconds=0)
    assert athena_server[1:] == ["/query-executions/job"]


class LoopProbe(AsyncCallbackHandler):
    def __init__(self):
        self.starts = []
        self.ends = []

    async def on_tool_start(self, serialized, input_str, **kwargs):
        self.starts.append(asyncio.get_running_loop())

    async def on_tool_end(self, output, **kwargs):
        self.ends.append(asyncio.get_running_loop())


async def test_parallel_tool_callbacks_stay_on_one_loop(redash_server, athena_server):
    tools = [
        (list_redash_dashboards, {}),
        (read_redash_dashboard, {"dashboard_id": 7}),
        (read_redash_query, {"query_id": 42}),
        (get_execute_athena_query_tool(), {"query": SQL, "database": "analytics"}),
    ]
    graph = StateGraph(MessagesState)
    graph.add_node("tools", ToolNode([tool for tool, _ in tools]))
    graph.add_edge(START, "tools")
    message = AIMessage(
        content="",
        tool_calls=[
            {"name": tool.name, "args": args, "id": tool.name} for tool, args in tools
        ],
    )
    probe = LoopProbe()
    result = await graph.compile().ainvoke(
        {"messages": [message]}, {"callbacks": [probe]}
    )

    assert len(result["messages"]) == len(tools) + 1
    assert probe.starts == probe.ends == [asyncio.get_running_loop()] * len(tools)
