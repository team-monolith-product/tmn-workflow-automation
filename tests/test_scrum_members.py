from unittest.mock import Mock, patch

import pytest
from slack_sdk.errors import SlackApiError

from scripts import schedule_scrum_mention
from scripts.post_scrum_message import reply_team_scrum_tasks
from service.config import load_config

EXCLUDED = "U07RP7U3FPU"


@pytest.fixture
def slack():
    client = Mock()
    client.usergroups_users_list.return_value = {"users": ["U1", EXCLUDED, "U2"]}
    client.conversations_history.return_value = {
        "messages": [
            {"text": ":runner: 해커톤 스쿼드", "ts": "101"},
            {"text": ":building_construction: 인프라 팀", "ts": "102"},
            {"text": ":video_game: 게임 스쿼드", "ts": "103"},
            {"text": "CTO", "ts": "104"},
        ]
    }
    return client


def test_scrum_task_summary_filters_assignees_by_squad(slack):
    squads = {entry.squad.handle: entry for entry in load_config().scrum.squads}
    emails = {"first@example.com": "U1", "second@example.com": EXCLUDED}
    notion = Mock()
    with patch(
        "scripts.post_scrum_message.get_in_progress_tasks", return_value=[]
    ) as tasks:
        for handle in ("해커톤", "ie"):
            reply_team_scrum_tasks(notion, slack, emails, squads[handle], [])
    assert [args.args[1] for args in tasks.call_args_list] == [
        ["first@example.com"],
        ["first@example.com", "second@example.com"],
    ]


@pytest.mark.parametrize(
    ("response", "hackathon"),
    [
        ({"users": ["U1", EXCLUDED, "U2"]}, "<@U1> <@U2>"),
        ({"users": [EXCLUDED]}, None),
        (SlackApiError("ratelimited", {"error": "ratelimited"}), None),
    ],
)
def test_scrum_reminders_keep_other_threads_intact(slack, response, hackathon):
    slack.usergroups_users_list.side_effect = [response]
    with patch.object(schedule_scrum_mention, "WebClient", return_value=slack):
        schedule_scrum_mention.main()

    slack.usergroups_users_list.assert_called_once_with(usergroup="S0APF182Q74")
    expected = {"102": "<!subteam^S08628PEEUQ>", "104": "<@U02HT4EU4VD>"}
    if hackathon:
        expected["101"] = hackathon
    posts = slack.chat_postMessage.call_args_list
    assert len(posts) == len(expected)
    for post in posts:
        assert post.kwargs["channel"] == "C09277NGUET"
        mention = expected[post.kwargs["thread_ts"]]
        assert post.kwargs["text"] == f"{mention} 스크럼 작성 부탁드립니다."
