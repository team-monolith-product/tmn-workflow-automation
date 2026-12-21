import asyncio
import itertools
import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app import kamakama
from service.db import connect
from service.kamakama_bot import store
from service.slack import SlackThread

CHANNEL = "C_DONGHAENG"
OTHER_CHANNEL = "C_RANDOM"
ADMIN = "U_ADMIN"
WORKER = "U_WORKER"
BOT = "U_BOT"
THREAD = "100.000100"
SHEET = "S" * 30
FOLDER = "FOLDER_DONGHAENG"

_clock = itertools.count(200)


def next_ts() -> str:
    return f"{next(_clock)}.000100"


@pytest.fixture
def database(monkeypatch):
    dsn = os.environ.get("NIPPU_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("NIPPU_TEST_DATABASE_URL이 필요합니다")
    schema = "kamakama_test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        monkeypatch.setenv(
            "KNOWLEDGE_DATABASE_URL",
            make_conninfo(dsn, options=f"-c search_path={schema}"),
        )
        try:
            with connect() as conn:
                conn.execute(
                    (
                        Path(__file__).resolve().parents[1]
                        / "migrations/knowledge/011_kamakama.sql"
                    ).read_text()
                )
            yield
        finally:
            admin.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
            )


class FakeSlack:
    def __init__(self):
        self.posts = []
        self.broadcasts = []
        self.reactions = []
        self.channel_files = []

    async def chat_postMessage(self, channel, thread_ts, text, reply_broadcast=False):
        self.posts.append(text)
        self.broadcasts.append(reply_broadcast)
        return {"ts": next_ts()}

    async def reactions_add(self, channel, timestamp, name):
        self.reactions.append(name)

    async def users_info(self, user):
        return {"user": {"profile": {"display_name": f"이름{user}"}}}

    async def files_list(self, channel, ts_from, count, page):
        return {"files": self.channel_files, "paging": {"pages": 1}}


class Env:
    def __init__(self):
        self.answers = []
        self.prompts = []
        self.thread_messages = []
        self.sheet = {}
        self.dropdown = ["회의비", "여비"]
        self.writes = []
        self.uploads = []
        self.upload_error = None
        self.agent_users = []


def slack_file(file_id, name):
    return {
        "id": file_id,
        "name": name,
        "url_private_download": f"https://files.slack.com/{file_id}",
        "user": WORKER,
        "created": 1797000000,
    }


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("KAMAKAMA_CHANNELS", f"동행={CHANNEL}")
    monkeypatch.setenv("KAMAKAMA_DM_USER", ADMIN)
    monkeypatch.setenv("KAMAKAMA_DROPZONES", f"동행={FOLDER}")
    monkeypatch.setenv("KAMAKAMA_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv(
        "KAMAKAMA_BUDGET_SHEETS",
        f'[{{"name": "동행", "id": "{SHEET}", "tab": "예산 집행 현황"}}]',
    )
    monkeypatch.setattr(kamakama, "_names", {})
    state = Env()

    async def read_thread(client, channel, thread_ts, question_ts):
        return SlackThread(channel, thread_ts, question_ts, list(state.thread_messages))

    async def run_agent(client, say, channel, thread, prompt, user_id):
        state.prompts.append(prompt)
        state.agent_users.append(user_id)
        return state.answers.pop(0)

    async def download_file(url, token):
        assert token == "xoxb-test"
        return url.encode()

    async def read_content(content, name, llm=None):
        return f"내용:{name}"

    def get_values_batch(spreadsheet_id, ranges):
        return {
            "valueRanges": [
                (
                    {"values": [[state.sheet[r.split("!")[1]]]]}
                    if state.sheet.get(r.split("!")[1], "")
                    else {}
                )
                for r in ranges
            ]
        }

    def get_data_validation(spreadsheet_id, range_name):
        return {
            "sheets": [
                {
                    "data": [
                        {
                            "rowData": [
                                {
                                    "values": [
                                        {
                                            "dataValidation": {
                                                "condition": {
                                                    "type": "ONE_OF_RANGE",
                                                    "values": [
                                                        {
                                                            "userEnteredValue": "=세목!$A$1:$A$9"
                                                        }
                                                    ],
                                                }
                                            }
                                        }
                                    ]
                                }
                            ]
                        }
                    ]
                }
            ]
        }

    def get_values(spreadsheet_id, range_name):
        assert range_name == "세목!A1:A9"
        return {"values": [[v] for v in state.dropdown]}

    def post_values_batch_update(spreadsheet_id, data):
        state.writes.append((spreadsheet_id, data))
        for item in data:
            state.sheet[item["range"].split("!")[1]] = str(item["values"][0][0])
        return {}

    def post_file_upload(name, parent_id, content, mime_type):
        if state.upload_error:
            error, state.upload_error = state.upload_error, None
            raise error
        state.uploads.append((name, parent_id, content, mime_type))
        return {"id": f"D{len(state.uploads)}", "name": name}

    monkeypatch.setattr(kamakama, "read_thread", read_thread)
    monkeypatch.setattr(kamakama, "run_agent", run_agent)
    monkeypatch.setattr(kamakama, "download_file", download_file)
    monkeypatch.setattr(kamakama, "read_content", read_content)
    monkeypatch.setattr(kamakama, "get_values_batch", get_values_batch)
    monkeypatch.setattr(kamakama, "get_data_validation", get_data_validation)
    monkeypatch.setattr(kamakama, "get_values", get_values)
    monkeypatch.setattr(kamakama, "post_values_batch_update", post_values_batch_update)
    monkeypatch.setattr(kamakama.drive, "post_file_upload", post_file_upload)
    return state


