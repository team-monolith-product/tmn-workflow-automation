import importlib

import pytest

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
