"""A library that stopped answering must not stop announcing itself.

A failed poll is recorded in poll_runs but the operator only sees it by
looking. These tests pin the contract that every failed poll produces one
notification, deduped on (account, day) so a still-broken account is not
re-announced every poll interval.
"""

from __future__ import annotations

from datetime import date

import httpx
import respx

from bib_tracker.db.connection import Database
from bib_tracker.notifications import notify_if_new
from bib_tracker.services import PollService
from tests.conftest import library_fixture

BASE_URL = "http://opac.test"


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    @property
    def configured(self) -> bool:
        return True

    async def send(self, title: str, body: str) -> bool:
        self.sent.append((title, body))
        return True


def _failing_poll() -> None:
    respx.get(f"{BASE_URL}/cgi-bin/koha/opac-user.pl").mock(side_effect=httpx.ConnectError("no route"))


def _mock_ok() -> None:
    respx.post(f"{BASE_URL}/cgi-bin/koha/opac-user.pl").mock(
        return_value=httpx.Response(200, html=library_fixture("remseck_checkouts.html"))
    )
    respx.get(f"{BASE_URL}/cgi-bin/koha/opac-user.pl").mock(
        return_value=httpx.Response(200, html=library_fixture("remseck_checkouts.html"))
    )
    respx.get(f"{BASE_URL}/cgi-bin/koha/opac-account.pl").mock(
        return_value=httpx.Response(200, html=library_fixture("remseck_no_fees.html"))
    )
    respx.get(f"{BASE_URL}/cgi-bin/koha/opac-detail.pl").mock(
        return_value=httpx.Response(200, html=library_fixture("remseck_detail.html"))
    )


@respx.mock
async def test_a_failed_poll_produces_a_notification(db: Database, settings, poll_service: PollService) -> None:
    """The run failed; the operator must be told, not just the log."""
    _failing_poll()
    notifier = FakeNotifier()
    service = PollService(db, settings, poll_service.accounts, notifier=notifier)
    await service.poll("remseck")

    rows = await db.fetch_all("SELECT kind, outcome FROM notifications WHERE kind = 'poll_failed'")
    assert len(rows) == 1
    assert rows[0]["outcome"] == "sent"


@respx.mock
async def test_a_second_failure_the_same_day_is_deduped(db: Database) -> None:
    """One announcement per account per day, not one per poll interval."""
    notifier = FakeNotifier()
    today = date.today().isoformat()
    ok1 = await notify_if_new(db, notifier, "poll_failed", "remseck", today, "Titel", "body")
    ok2 = await notify_if_new(db, notifier, "poll_failed", "remseck", today, "Titel", "body")
    assert ok1 is True
    assert ok2 is False


@respx.mock
async def test_a_successful_poll_produces_no_notification(db: Database, settings, poll_service: PollService) -> None:
    _mock_ok()
    await poll_service.poll("remseck")

    rows = await db.fetch_all("SELECT 1 AS x FROM notifications WHERE kind = 'poll_failed'")
    assert rows == []
