from datetime import datetime

import scheduler
from service.config import load_config


def test_business_day_filter_only_applies_to_restricted_jobs(monkeypatch):
    calls = []

    def run():
        calls.append("ran")

    restricted = scheduler._make_job_callable(run, "weekday", True)
    daily = scheduler._make_job_callable(run, "daily", False)
    monkeypatch.setattr(scheduler, "is_business_day", lambda today: False)
    restricted()
    assert not calls
    daily()
    assert len(calls) == 1
    monkeypatch.setattr(scheduler, "is_business_day", lambda today: True)
    restricted()
    assert len(calls) == 2


def test_configured_jobs_are_registered_with_seoul_triggers(monkeypatch):
    for key in ("SLACK_BOT_TOKEN", "WANTEDSPACE_API_KEY", "WANTEDSPACE_API_SECRET"):
        monkeypatch.setenv(key, "local")
    jobs = scheduler.build_scheduler().get_jobs()
    configured = load_config().scheduled_jobs
    assert configured
    assert len(jobs) == len({job.id for job in jobs}) == len(configured)
    by_id = {job.id: job for job in jobs}
    for config in configured:
        job = by_id[config.name]
        assert job.func.__module__ == config.module
        assert job.func.__name__ == config.function
        assert str(job.trigger.timezone) == "Asia/Seoul"

    friday = datetime(2026, 12, 18, 17, tzinfo=scheduler.KST)
    trigger = by_id["post_scrum_message"].trigger
    assert trigger.get_next_fire_time(None, friday) == datetime(
        2026, 12, 21, 16, tzinfo=scheduler.KST
    )
