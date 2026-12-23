import io
import subprocess
from contextlib import contextmanager
from datetime import date
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_openai.chat_models.base import _construct_responses_api_input
from PIL import Image
from psycopg.types.json import Jsonb

from app.tools import slack_file_tools
from app.tools.slack_file_tools import (
    get_find_slack_file_tool,
    get_read_slack_file_tool,
)
from service.knowledge import files
from service.knowledge.ingest import build_thread_row, upsert_item
from service.knowledge.register import disable_source, upsert_source
from service.slack import SlackThread

MEMBERS = {
    "members": [
        {"id": "U1", "real_name": "김하나", "profile": {"email": "one@example.com"}},
        {"id": "U2", "real_name": "이두리", "profile": {"email": "two@example.com"}},
    ]
}
EMAILS = {"U1": "one@example.com", "U2": "two@example.com"}


def slack_file(file_id, name):
    return {
        "id": file_id,
        "name": name,
        "mode": "hosted",
        "url_private_download": f"https://files.slack.com/{file_id}/{name}",
    }


def png():
    output = io.BytesIO()
    Image.new("RGB", (20, 10), "red").save(output, "PNG")
    return output.getvalue()


@pytest.fixture
def db(knowledge_db):
    @contextmanager
    def same_connection(read_only=None):
        yield knowledge_db

    with patch.object(files, "connect", same_connection):
        yield knowledge_db


@pytest.fixture
def library(db):
    lodging = upsert_source(db, "slack", "C1", "연수운영")
    design = upsert_source(db, "slack", "C2", "디자인")
    threads = [
        (
            lodging,
            "C1",
            [
                {"ts": "1795000000.000100", "user": "U1", "text": "장소 후보 공유"},
                {
                    "ts": "1795100000.000200",
                    "user": "U2",
                    "text": "받은 자료입니다",
                    "files": [slack_file("F1", "최종_v2.pdf")],
                },
            ],
        ),
        (
            design,
            "C2",
            [
                {
                    "ts": "1795200000.000300",
                    "user": "U1",
                    "text": "호텔 견적 화면",
                    "files": [
                        slack_file("F2", "image.png"),
                        slack_file("F3", "100%_정산.xlsx"),
                    ],
                }
            ],
        ),
    ]
    for source, channel, messages in threads:
        upsert_item(
            db, build_thread_row(source, channel, messages, "x.slack.com", 900, EMAILS)
        )
    db.execute(
        "UPDATE item SET raw_text='파크호텔 대관 견적 300만 원', metadata=%s "
        "WHERE title='최종_v2.pdf'",
        (Jsonb({"file_state": "indexed"}),),
    )
    return db


@pytest.fixture
def find():
    async def users(client):
        return MEMBERS

    with patch.object(slack_file_tools, "slack_users_list", users):
        yield get_find_slack_file_tool(None, "C9")


def order(result):
    return [
        line.split("파일 ID ")[1].rstrip(")")
        for line in result.splitlines()
        if "파일 ID " in line
    ]


async def test_finds_by_content_and_links_to_the_uploading_reply(library, find):
    result = await find.ainvoke({"keywords": [["숙소", "호텔"], ["견적"]]})
    assert order(result)[0] == "F1"
    assert "이두리" in result.split("F1")[1].split("- ")[0]
    assert "/archives/C1/p1795100000000200?thread_ts=1795000000.000100&cid=C1" in result
    assert "파크호텔 대관 견적" in result


async def test_filters_by_person_kind_and_day(library, find):
    assert order(await find.ainvoke({"keywords": [], "uploader": "이두리"})) == ["F1"]
    assert order(await find.ainvoke({"keywords": [], "kind": "excel"})) == ["F3"]
    assert order(await find.ainvoke({"keywords": [], "channel_name": "디자"})) == [
        "F3",
        "F2",
    ]
    day = files.datetime.fromtimestamp(1795100000, files.KST).date()
    found = await find.ainvoke({"keywords": [], "since": day, "until": day})
    assert "F1" in order(found)
    assert not order(await find.ainvoke({"keywords": [], "until": date(2020, 1, 1)}))
    assert "구성원이 없습니다" in await find.ainvoke(
        {"keywords": [], "uploader": "없는사람"}
    )
    assert "하나 이상" in await find.ainvoke({"keywords": []})


async def test_wildcards_are_literal(library, find):
    assert order(await find.ainvoke({"keywords": [["100%"]]})) == ["F3"]
    assert not order(await find.ainvoke({"keywords": [["1%0"]]}))


