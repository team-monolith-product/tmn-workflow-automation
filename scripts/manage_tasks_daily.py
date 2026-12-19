import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import argparse
import os
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from dotenv import load_dotenv
from notion_client import Client as NotionClient
from slack_sdk import WebClient

from service.config import NotionDBConfig, load_config
from service.notion_transport import get_notion_client
from service.slack import get_email_to_user_id

# 환경 변수 로드
load_dotenv()

KST = timezone(timedelta(hours=9))
ALERT_FUNCTIONS: dict[str, callable] = {}


class DryRunSlackClient:
    """dry-run 모드에서 Slack 메시지를 콘솔에 출력하는 래퍼"""

    def __init__(self, real_client: WebClient):
        self._client = real_client
        self._ts_counter = 0

    def chat_postMessage(self, *, channel, text, thread_ts=None, **kwargs):
        prefix = f"  [thread {thread_ts}]" if thread_ts else ""
        print(f"[dry-run]{prefix} {text}")
        self._ts_counter += 1
        return {"ts": f"dry.{self._ts_counter}"}

    def __getattr__(self, name):
        return getattr(self._client, name)


def _register(fn):
    ALERT_FUNCTIONS[fn.__name__] = fn
    return fn


def main(dry_run: bool = False):
    today = datetime.now(KST).date()
    config = load_config()
    notion = get_notion_client()
    real_client = WebClient(token=os.environ.get("SLACK_BOT_TOKEN"))
    slack_client = DryRunSlackClient(real_client) if dry_run else real_client

    email_to_user_id = get_email_to_user_id(real_client)

    for pipeline in config.task_alerts.pipelines:
        for ps in pipeline.pipeline_squads:
            squad = ps.squad

            # 그룹핑 대상 alert 수집
            items: list[tuple[str | None, str]] = []
            for alert_name in ps.alerts:
                alert_fn = ALERT_FUNCTIONS[alert_name]
                result = alert_fn(
                    notion=notion,
                    slack_client=slack_client,
                    db_config=squad.notion_db,
                    today=today,
                    email_to_user_id=email_to_user_id,
                    group_handle=squad.handle,
                )
                if result:
                    items.extend(result)

            # squad_overrides: 다른 스쿼드로 오버라이드된 사용자 제외
            items = [
                (uid, text)
                for uid, text in items
                if uid is None
                or uid not in config.squad_overrides
                or config.squad_overrides[uid].handle == squad.handle
            ]

            # 담당자별 그룹핑 후 메시지 전송
            if items:
                _send_squad_summary(
                    slack_client,
                    pipeline.channel_id,
                    squad,
                    items,
                )


def _send_squad_summary(
    slack_client,
    channel_id: str,
    squad,
    items: list[tuple[str | None, str]],
):
    """스쿼드별 alert을 담당자별로 그룹핑하여 하나의 메시지로 전송"""
    by_person: dict[str, list[str]] = defaultdict(list)
    for slack_user_id, text in items:
        if slack_user_id:
            by_person[slack_user_id].append(text)

    if not by_person:
        return

    # 스쿼드 헤더 메시지
    slack_client.chat_postMessage(
        channel=channel_id,
        text=f"{squad.display_name} 일일 작업 검토",
    )

    # 담당자별 메시지 + 스레드 댓글
    for user_id, texts in by_person.items():
        response = slack_client.chat_postMessage(
            channel=channel_id,
            text=f"<@{user_id}> 님 아래 작업을 확인해주세요.",
        )
        thread_text = "\n".join(f"• {text}" for text in texts)
        slack_client.chat_postMessage(
            channel=channel_id,
            text=thread_text,
            thread_ts=response["ts"],
        )


def _get_usergroup_members(
    slack_client: WebClient, group_handle: str
) -> list[str] | None:
    """Slack usergroup의 멤버 ID 목록 반환"""
    usergroups_response = slack_client.usergroups_list()
    for group in usergroups_response["usergroups"]:
        if group["handle"] == group_handle:
            response = slack_client.usergroups_users_list(usergroup=group["id"])
            return response.get("users", [])
    print(f"[alert] 그룹 @{group_handle}를 찾을 수 없습니다.")
    return None


def _extract_task_assignee(
    result: dict, props, email_to_user_id: dict
) -> tuple[str, str, str | None]:
    """노션 결과에서 작업명, URL, 담당자 Slack ID를 추출"""
    try:
        task_name = result["properties"][props.title]["title"][0]["text"]["content"]
    except (KeyError, IndexError):
        task_name = "제목 없음"
    page_url = result["url"]
    people = result["properties"][props.assignee]["people"]
    slack_user_id = None
    if people:
        person = people[0].get("person")
        if person:
            slack_user_id = email_to_user_id.get(person["email"])
    return task_name, page_url, slack_user_id


