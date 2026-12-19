"""The automatic jobs on the scheduler.

Registration — not execution — is what can silently go wrong here: a bad
HH:MM, a DB override ignored after boot, or a notify job registered without
a configured channel. Execution paths are covered by the auto-renew and
notification suites against the services directly.
"""

from __future__ import annotations

from bib_tracker.db import queries
from bib_tracker.notifications import Notifier
from bib_tracker.scheduler import PollScheduler
from bib_tracker.services import RenewalService


def _scheduler(poll_service, settings, db, *, notifier: Notifier | None) -> PollScheduler:
    renewal = RenewalService(db, settings, poll_service, notifier)
    return PollScheduler(poll_service, settings, None, renewal, notifier)


def _job_times(scheduler: PollScheduler) -> dict[str, tuple[int, int]]:
    """job id → (hour, minute) of the next run, for cron jobs."""
    return {
        job.id: (job.next_run_time.hour, job.next_run_time.minute)
        for job in scheduler.get_jobs()
        if job.next_run_time is not None
    }


async def test_the_declared_times_place_the_jobs(poll_service, settings, db) -> None:
    settings.auto_renew_enabled = True
    settings.auto_renew_time = "07:15"
    settings.notify_due_time = "10:45"
    settings.notify_weekly = True
    settings.notify_weekly_time = "09:30"
    notifier = Notifier(settings)
    settings.apprise_url = "jsons://notify.test/x"

    scheduler = _scheduler(poll_service, settings, db, notifier=notifier)
    scheduler.start()
    try:
        assert _job_times(scheduler)["auto-renew"] == (7, 15)
        assert _job_times(scheduler)["notify-due-soon"] == (10, 45)
        assert _job_times(scheduler)["notify-weekly"] == (9, 30)
    finally:
        scheduler.shutdown()


async def test_an_unset_channel_registers_no_notify_jobs_but_keeps_renewal(poll_service, settings, db) -> None:
    """The renewal pass works without notifications; a notify job with no
    channel would only write 'failed' rows."""
    settings.auto_renew_enabled = True
    notifier = Notifier(settings)
    assert notifier.configured is False

    scheduler = _scheduler(poll_service, settings, db, notifier=notifier)
    scheduler.start()
    try:
        ids = set(_job_times(scheduler))
        assert "auto-renew" in ids
        assert "notify-due-soon" not in ids
        assert "notify-weekly" not in ids
        assert "notify-overdue" not in ids
    finally:
        scheduler.shutdown()


async def test_a_configured_channel_registers_the_overdue_alert(poll_service, settings, db) -> None:
    """The overdue alert must be registered whenever a channel exists, with
    or without auto-renew: it is the safety net for silently missed books."""
    settings.apprise_url = "jsons://notify.test/x"
    scheduler = _scheduler(poll_service, settings, db, notifier=Notifier(settings))
    scheduler.start()
    try:
        assert "notify-overdue" in _job_times(scheduler)
    finally:
        scheduler.shutdown()


async def test_a_disabled_auto_renew_registers_nothing(poll_service, settings, db) -> None:
    settings.auto_renew_enabled = False
    scheduler = _scheduler(poll_service, settings, db, notifier=Notifier(settings))
    scheduler.start()
    try:
        assert "auto-renew" not in [job.id for job in scheduler.get_jobs()]
    finally:
        scheduler.shutdown()


async def test_refresh_layers_the_db_overrides(poll_service, settings, db) -> None:
    """Boot registers the declared floor; refresh() must apply the operator's
    overrides without a restart — including turning a job off."""
    settings.auto_renew_enabled = True
    settings.apprise_url = "jsons://notify.test/x"
    notifier = Notifier(settings)
    scheduler = _scheduler(poll_service, settings, db, notifier=notifier)
    scheduler.start()
    try:
        assert _job_times(scheduler)["auto-renew"] != (23, 30)
        await queries.set_setting(db, "auto_renew_time", "23:30")
        await queries.set_setting(db, "notify_weekly", "0")
        await scheduler.refresh()
        assert _job_times(scheduler)["auto-renew"] == (23, 30)
        assert "notify-weekly" not in _job_times(scheduler)
        assert "notify-due-soon" in _job_times(scheduler)
    finally:
        scheduler.shutdown()


async def test_a_malformed_declared_time_falls_back_instead_of_raising(poll_service, settings, db) -> None:
    """YAML can carry anything; a typo must not keep the service from booting."""
    settings.auto_renew_enabled = True
    settings.auto_renew_time = "mittags"
    scheduler = _scheduler(poll_service, settings, db, notifier=Notifier(settings))
    scheduler.start()
    try:
        assert _job_times(scheduler)["auto-renew"] == (9, 0)
    finally:
        scheduler.shutdown()


async def test_a_malformed_override_time_is_ignored(poll_service, settings, db) -> None:
    settings.auto_renew_enabled = True
    scheduler = _scheduler(poll_service, settings, db, notifier=Notifier(settings))
    scheduler.start()
    try:
        await queries.set_setting(db, "auto_renew_time", "25:99")
        await scheduler.refresh()
        assert _job_times(scheduler)["auto-renew"] == (9, 0)
    finally:
        scheduler.shutdown()
