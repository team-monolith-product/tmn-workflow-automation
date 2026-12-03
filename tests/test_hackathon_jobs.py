import importlib

import pytest

from scripts import sync_hackathon_calendar as sync_script
from service.config import load_config

HACKATHON_JOBS = [
    "post_hackathon_weekly_plan",
    "post_hackathon_tomorrow_reminder",
]


def jobs_by_name():
    return {job.name: job for job in load_config().scheduled_jobs}


@pytest.mark.parametrize("name", HACKATHON_JOBS)
def test_scheduled_job_points_at_a_real_callable(name):
    job = jobs_by_name()[name]
    module = importlib.import_module(job.module)
    assert callable(getattr(module, job.function))


def test_schedules():
    jobs = jobs_by_name()
    assert jobs["post_hackathon_weekly_plan"].cron["day_of_week"] == "fri"
    assert "day_of_week" not in jobs["post_hackathon_tomorrow_reminder"].cron
    assert not jobs["post_hackathon_tomorrow_reminder"].business_day_only


def test_sync_is_not_a_standalone_scheduled_job():
    assert "sync_hackathon_calendar" not in jobs_by_name()


def test_sync_main_reports_counts(monkeypatch, capsys):
    counts = {"created": 2, "updated": 1, "unchanged": 5, "removed": 3}
    monkeypatch.setattr(sync_script, "new_notion_client", lambda: "client")
    monkeypatch.setattr(sync_script, "sync_leads_to_calendar", lambda notion: counts)
    sync_script.main()
    out = capsys.readouterr().out
    assert (
        "생성 2" in out and "수정 1" in out and "변경 없음 5" in out and "제거 3" in out
    )