@_register
def alert_overdue_tasks(
    notion: NotionClient,
    today: date,
    db_config: NotionDBConfig,
    email_to_user_id: dict,
    **kwargs,
) -> list[tuple[str | None, str]]:
    """대기 및 진행 중인 작업 중 종료일이 지난 작업"""
    if not db_config.properties.end_date:
        return []

    props = db_config.properties
    all_active = db_config.pending_statuses + db_config.in_progress_statuses

    status_filters = [
        {"property": props.status, "status": {"equals": s}} for s in all_active
    ]
    results = notion.data_sources.query(
        data_source_id=db_config.data_source_id,
        filter={
            "and": [
                {"or": status_filters},
                {
                    "property": props.end_date,
                    "formula": {"date": {"before": today.isoformat()}},
                },
            ]
        },
    )

    items = []
    for result in results.get("results", []):
        task_name, page_url, slack_user_id = _extract_task_assignee(
            result, props, email_to_user_id
        )
        text = f"작업 <{page_url}|{task_name}>이(가) 기한이 지났습니다."
        if not slack_user_id:
            text += " (담당자 확인 불가)"
        items.append((slack_user_id, text))
    return items


@_register
def alert_pending_but_started_tasks(
    notion: NotionClient,
    today: date,
    db_config: NotionDBConfig,
    email_to_user_id: dict,
    **kwargs,
) -> list[tuple[str | None, str]]:
    """시작일이 지났으나 아직 대기 상태인 작업"""
    if not db_config.properties.start_date or not db_config.pending_statuses:
        return []

    props = db_config.properties

    pending_filters = [
        {"property": props.status, "status": {"equals": s}}
        for s in db_config.pending_statuses
    ]
    results = notion.data_sources.query(
        data_source_id=db_config.data_source_id,
        filter={
            "and": [
                (
                    {"or": pending_filters}
                    if len(pending_filters) > 1
                    else pending_filters[0]
                ),
                {
                    "property": props.start_date,
                    "formula": {"date": {"before": today.isoformat()}},
                },
            ]
        },
    )

    items = []
    for result in results.get("results", []):
        task_name, page_url, slack_user_id = _extract_task_assignee(
            result, props, email_to_user_id
        )
        text = f"작업 <{page_url}|{task_name}>이(가) 시작일이 지났으나 아직 대기 상태입니다."
        if not slack_user_id:
            text += " (담당자 확인 불가)"
        items.append((slack_user_id, text))
    return items


@_register
def alert_no_due_tasks(
    notion: NotionClient,
    db_config: NotionDBConfig,
    email_to_user_id: dict,
    **kwargs,
) -> list[tuple[str | None, str]]:
    """기간 산정 없이 진행 중인 작업"""
    props = db_config.properties

    in_progress_filters = [
        {"property": props.status, "status": {"equals": s}}
        for s in db_config.in_progress_statuses
    ]
    results = notion.data_sources.query(
        data_source_id=db_config.data_source_id,
        filter={
            "and": [
                {"or": in_progress_filters},
                {"property": props.timeline, "date": {"is_empty": True}},
            ]
        },
    )

    items = []
    for result in results.get("results", []):
        task_name, page_url, slack_user_id = _extract_task_assignee(
            result, props, email_to_user_id
        )
        text = f"작업 <{page_url}|{task_name}>이(가) 기한이 지정되지 않은채로 진행되고 있습니다."
        if not slack_user_id:
            text += " (담당자 확인 불가)"
        items.append((slack_user_id, text))
    return items


@_register
def alert_no_tasks(
    notion: NotionClient,
    slack_client: WebClient,
    db_config: NotionDBConfig,
    email_to_user_id: dict,
    group_handle: str,
    **kwargs,
) -> list[tuple[str | None, str]]:
    """아무 작업도 진행 중이지 않은 작업자"""
    props = db_config.properties

    in_progress_filters = [
        {"property": props.status, "status": {"equals": s}}
        for s in db_config.in_progress_statuses
    ]
    in_progress_tasks = notion.data_sources.query(
        data_source_id=db_config.data_source_id, filter={"or": in_progress_filters}
    )

    assigned_emails = set()
    for task in in_progress_tasks.get("results", []):
        people = task["properties"][props.assignee].get("people", [])
        for person in people:
            person_info = person.get("person")
            if person_info:
                email = person_info.get("email")
                if email:
                    assigned_emails.add(email)

    group_user_ids = _get_usergroup_members(slack_client, group_handle)
    if group_user_ids is None:
        return []

    user_id_to_email = {v: k for k, v in email_to_user_id.items()}
    team_emails = [
        user_id_to_email[uid] for uid in group_user_ids if uid in user_id_to_email
    ]

    unassigned_emails = set(team_emails) - assigned_emails

    items = []
    for email in unassigned_emails:
        slack_user_id = email_to_user_id.get(email)
        items.append(
            (
                slack_user_id,
                "현재 진행중인 작업이 없습니다. 혹시 진행해야 할 업무가 누락되지 않았는지 확인 부탁드립니다.",
            )
        )
    return items


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Slack 메시지를 보내지 않고 콘솔에 출력만",
    )
    args = parser.parse_args()

    main(dry_run=args.dry_run)
