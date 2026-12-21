"""
범용 봇 이벤트 핸들러들
"""

import asyncio
from datetime import datetime, timedelta
import importlib
import traceback

from slack_bolt.context.respond.async_respond import AsyncRespond

from . import analyze_oom, route_bug, route_dev_env_infra_bug
from .background import spawn
from .robot_tools import ROBOT_INSTRUCTIONS, build_robot_tools
from .tools.slack_place import SlackPlace
from .event_dedup import is_duplicate_event
from .common import (
    KST,
    ThreadAgent,
    answer,
)


def revise_request(feedback: str, previous: str, verbatim: bool) -> str:
    """[수정] 창에 적은 글을 에이전트에게 줄 질문으로 감쌉니다.

    창에는 고칠 점("더 짧게")을 적기도, 보낼 문장 자체를 적기도 합니다. 에이전트가
    글만 보고 가리면 섞인 글을 잘못 읽으므로, 적은 사람이 창에서 고른 것을 그대로
    알려 줍니다.

    앞 초안도 함께 넘깁니다. 카드는 수정 요청 문구로 바뀌고 에이전트는 스레드의
    글만 읽으므로, 넘기지 않으면 "나머지는 그대로" 둘 앞 초안을 모릅니다.

    Args:
        feedback: [수정] 창에 적은 글
        previous: 수정을 누른 초안의 내용
        verbatim: 적은 사람이 "보낼 문장을 적었다" 고 골랐으면 True

    Returns:
        str: 에이전트에게 줄 질문
    """
    if verbatim:
        how = (
            "적은 사람이 *보낼 문장을 적었다* 고 골랐습니다. 아래 글을 한 글자도 고치지"
            " 말고 그대로 메일 본문·문자 문안 전체로 써서 새 초안을 올리세요."
            " 인사·서명·이모지를 덧붙이거나 말투를 바꾸지 않습니다."
            " 받는 사람·제목·첨부·예약은 앞 초안 그대로 둡니다.\n"
        )
    else:
        how = (
            "적은 사람이 *고칠 점을 적었다* 고 골랐습니다. 아래 글을 본문에 그대로 옮기지"
            " 말고, 말한 부분만 고치고 나머지는 앞 초안 그대로 둔 새 초안을 올리세요.\n"
        )
    return (
        "[초안 수정 요청] 아래 초안의 [수정] 창에 이렇게 적었습니다.\n"
        f"{how}\n"
        f"[수정 창에 적은 글]\n{feedback}\n\n"
        f"[앞 초안]\n{previous}"
    )


def get_thread_agent(app) -> ThreadAgent:
    """스레드에서 사람이 다음 질문을 한 것처럼 에이전트를 돌리는 콜백을 만듭니다.

    슬랙 이벤트 없이 에이전트를 태울 때 씁니다. 질문(text)은 스레드의 메시지가
    아니라 밖에서 오므로, 스레드의 마지막 메시지도 대화 기록에 남깁니다.
        - 문자·메일 초안 카드의 [수정]: get_draft_revise 가 수정 요청으로 감싸 태운다
        - 예약 작업의 회차: 예약을 건 스레드에서 예약한 사람이 물은 것처럼 돈다

    app/sms.py 등이 아니라 여기서 만듭니다. 저쪽에서 이 모듈을 부르면
    general → sms → general 로 순환합니다.

    Args:
        app: slack_bolt AsyncApp

    Returns:
        ThreadAgent: `async (channel, thread_ts, user, text) -> None` 콜백
    """

    async def run(channel: str, thread_ts: str, user: str, text: str) -> None:
        say = SlackPlace(app.client, channel, thread_ts).post
        tools = await build_robot_tools(app.client, user, channel, thread_ts)
        await answer(
            thread_ts,
            channel,
            user,
            text,
            say,
            app.client,
            tools,
            ROBOT_INSTRUCTIONS,
            asked_in_thread=False,
        )

    return run


def get_draft_revise(app):
    """문자·메일 초안 [수정] 창의 글을 초안을 쓴 에이전트에게 되돌리는 콜백을 만듭니다.

    카드의 [수정] 은 모달로 글만 받습니다. 그 글을 revise_request 로 감싸 스레드의
    다음 질문처럼 태워야, 에이전트가 앞의 대화(수신자·문안·의도)를 그대로 두고
    문안만 고쳐 새 초안을 올립니다.

    Args:
        app: slack_bolt AsyncApp

    Returns:
        `async (channel, thread_ts, user, text, previous, verbatim) -> None` 콜백
    """
    agent = get_thread_agent(app)

    async def revise(
        channel: str,
        thread_ts: str,
        user: str,
        text: str,
        previous: str,
        verbatim: bool,
    ) -> None:
        await agent(channel, thread_ts, user, revise_request(text, previous, verbatim))

    return revise


