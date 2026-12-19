import io
import json
import zipfile

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image
from slack_sdk.web.async_client import AsyncWebClient

from app.sms import get_draft_sms_tool
from app.tools.python_tools import get_execute_python_tool


@pytest.fixture
async def uploads():
    files = {}
    posts = []

    async def allocate(request):
        filename = request.query["filename"]
        url = server.make_url(f"/upload/{filename}")
        return web.json_response(
            {"ok": True, "file_id": filename, "upload_url": str(url)}
        )

    async def upload(request):
        files[request.match_info["filename"]] = await request.read()
        return web.Response(text="OK")

    async def complete(request):
        params = request.query
        items = json.loads(params["files"])
        posts.append((params["channel_id"], params["thread_ts"], items))
        return web.json_response({"ok": True, "files": items})

    app = web.Application()
    app.router.add_post("/files.getUploadURLExternal", allocate)
    app.router.add_post("/upload/{filename}", upload)
    app.router.add_post("/files.completeUploadExternal", complete)
    async with TestServer(app) as server:
        client = AsyncWebClient(token="local", base_url=str(server.make_url("/")))
        client.proxy = None
        tool = get_execute_python_tool(
            thread_ts="123.456", slack_client=client, channel="C1"
        )
        yield tool, files, posts


async def test_files_and_chart_share_one_thread_post(uploads, tmp_path):
    tool, files, posts = uploads
    path = tmp_path / "result.csv"
    path.write_bytes(b"x,y\n")
    code = rf"""
import io, zipfile
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as zf:
    zf.writestr("팀A.csv", "a,b\n1,2\n")
upload_file("teams.zip", buf.getvalue(), title="팀별 대화")
upload_file("summary.csv", "팀,건수\nA,1\n")
upload_file({str(path)!r})
plt.plot([1, 2, 3])
print("Chart created")
"""
    result = await tool.ainvoke({"code": code})

    assert "teams.zip, summary.csv, result.csv" in result
    assert "차트를 슬랙에 업로드했습니다" in result
    assert "Chart created" in result
    assert posts == [
        (
            "C1",
            "123.456",
            [
                {"id": "teams.zip", "title": "팀별 대화"},
                {"id": "summary.csv", "title": "summary.csv"},
                {"id": "result.csv", "title": "result.csv"},
                {"id": "chart.png", "title": "차트 시각화 결과"},
            ],
        )
    ]
    with zipfile.ZipFile(io.BytesIO(files["teams.zip"])) as archive:
        assert archive.read("팀A.csv") == b"a,b\n1,2\n"
    assert files["summary.csv"] == "팀,건수\nA,1\n".encode()
    assert files["result.csv"] == path.read_bytes()
    with Image.open(io.BytesIO(files["chart.png"])) as chart:
        assert chart.format == "PNG"
        chart.load()
        darkest, lightest = chart.convert("L").getextrema()
        assert darkest < lightest


async def test_failed_run_does_not_leak_files_or_plot_settings(uploads):
    tool, files, posts = uploads
    code = """
plt.rcParams['lines.linewidth'] = 87
plt.plot([1, 2])
upload_file('a.csv', 'x')
1 / 0
"""
    failure = await tool.ainvoke({"code": code})
    assert "ZeroDivisionError" in failure
    assert "division by zero" in failure

    result = await tool.ainvoke({"code": r"""
import re
def digits(value):
    return re.sub(r'\D', '', value)
assert plt.rcParams['lines.linewidth'] != 87
print(digits('010-1111-2222'))
"""})
    assert "✅ 코드 실행 성공" in result
    assert "01011112222" in result
    assert not files
    assert not posts


async def test_exceeding_attachment_limit_posts_nothing(uploads):
    tool, files, posts = uploads
    result = await tool.ainvoke(
        {"code": "for i in range(11): upload_file(f'{i}.csv', 'x')"}
    )
    assert "ZIP 으로 묶으십시오" in result
    assert not files
    assert not posts


def test_description_only_offers_available_tools():
    client = AsyncWebClient(token="local")
    files = get_execute_python_tool(
        channel="C1", thread_ts="123.456", slack_client=client
    )
    sms = get_execute_python_tool(
        draft_sms=get_draft_sms_tool(client, "C1", "123.456").coroutine
    )

    assert "upload_file" in files.description
    assert "draft_sms" not in files.description
    assert "draft_sms" in sms.description
    assert "upload_file" not in sms.description
