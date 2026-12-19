"""Overdue loans must never go silently unnoticed.

The daily reminder used to fire only for *unextendable* loans, so a loan that
was still renewable -- or one whose due date moved while the job was off --
could pass its due date without any notification at all. These tests pin the
three properties that make silent misses impossible:

* every open loan due within the window is announced, renewable or not;
* a loan already past its due date is announced as overdue, every day;
* each day inside the window is its own dedup token, so a loan that reaches
  its due date and then becomes overdue gets a second, distinct message.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, timedelta

from bib_tracker.config import Settings
from bib_tracker.db.connection import Database
from bib_tracker.notifications import notify_if_new
from bib_tracker.services import PollService, RenewalService


def _today() -> date:
    # The views and queries compute with date('now'), which is UTC. Seeding
    # on the local calendar drifts a day either way of UTC midnight.
    return datetime.now(UTC).date()


def _days(days: int) -> str:
    return (_today() + timedelta(days=days)).isoformat()


def _seed_loan(db_path, *, loan_key: str, due_date: str, title: str, can_be_renewed: bool = True) -> None:
    """One open loan row, seeded straight into the derived table -- the
    candidate queries read rows, not how the reconciler made them."""
    conn = sqlite3.connect(db_path)
    now = datetime.now(UTC).isoformat()
    conn.executescript(
        f"""
        INSERT OR IGNORE INTO accounts (id, name, library_type, username, base_url)
            VALUES (7, 'opac', 'stuttgart', 'u', 'http://opac.invalid');
        INSERT OR IGNORE INTO media (id, media_key, media_class, title, first_seen_at, last_seen_at)
            VALUES (7, 'overdue-media-7', 'book', '{title}', datetime('now'), datetime('now'));
        INSERT OR IGNORE INTO poll_runs (id, account_id, trigger, status, started_at, reconciled)
            VALUES (70, 7, 'schedule', 'success', datetime('now'), 1);
        INSERT OR IGNORE INTO copies (id, account_id, copy_key, media_id, library_type,
                                      first_seen_at, last_seen_at)
            VALUES (7, 7, 'overdue-copy-7', 7, 'stuttgart', datetime('now'), datetime('now'));
        """
    )
    conn.execute(
        """
        INSERT INTO loans (loan_key, account_id, copy_id, media_id, state,
                           lend_date, lend_date_source, first_seen_run_id, last_seen_run_id,
                           first_seen_at, last_seen_at, first_due_date, last_due_date,
                           can_be_renewed, derived_at)
        VALUES (?, 7, 7, 7, 'open', ?, 'exact', 70, 70, ?, ?, ?, ?, ?, ?)
        """,
        (
            loan_key,
            (_today() - timedelta(days=28)).isoformat(),
            now,
            now,
            due_date,
            due_date,
            int(can_be_renewed),
            now,
        ),
    )
    conn.commit()
    conn.close()


class FakeNotifier:
    """Stands in for apprise; records what would have gone out."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    @property
    def configured(self) -> bool:
        return True

    async def send(self, title: str, body: str) -> bool:
        self.sent.append((title, body))
        return True


def _renewal(db: Database, settings: Settings, poll_service: PollService) -> RenewalService:
    return RenewalService(db, settings, poll_service, FakeNotifier())


async def test_a_renewable_loan_due_soon_is_a_candidate(db, settings, poll_service) -> None:
    """The bug: only unextendable loans were candidates, so a renewable loan
    could pass its due date without any notification at all."""
    _seed_loan(db.path, loan_key="loan-renewable", due_date=_days(3), title="Renewable Book")

    service = _renewal(db, settings, poll_service)
    candidates = await service.due_soon_candidates(5)
    assert "Renewable Book" in [row["title"] for row in candidates]


async def test_an_overdue_loan_is_always_a_candidate(db, settings, poll_service) -> None:
    """An overdue loan is not done: it must stay a candidate every day until
    it is returned, however far past its due date."""
    _seed_loan(db.path, loan_key="loan-overdue", due_date=_days(-5), title="Overdue Book")

    service = _renewal(db, settings, poll_service)
    for _ in range(2):  # two consecutive daily passes
        candidates = await service.due_soon_candidates(5)
        assert "Overdue Book" in [row["title"] for row in candidates]


async def test_each_day_in_the_window_is_a_distinct_dedup_token(db, settings) -> None:
    """A loan that becomes overdue after a due-soon reminder must get a
    separate, distinct notification -- not be swallowed by one dedup key."""
    _seed_loan(db.path, loan_key="loan-window", due_date=_days(2), title="Window Book")
    notifier = FakeNotifier()

    day1 = await notify_if_new(db, notifier, "due_soon", "loan-window", _days(0), "Fällig", "body")
    assert day1 is True
    # Next day, same loan: the due date has not moved but the day has.
    day2 = await notify_if_new(db, notifier, "due_soon", "loan-window", _days(1), "Fällig", "body")
    assert day2 is True
    # Same day again: dedup holds.
    again = await notify_if_new(db, notifier, "due_soon", "loan-window", _days(1), "Fällig", "body")
    assert again is False


async def test_a_loan_beyond_the_window_is_not_a_candidate(db, settings, poll_service) -> None:
    _seed_loan(db.path, loan_key="loan-far", due_date=_days(10), title="Far Book")

    service = _renewal(db, settings, poll_service)
    assert "Far Book" not in [row["title"] for row in await service.due_soon_candidates(5)]


def test_the_due_body_distinguishes_overdue_from_due_soon() -> None:
    """The operator must be able to tell 'due in two days' from 'already
    late' -- one body for both is how overdue books get silently missed."""
    from bib_tracker.scheduler import _due_body

    soon = _due_body({"title": "T", "account": "a", "last_due_date": _days(2)}, 0)
    late = _due_body({"title": "T", "account": "a", "last_due_date": _days(-2)}, 2)
    assert "überfällig" not in soon
    assert "überfällig" in late
    assert "2" in late


async def test_overdue_candidates_exclude_future_loans(db, settings, poll_service) -> None:
    """The overdue alert is for loans already past their due date only."""
    _seed_loan(db.path, loan_key="loan-late", due_date=_days(-3), title="Late Book")
    _seed_loan(db.path, loan_key="loan-future", due_date=_days(3), title="Future Book")

    service = _renewal(db, settings, poll_service)
    titles = [row["title"] for row in await service.overdue_candidates()]
    assert titles == ["Late Book"]


async def test_the_overdue_job_announces_once_per_day(db, settings, poll_service) -> None:
    """End-to-end through the scheduler job: one message per day per loan,
    with an overdue-specific title and body."""
    from bib_tracker.scheduler import PollScheduler

    _seed_loan(db.path, loan_key="loan-job", due_date=_days(-2), title="Job Book")
    notifier = FakeNotifier()
    scheduler = PollScheduler(
        poll_service, settings, None, RenewalService(db, settings, poll_service, notifier), notifier
    )
    await scheduler._notify_overdue()
    await scheduler._notify_overdue()  # second pass same day: dedup holds

    assert len(notifier.sent) == 1
    title, body = notifier.sent[0]
    assert "überfällig" in title
    assert "überfällig" in body