def mention(user, text, channel=CHANNEL):
    return {
        "channel": channel,
        "ts": next_ts(),
        "thread_ts": THREAD,
        "user": user,
        "text": f"<@{BOT}> {text}",
    }


def run(slack, event):
    asyncio.run(kamakama.dispatch(slack, None, event, BOT))


def proposal_answer(*changes):
    body = ", ".join(
        f'{{"cell": "{cell}", "from": "{old}", "to": "{new}", "why": "확인"}}'
        for cell, old, new in changes
    )
    return (
        "증빙 확인했어요.\n```proposal\n"
        f'{{"spreadsheet_id": "{SHEET}", "changes": [{body}]}}\n```'
    )


def test_unregistered_channel_is_ignored(database, env):
    slack = FakeSlack()
    run(slack, mention(WORKER, "확인", OTHER_CHANNEL))
    assert slack.posts == []
    assert env.prompts == []


def test_request_reads_thread_and_attachments(database, env):
    env.thread_messages = [
        {
            "ts": THREAD,
            "user": WORKER,
            "text": "영수증 올려요",
            "files": [slack_file("F1", "영수증.jpg")],
        },
        {"ts": "101.0", "bot_id": "B1", "text": "이전 답"},
        {
            "ts": "102.0",
            "user": WORKER,
            "text": "외부",
            "files": [{"id": "F9", "name": "외부", "is_external": True}],
        },
    ]
    env.answers = ["*맞아요.* 8,800원 영수증이에요."]
    slack = FakeSlack()
    run(slack, mention(WORKER, "이거 맞는지 확인해 줘"))
    prompt = env.prompts[0]
    assert "채널 사업: 동행" in prompt
    assert f"사업 시트: {SHEET} (탭 '지출내역')" in prompt
    assert "요청 메시지: 이거 맞는지 확인해 줘" in prompt
    assert "--- 이름U_WORKER" in prompt
    assert "--- 카마카마봇" in prompt
    assert "[첨부 영수증.jpg]\n내용:영수증.jpg" in prompt
    assert "외부" in prompt
    assert "[첨부 외부]" not in prompt
    assert "[드라이브 업로드 후보" not in prompt
    assert slack.posts == ["*맞아요.* 8,800원 영수증이에요."]
    assert slack.reactions == ["eyes", "white_check_mark"]
    assert env.agent_users == [WORKER]