SLACK_DAILY_SCRUM_CHANNEL_ID = "C02JX95U7AP"
SLACK_DAILY_SCRUM_CANVAS_ID = "F05S8Q78CGZ"
SLACK_BUG_REPORT_CHANNEL_ID = "C07A5HVG6UR"
SLACK_DEV_ENV_INFRA_BUG_CHANNEL_ID = "C096HGFDFM1"

# 버그 신고 채널은 제품별로 나뉘어 있으므로, 채널이 곧 제품이다.
# 값은 service.teams.PRODUCT_USERGROUP_IDS 의 키와 같아야 한다.
BUG_REPORT_CHANNEL_TO_PRODUCT = {
    SLACK_BUG_REPORT_CHANNEL_ID: "코들",
}

USER_ID_TO_LAST_HUDDLE_JOINED_AT = {}


async def _run_wa_job(
    func,
    args: list[str],
    kwargs: dict,
    description: str,
    respond: AsyncRespond,
) -> None:
    """
    `/wa` 작업을 스레드에서 실행하고 결과를 실행한 사람에게만 보여줍니다.

    ack 이후에는 응답 경로가 response_url 뿐이라, 예외를 여기서 잡지 않으면 실패가 파드
    로그에만 남고 사용자에게는 "진행 중" 에서 멈춘 것처럼 보인다.

    Args:
        func: 작업 함수
        args: 작업 함수의 위치 인자
        kwargs: 작업 함수의 키워드 인자
        description: 작업 표의 설명. 실패 안내에 쓴다
        respond: 슬래시 커맨드의 response_url 응답 함수
    """
    try:
        result = await asyncio.to_thread(func, *args, **kwargs)
    except Exception as error:
        traceback.print_exc()
        await respond(f":x: {description} 에 실패했습니다.\n```{error}```")
        return
    if isinstance(result, str):
        await respond(result)


