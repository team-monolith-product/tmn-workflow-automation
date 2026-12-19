import asyncio
import importlib
import logging

from slack_bolt.context.respond.async_respond import AsyncRespond

from app.background import run_in_background

logger = logging.getLogger(__name__)

_JOBS = {
    "validate_customer_reports": ("vcr", "고객 보고서 검증"),
    "manage_tasks_daily": ("mtd", "일일 작업 알림 처리"),
    "notify_upcoming_workevent": ("nuw", "근태 예정 알림 생성"),
    "notify_worktime_left": ("nwl", "잔여 근무시간 계산"),
    "post_scrum_message": ("psm", "스크럼 메시지 발송"),
    "schedule_scrum_mention": ("ssm", "스크럼 멘션 발송"),
    "crawl_education_bids": ("ceb", "교육 외주 입찰공고 수집·평가"),
    "reset_develop": ("rd", "develop 을 main 으로 초기화"),
}
_COMMANDS = {
    command: job
    for job, (alias, _) in _JOBS.items()
    for command in (job.replace("_", "-"), alias)
}
_USAGE = "\n".join(
    [
        "사용법: `/wa <작업> [인자]`",
        "",
        "작업 목록:",
        *(
            f"• `{job.replace('_', '-')}`, `{alias}` — {description}"
            for job, (alias, description) in _JOBS.items()
        ),
    ]
)


def _execute(job: str, args: list[str], user: str | None) -> object:
    module = importlib.import_module(f"scripts.{job}")
    if job == "reset_develop":
        return module.main(*args, caller_slack_user_id=user)
    return module.main(*args)


async def _run_job(
    job: str, args: list[str], user: str | None, respond: AsyncRespond
) -> None:
    try:
        result = await asyncio.to_thread(_execute, job, args, user)
    except (Exception, SystemExit) as error:
        logger.exception("Failed to run /wa %s", job)
        await respond(f":x: {_JOBS[job][1]} 에 실패했습니다.\n```{error}```")
        return
    if isinstance(result, str):
        await respond(result)


async def handle_wa(ack, body: dict, respond: AsyncRespond) -> None:
    parts = (body.get("text") or "").split()
    if not parts or parts[0] in ("help", "list"):
        await ack(text=_USAGE)
        return
    job = _COMMANDS.get(parts[0])
    if not job:
        await ack(text=f"알 수 없는 작업: `{parts[0]}`\n\n{_USAGE}")
        return

    await ack(text=f"⏳ {_JOBS[job][1]} 중입니다…")
    run_in_background(
        f"/wa {job}", _run_job(job, parts[1:], body.get("user_id"), respond)
    )