def test_proposals_accumulate_and_same_cell_is_replaced(database, env):
    env.answers = [
        proposal_answer(("M5", "FALSE", "TRUE"), ("J5", "", "확인")),
        proposal_answer(("J5", "", "세금계산서 확인"), ("L6", "영수증", "")),
    ]
    slack = FakeSlack()
    run(slack, mention(WORKER, "5행 확인"))
    assert "• M5 (증빙 완료 체크): FALSE → TRUE — 확인" in slack.posts[-1]
    assert f"<@{ADMIN}> 이 스레드에 `@kamakamabot 승인`" in slack.posts[-1]
    run(slack, mention(WORKER, "6행도"))
    assert "앞서 승인 대기 중인 1칸과 합쳐 모두 3칸이 대기 중이에요." in slack.posts[-1]
    rows = store.list_proposals(CHANNEL, THREAD)
    assert {(r["cell"], r["to_value"]) for r in rows} == {
        ("M5", "TRUE"),
        ("J5", "세금계산서 확인"),
        ("L6", ""),
    }


def test_bad_proposal_is_dropped(database, env):
    env.answers = [proposal_answer(("D5", "", "100"))]
    slack = FakeSlack()
    run(slack, mention(WORKER, "금액 고쳐"))
    assert (
        "시트 기록 제안이 잘못돼 버렸어요: D5 은 바꿀 수 없는 칸이에요"
        in slack.posts[-1]
    )
    assert store.list_proposals(CHANNEL, THREAD) == []


def test_only_admin_can_approve(database, env):
    env.answers = [proposal_answer(("M5", "FALSE", "TRUE"))]
    env.sheet = {"M5": "FALSE"}
    slack = FakeSlack()
    run(slack, mention(WORKER, "확인"))
    run(slack, mention(WORKER, "승인"))
    assert slack.posts[-1] == f"시트 기록 승인은 <@{ADMIN}>만 할 수 있어요."
    assert env.writes == []
    assert len(store.list_proposals(CHANNEL, THREAD)) == 1
    assert len(env.prompts) == 1


def test_admin_approval_checks_current_values(database, env):
    env.answers = [
        proposal_answer(
            ("M5", "FALSE", "TRUE"),
            ("J5", "", "확인"),
            ("L6", "영수증", ""),
            ("C7", "", "회의비"),
            ("C8", "", "간식비"),
            ("K9", "", "카드전표"),
        )
    ]
    env.sheet = {"M5": "FALSE", "J5": "확인", "L6": "견적서", "K9": ""}
    slack = FakeSlack()
    run(slack, mention(WORKER, "확인"))
    run(slack, mention(ADMIN, "승인~"))
    assert env.writes == [
        (
            SHEET,
            [
                {"range": "'지출내역'!C7", "values": [["회의비"]]},
                {"range": "'지출내역'!K9", "values": [["카드전표"]]},
                {"range": "'지출내역'!M5", "values": [[True]]},
            ],
        )
    ]
    message = slack.posts[-1]
    assert "시트에 반영했어요 (3칸): C7, K9, M5" in message
    assert "이미 반영돼 있던 칸 (1칸): J5" in message
    assert "L6 지금 값 '견적서' (제안 당시 '영수증')" in message
    assert "C8 세목 '간식비' 이 드롭다운에 없음" in message
    assert store.list_proposals(CHANNEL, THREAD) == []
    assert len(env.prompts) == 1


def test_admin_reject_clears(database, env):
    env.answers = [proposal_answer(("M5", "FALSE", "TRUE"))]
    slack = FakeSlack()
    run(slack, mention(WORKER, "확인"))
    run(slack, mention(ADMIN, "반려"))
    assert slack.posts[-1] == "제안을 취소했어요. 시트는 바꾸지 않았어요."
    assert store.list_proposals(CHANNEL, THREAD) == []
    assert env.writes == []


def test_approve_word_without_pending_is_a_request(database, env):
    env.answers = ["대기 중인 제안이 없어요."]
    slack = FakeSlack()
    run(slack, mention(ADMIN, "승인"))
    assert len(env.prompts) == 1
    assert env.writes == []


