"""Periodic polling.

APScheduler rather than a bare asyncio loop: coalescing and misfire grace mean
a host that was suspended over six poll windows produces one catch-up run
instead of six, and jitter keeps several accounts from hitting their libraries
in the same second. Re-implementing those correctly is most of the work a
hand-rolled loop would save.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from .config import Settings
from .db import queries
from .metadata.worker import EnrichmentWorker
from .notifications import Notifier, notify_if_new
from .services import PollService, RenewalService

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ScheduleSettings:
    """Effective times for the automatic jobs, DB overrides included."""

    auto_renew_enabled: bool
    auto_renew_time: str
    notify_due_days: int
    notify_due_time: str
    notify_overdue_time: str
    notify_weekly: bool
    notify_weekly_time: str


class PollScheduler:
    def __init__(
        self,
        service: PollService,
        settings: Settings,
        enrichment: EnrichmentWorker | None = None,
        renewal: RenewalService | None = None,
        notifier: Notifier | None = None,
    ) -> None:
        self._service = service
        self._settings = settings
        self._enrichment = enrichment
        self._renewal = renewal
        self._notifier = notifier
        # In-memory only: the schedule is derived from declarative config on
        # every boot, so persisting it would just let it go stale.
        self._scheduler = AsyncIOScheduler()

    def start(self) -> None:
        for account in self._service.accounts:
            if not account.enabled:
                continue
            self._scheduler.add_job(
                self._poll,
                trigger=IntervalTrigger(
                    minutes=self._settings.poll_interval_minutes,
                    jitter=self._settings.poll_jitter_seconds,
                ),
                args=[account.name],
                id=f"poll:{account.name}",
                name=f"Poll {account.name}",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=3600,
                replace_existing=True,
            )
        if self._enrichment is not None:
            # Short interval, small batches: enrichment is best-effort and must
            # never hold up a poll or the web server.
            self._scheduler.add_job(
                self._enrich,
                trigger=IntervalTrigger(seconds=60),
                id="enrichment",
                name="Metadata enrichment",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=300,
                replace_existing=True,
            )
        # The automatic jobs need an account to act on; without one they would
        # only log empty passes. Declared values here; refresh() layers the DB
        # overrides on top right after boot.
        if self._service.accounts:
            self._register_auto_jobs(self._declared())

        self._scheduler.start()
        _LOGGER.info(
            "Scheduled %d job(s); polls every %d minutes",
            len(self._scheduler.get_jobs()),
            self._settings.poll_interval_minutes,
        )

    @property
    def scheduler(self) -> AsyncIOScheduler:
        return self._scheduler

    def get_jobs(self) -> list[Any]:
        return list(self._scheduler.get_jobs())

    def _declared(self) -> _ScheduleSettings:
        """The declarative floor, for registration before any DB read."""
        settings = self._settings
        return _ScheduleSettings(
            auto_renew_enabled=settings.auto_renew_enabled,
            auto_renew_time=_time_or(settings.auto_renew_time, "09:00"),
            notify_due_days=settings.notify_due_days,
            notify_due_time=_time_or(settings.notify_due_time, "10:00"),
            notify_overdue_time=_time_or(settings.notify_overdue_time, "10:00"),
            notify_weekly=settings.notify_weekly,
            notify_weekly_time=_time_or(settings.notify_weekly_time, "09:30"),
        )

    async def _effective(self) -> _ScheduleSettings:
        db = self._service.db
        return _ScheduleSettings(
            auto_renew_enabled=await queries.effective_bool(db, self._settings, "auto_renew_enabled"),
            auto_renew_time=await queries.effective_time(db, self._settings, "auto_renew_time", "09:00"),
            notify_due_days=await queries.effective_int(db, self._settings, "notify_due_days"),
            notify_due_time=await queries.effective_time(db, self._settings, "notify_due_time", "10:00"),
            notify_overdue_time=await queries.effective_time(db, self._settings, "notify_overdue_time", "10:00"),
            notify_weekly=await queries.effective_bool(db, self._settings, "notify_weekly"),
            notify_weekly_time=await queries.effective_time(db, self._settings, "notify_weekly_time", "09:30"),
        )

    @staticmethod
    def _cron(value: str, **extra: str) -> CronTrigger:
        hour, _, minute = value.partition(":")
        return CronTrigger(hour=int(hour), minute=int(minute), **extra)

    def _register_auto_jobs(self, effective: _ScheduleSettings) -> None:
        if self._renewal is not None and effective.auto_renew_enabled:
            self._scheduler.add_job(
                self._auto_renew,
                trigger=self._cron(effective.auto_renew_time),
                id="auto-renew",
                name="Auto-renew",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=3600,
                replace_existing=True,
            )
        else:
            self._remove("auto-renew")
        if self._renewal is not None and self._notifier is not None and self._notifier.configured:
            self._scheduler.add_job(
                self._notify_due_soon,
                trigger=self._cron(effective.notify_due_time),
                kwargs={"days": effective.notify_due_days},
                id="notify-due-soon",
                name="Due-soon reminder",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=3600,
                replace_existing=True,
            )
            if effective.notify_weekly:
                # Sundays, for the week that starts after the current one.
                self._scheduler.add_job(
                    self._notify_weekly,
                    trigger=self._cron(effective.notify_weekly_time, day_of_week="sun"),
                    id="notify-weekly",
                    name="Weekly digest",
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=3600,
                    replace_existing=True,
                )
            else:
                self._remove("notify-weekly")
        else:
            self._remove("notify-due-soon")
            self._remove("notify-weekly")
        if self._renewal is not None and self._notifier is not None and self._notifier.configured:
            self._scheduler.add_job(
                self._notify_overdue,
                trigger=self._cron(effective.notify_overdue_time),
                id="notify-overdue",
                name="Overdue alert",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=3600,
                replace_existing=True,
            )
        else:
            self._remove("notify-overdue")

    def _remove(self, job_id: str) -> None:
        if self._scheduler.get_job(job_id) is not None:
            self._scheduler.remove_job(job_id)

    async def refresh(self) -> None:
        """Re-register the automatic jobs from effective settings.

        Called after boot and after the settings form saves, so an override
        takes effect at once rather than at the next restart.
        """
        self._register_auto_jobs(await self._effective())

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    async def _enrich(self) -> None:
        if self._enrichment is None:
            return
        try:
            await self._enrichment.run_once()
        except Exception:
            _LOGGER.exception("Metadata enrichment failed")

    async def _poll(self, name: str) -> None:
        try:
            await self._service.poll(name, trigger="schedule")
        except Exception:
            # Never let a job raise into APScheduler: one bad account must not
            # stop the others from being scheduled.
            _LOGGER.exception("Scheduled poll of %s failed", name)

    async def _notify_overdue(self) -> None:
        if self._renewal is None or self._notifier is None:
            return
        try:
            today = date.today().isoformat()
            for loan in await self._renewal.overdue_candidates():
                due = str(loan["last_due_date"])
                overdue_days = (date.today() - date.fromisoformat(due)).days
                # Dedup on the calendar day: an overdue loan must keep
                # reminding until it is returned, not once and done.
                await notify_if_new(
                    self._renewal.db,
                    self._notifier,
                    "overdue",
                    str(loan["loan_key"]),
                    today,
                    _due_title(loan, overdue_days),
                    _due_body(loan, overdue_days),
                )
        except Exception:
            _LOGGER.exception("Scheduled overdue notification failed")

    async def _auto_renew(self) -> None:
        if self._renewal is None:
            return
        try:
            outcomes = await self._renewal.auto_renew_pass()
            if outcomes:
                done = sum(1 for outcome in outcomes if outcome.success)
                _LOGGER.info("Auto-renew: %d attempt(s), %d succeeded", len(outcomes), done)
        except Exception:
            _LOGGER.exception("Scheduled auto-renew failed")

    async def _notify_due_soon(self, days: int = 5) -> None:
        if self._renewal is None or self._notifier is None:
            return
        try:
            today = date.today().isoformat()
            for loan in await self._renewal.due_soon_candidates(days):
                due = str(loan["last_due_date"])
                # Dedup on the calendar day, not the due date: a loan that
                # stays open past its due date must keep reminding every
                # day, and a due date that moved is a new fact anyway.
                overdue_days = (date.today() - date.fromisoformat(due)).days
                await notify_if_new(
                    self._renewal.db,
                    self._notifier,
                    "due_soon",
                    str(loan["loan_key"]),
                    today,
                    _due_title(loan, overdue_days),
                    _due_body(loan, overdue_days),
                )
        except Exception:
            _LOGGER.exception("Scheduled due-soon notification failed")

    async def _notify_weekly(self) -> None:
        if self._renewal is None or self._notifier is None:
            return
        try:
            week = _next_iso_week()
            for loan in await self._renewal.next_week_candidates():
                await notify_if_new(
                    self._renewal.db,
                    self._notifier,
                    "weekly",
                    str(loan["loan_key"]),
                    week,
                    "Nächste Woche fällig",
                    _due_body(loan, 0),
                )
        except Exception:
            _LOGGER.exception("Scheduled weekly notification failed")


def _time_or(value: str, default: str) -> str:
    return value if queries.valid_time(value) else default


def _due_title(loan: dict[str, Any], days_overdue: int) -> str:
    if days_overdue > 0:
        return f"Leihung ist {days_overdue} Tag(e) überfällig"
    return "Leihung steht bevor"


def _due_body(loan: dict[str, Any], days_overdue: int = 0) -> str:
    if days_overdue > 0:
        return (
            f"“{loan['title']}” ({loan['account']}) ist am {loan['last_due_date']} fällig"
            f" und ist bereits {days_overdue} Tag(e) überfällig."
        )
    return (
        f"“{loan['title']}” ({loan['account']}) ist am {loan['last_due_date']} fällig"
        " und lässt sich nicht selbst verlängern."
    )


def _next_iso_week() -> str:
    """ISO year-week one week ahead: the weekly digest's dedup key.

    The digest fires on Sunday about the +7..+13 day window, so the week being
    announced is the one after the current, not the current one.
    """
    target = datetime.now().date() + timedelta(days=7)
    year, week, _ = target.isocalendar()
    return f"{year}-W{week:02d}"