async def test_disabled_channels_are_hidden(library, find):
    disable_source(library, "slack", "C1")
    assert "F1" not in order(await find.ainvoke({"keywords": [["견적"]]}))
    assert files.get_stored_file("F1") is None


async def test_reads_stored_text_without_downloading(library):
    tool = get_read_slack_file_tool(SlackThread("C9", "1.0", "1.0", []))
    with patch.object(slack_file_tools, "download") as download:
        assert "300만 원" in await tool.ainvoke({"file": "F1"})
    download.assert_not_called()


def thread_tool(*attached):
    return get_read_slack_file_tool(
        SlackThread("D1", "1.0", "1.0", [{"ts": "1.0", "files": list(attached)}])
    )


async def read_live(tool, data, **args):
    with (
        patch.object(slack_file_tools, "get_stored_file", return_value=None),
        patch.object(slack_file_tools, "download", return_value=data),
    ):
        return await tool.ainvoke(args)


async def test_reads_a_new_file_in_pieces(monkeypatch):
    monkeypatch.setattr(slack_file_tools, "READ_CHARS", 3)
    tool = thread_tool(slack_file("F9", "메모.txt"))
    first = await read_live(tool, "가나다라".encode(), file="메모.txt")
    assert first.endswith("offset=3]\n가나다")
    assert (
        await read_live(tool, "가나다라".encode(), file="메모.txt", offset=3)
    ).endswith("끝]\n라")
    html = thread_tool(slack_file("F8", "화면.html"))
    assert "<b" in await read_live(html, b"<b>1</b>", file="F8")


async def test_images_reach_the_model_as_images():
    tool = thread_tool(slack_file("F9", "사진.png"))
    content = await read_live(tool, png(), file="사진.png")
    sent = _construct_responses_api_input(
        [
            AIMessage(
                "", tool_calls=[{"name": "read_slack_file", "args": {}, "id": "c"}]
            ),
            ToolMessage(content, tool_call_id="c"),
        ]
    )
    output = sent[-1]["output"]
    assert [block["type"] for block in output] == ["input_text", "input_image"]
    assert output[1]["image_url"].startswith("data:image/png;base64,")


async def test_unreadable_files_do_not_break_the_answer():
    tool = thread_tool(slack_file("F9", "깨짐.pdf"), slack_file("F7", "영상.mp4"))
    assert "열지 못했습니다" in await read_live(tool, b"broken", file="깨짐.pdf")
    assert "읽을 수 없는 형식" in await read_live(tool, b"", file="영상.mp4")
    assert "깨짐.pdf, 영상.mp4" in await read_live(tool, b"", file="없음.pdf")
    with patch.object(
        slack_file_tools, "parse", side_effect=subprocess.TimeoutExpired("x", 1)
    ):
        assert "열지 못했습니다" in await read_live(tool, b"x", file="깨짐.pdf")


async def test_html_is_accepted_only_for_html_files(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "test")
    response = MagicMock(status_code=200, headers={"Content-Type": "text/html"})
    response.__enter__.return_value = response
    response.iter_content.return_value = [b"<b>1</b>"]
    tool = thread_tool(slack_file("F8", "화면.html"), slack_file("F9", "견적.pdf"))
    with (
        patch.object(slack_file_tools, "get_stored_file", return_value=None),
        patch("service.knowledge.attachments.requests.get", return_value=response),
    ):
        assert "<b>1</b>" in await tool.ainvoke({"file": "화면.html"})
        assert "열지 못했습니다" in await tool.ainvoke({"file": "견적.pdf"})


async def test_same_names_are_told_apart_by_their_messages():
    messages = [
        {"ts": "1795000000.0", "text": "로그인", "files": [slack_file("F1", "a.png")]},
        {"ts": "1795000060.0", "text": "결제", "files": [slack_file("F2", "a.png")]},
    ]
    tool = get_read_slack_file_tool(SlackThread("D1", "1.0", "1.0", messages))
    listed = await read_live(tool, png(), file="a.png")
    assert "F1" in listed
    assert "로그인" in listed
    assert "F2" in listed
    assert "결제" in listed
    assert (await read_live(tool, png(), file="F1"))[1]["type"] == "image"


async def test_search_keeps_same_named_files_from_other_messages(db, find):
    source = upsert_source(db, "slack", "C1", "디자인")
    messages = [
        {
            "ts": f"179500000{n}.000100",
            "user": "U1",
            "text": "시안",
            "files": [slack_file(f"F{n}", "image.png")],
        }
        for n in (1, 2)
    ]
    upsert_item(db, build_thread_row(source, "C1", messages, "x", 900, EMAILS))
    assert order(await find.ainvoke({"keywords": [["시안"]]})) == ["F2", "F1"]