def register_general_handlers(app):
    """
    범용 봇의 이벤트 핸들러를 등록합니다.
    """

    @app.event("app_mention")
    async def app_mention(body, say):
        """
        슬랙에서 로봇을 멘션하여 대화를 시작하면 호출되는 이벤트
        """
        if is_duplicate_event(body):
            return

        event = body.get("event")

        if event is None:
            return

        # 봇이 보낸 메시지는 무시 (자기 자신을 태그하는 무한 루프 방지)
        if event.get("bot_id"):
            return

        thread_ts = event.get("thread_ts") or body["event"]["ts"]
        channel = event["channel"]
        user = event.get("user")
        text = event["text"]

        # OOM 분석 요청 감지 (특정 채널의 스레드에서 "분석" 키워드 멘션)
        # 예: "@봇 분석해줘", "@봇 이 알림 분석해주세요"
        if channel == "C07B6FT3R5L" and "분석" in text and event.get("thread_ts"):
            await analyze_oom.analyze_oom_alert(app.client, body, say)
            return

        tools = await build_robot_tools(app.client, user, channel, thread_ts)
        await answer(
            thread_ts,
            channel,
            user,
            text,
            say,
            app.client,
            tools,
            ROBOT_INSTRUCTIONS,
        )

    @app.event("message")
    async def message(body, say):
        """
        DM으로 받은 질문에 답하고,
        버그 신고 채널에 올라오는 메시지를 LLM으로 분석하여
        Notion에 버그 작업을 생성하고, 시급한 경우 담당 그룹을 태그합니다.
        """
        if is_duplicate_event(body):
            return

        event = body.get("event", {})
        channel = event.get("channel")

        if event.get("channel_type") == "im":
            # 봇 메시지와 편집·삭제 등 서브타입 이벤트는 무시
            if event.get("bot_id") or event.get("subtype"):
                return

            thread_ts = event.get("thread_ts") or event["ts"]
            user = event.get("user")
            tools = await build_robot_tools(app.client, user, channel, thread_ts)
            await answer(
                thread_ts,
                channel,
                user,
                event["text"],
                say,
                app.client,
                tools,
                ROBOT_INSTRUCTIONS,
            )
        elif channel in BUG_REPORT_CHANNEL_TO_PRODUCT:
            # 메시지 편집 이벤트 필터링
            subtype = event.get("subtype")
            print(f"Subtype: {subtype}")
            if subtype != "bot_message":
                print("Skipping non-bot message")
                return

            thread_ts = event.get("thread_ts")
            message_ts = event.get("ts")
            print(f"Thread TS: {thread_ts}, Message TS: {message_ts}")

            if thread_ts is None or thread_ts == message_ts:
                print("Routing bug report")
                await route_bug.route_bug(
                    app.client, body, BUG_REPORT_CHANNEL_TO_PRODUCT[channel]
                )
        elif channel == SLACK_DEV_ENV_INFRA_BUG_CHANNEL_ID:
            # 메시지 편집 이벤트 필터링
            subtype = event.get("subtype")
            print(f"Subtype: {subtype}")
            if subtype != "bot_message":
                print("Skipping non-bot message")
                return

            thread_ts = event.get("thread_ts")
            message_ts = event.get("ts")
            print(f"Thread TS: {thread_ts}, Message TS: {message_ts}")

            if thread_ts is None or thread_ts == message_ts:
                print("Routing dev env infra bug report")
                await route_dev_env_infra_bug.route_dev_env_infra_bug(app.client, body)

    # 자동화 작업 표 — 단일 진입 커맨드 `/wa <작업>` 로 라우팅한다.
    # 슬랙 앱 UI 에는 `/wa` 하나만 등록하면 되고, 새 작업은 이 표에 한 줄만 추가한다.
    # 각 튜플: (작업명, module_path, func_name, description[, body_kwargs])
    # 작업명 뒤에 남은 토큰은 함수의 위치 인자로 전달한다.
    # 예: `/wa reset-develop jce-class-rails` → func("jce-class-rails")
    # body_kwargs 는 선택사항으로, body 에서 값을 꺼내 함수 키워드 인자로 전달할 매핑이다.
    # 예: {"caller_slack_user_id": "user_id"} → func(caller_slack_user_id=body.get("user_id"))
    # 함수가 문자열을 반환하면 실행한 사람에게만 보이는 응답으로 되돌려준다.
    _JOBS = [
        (
            "validate-customer-reports",
            "scripts.validate_customer_reports",
            "main",
            "고객 보고서 검증",
        ),
        (
            "manage-tasks-daily",
            "scripts.manage_tasks_daily",
            "main",
            "일일 작업 알림 처리",
        ),
        (
            "notify-upcoming-workevent",
            "scripts.notify_upcoming_workevent",
            "main",
            "근태 예정 알림 생성",
        ),
        (
            "notify-worktime-left",
            "scripts.notify_worktime_left",
            "main",
            "잔여 근무시간 계산",
        ),
        (
            "collect-review-stats",
            "scripts.collect_review_stats",
            "main",
            "리뷰 통계 수집",
        ),
        (
            "collect-coding-rule-feedbacks",
            "scripts.collect_coding_rule_feedbacks",
            "main",
            "코딩 규칙 피드백 수집",
        ),
        (
            "post-scrum-message",
            "scripts.post_scrum_message",
            "main",
            "스크럼 메시지 발송",
        ),
        (
            "schedule-scrum-mention",
            "scripts.schedule_scrum_mention",
            "main",
            "스크럼 멘션 발송",
        ),
        (
            "summarize-deployment",
            "app.summarize_deployment",
            "summarize_deployment",
            "배포 요약을 작성",
            {"caller_slack_user_id": "user_id"},
        ),
        (
            "crawl-education-bids",
            "scripts.crawl_education_bids",
            "main",
            "교육 외주 입찰공고 수집·평가",
        ),
        (
            "reset-develop",
            "scripts.reset_develop",
            "main",
            "develop 을 main 으로 초기화",
            {"caller_slack_user_id": "user_id"},
        ),
    ]

    _JOB_BY_SUB = {
        sub: (mod, fn, desc, rest[0] if rest else None)
        for sub, mod, fn, desc, *rest in _JOBS
    }

    def _wa_usage():
        lines = ["사용법: `/wa <작업> [인자]`", "", "작업 목록:"]
        lines += [f"• `{sub}` — {meta[2]}" for sub, meta in _JOB_BY_SUB.items()]
        return "\n".join(lines)

    @app.command("/wa")
    async def handle_wa(ack, body, respond):
        text = (body.get("text") or "").strip()
        sub = text.split()[0] if text else ""
        if sub in ("", "help", "list"):
            await ack(text=_wa_usage())
            return
        meta = _JOB_BY_SUB.get(sub)
        if not meta:
            await ack(text=f"알 수 없는 작업: `{sub}`\n\n{_wa_usage()}")
            return
        module_path, func_name, description, body_kwargs = meta
        await ack(text=f"⏳ {description} 중입니다…")
        module = importlib.import_module(module_path)
        func = getattr(module, func_name)
        args = text.split()[1:]
        kwargs = {kw: body.get(bk) for kw, bk in (body_kwargs or {}).items()}
        # 슬래시 커맨드 응답은 리스너가 끝나야 나가므로, 작업을 기다리면 3초 제한에 걸려
        # ack 대신 타임아웃이 뜬다. 작업 결과와 실패는 _run_wa_job 이 response_url 로 보낸다.
        spawn(_run_wa_job(func, args, kwargs, description, respond))