def test_upload_once_and_retry_after_failure(database, env):
    env.thread_messages = [
        {
            "ts": THREAD,
            "user": WORKER,
            "text": "영수증",
            "files": [slack_file("F1", "a.jpg"), slack_file("F2", "b.pdf")],
        },
    ]
    slack = FakeSlack()
    slack.channel_files = [slack_file("F3", "c.png"), slack_file("F1", "a.jpg")]
    env.upload_error = RuntimeError("드라이브 오류")
    env.answers = [
        '올릴게요.\n```drive_upload\n{"file_ids": ["F1", "F2", "F404"]}\n```',
    ]
    run(slack, mention(WORKER, "드라이브에 올려줘"))
    prompt = env.prompts[0]
    assert "- F1 | a.jpg | 이름U_WORKER" in prompt
    assert "| 스레드" in prompt
    assert "- F3 | c.png | 이름U_WORKER" in prompt
    assert "| 채널" in prompt
    message = slack.posts[-1]
    assert "올리지 못한 파일" in message
    assert "a.jpg (RuntimeError)" in message
    assert "F404 (후보 목록에 없음)" in message
    assert "*동행 #미분류*에 올렸어요 (1개)" in message
    assert "• b.pdf" in message
    assert env.uploads == [
        ("b.pdf", FOLDER, b"https://files.slack.com/F2", "application/pdf")
    ]

    env.answers = ['다시 올려요.\n```drive_upload\n{"file_ids": ["F1", "F2"]}\n```']
    run(slack, mention(WORKER, "다시 업로드"))
    assert "a.jpg | 이름U_WORKER" in env.prompts[1]
    assert "- F2 | b.pdf | 이름U_WORKER" in env.prompts[1]
    assert "| 이미 올림" in env.prompts[1].split("- F2")[1].split("\n")[0]
    message = slack.posts[-1]
    assert "• a.jpg" in message
    assert "b.pdf (이미 올림)" in message
    assert [u[0] for u in env.uploads] == ["b.pdf", "a.jpg"]


def test_upload_without_dropzone(database, env, monkeypatch):
    monkeypatch.setenv("KAMAKAMA_DROPZONES", "기업연계=OTHER")
    monkeypatch.setenv("KAMAKAMA_BUDGET_SHEETS", "[]")
    env.thread_messages = [
        {
            "ts": THREAD,
            "user": WORKER,
            "text": "x",
            "files": [slack_file("F1", "a.jpg")],
        }
    ]
    env.answers = ['```drive_upload\n{"file_ids": ["F1"]}\n```']
    slack = FakeSlack()
    run(slack, mention(WORKER, "드라이브에 올려"))
    assert "#미분류 폴더가 정해져 있지 않아" in slack.posts[-1]
    assert "사업 시트: 등록된 시트 없음" in env.prompts[0]
    assert env.uploads == []


def test_needs_approval_mentions_admin_and_broadcast(database, env):
    env.answers = ["[승인필요] 5행 금액을 8,800원으로 고쳐야 해요."]
    slack = FakeSlack()
    run(slack, mention(WORKER, "금액 고쳐 주고 채널에도 공유해 줘"))
    assert slack.posts[-1] == (
        f"<@{ADMIN}> 승인이 필요한 요청이에요. 봇은 아무것도 바꾸지 않았어요.\n"
        "5행 금액을 8,800원으로 고쳐야 해요."
    )
    assert slack.broadcasts[-1] is True


def test_error_is_reported_and_raised(database, env):
    env.answers = []
    slack = FakeSlack()
    with pytest.raises(IndexError):
        run(slack, mention(WORKER, "확인"))
    assert slack.posts[-1].startswith(f"처리 중 오류가 났어요. <@{ADMIN}>")
    assert slack.reactions == ["eyes"]


def test_long_answer_is_split(database, env):
    env.answers = ["가" * 8000]
    slack = FakeSlack()
    run(slack, mention(WORKER, "확인"))
    assert [len(p) for p in slack.posts] == [3500, 3500, 1000]
