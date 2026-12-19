"""An extension the library made on its own must be announced too.

The reconciler observes renewals (due date moved, times_renewed grew) and
records them in the `renewals` table, but nothing told the operator: an
automatic extension by the library -- or one made in the OPAC app -- passed
in silence. These tests pin that every observed renewal produces one
notification, deduped on (loan, due_date_after) so a rebuild of the same
observation does not re-announce.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from bib_tracker.config import AccountConfig, Settings
from bib_tracker.db import queries
from bib_tracker.db.connection import Database
from bib_tracker.library.reconcile import rebuild_history, reconcile_pending
from tests.test_reconcile import loan, record_poll

ACCOUNT_NAME = "remseck"
DAY = timedelta(days=1)
T0 = datetime(2026, 3, 1, 8, 0)


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    @property
    def configured(self) -> bool:
        return True

    async def send(self, title: str, body: str) -> bool:
        self.sent.append((title, body))
        return True


@pytest.fixture
async def account(db: Database) -> int:
    await queries.sync_accounts(db, [AccountConfig(name=ACCOUNT_NAME, library_type="remseck", username="1")])
    row = await queries.get_account(db, ACCOUNT_NAME)
    assert row is not None
    return row.id


async def _two_polls_with_renewal(db: Database, settings: Settings, account_id: int) -> None:
    await record_poll(db, [loan("Momo", item_id="1", due="2026-03-29")], at=T0, account_id=account_id)
    await reconcile_pending(db, settings)
    await record_poll(
        db,
        [loan("Momo", item_id="1", due="2026-04-26", times_renewed=1)],
        at=T0 + 20 * DAY,
        account_id=account_id,
    )


async def test_an_observed_renewal_is_announced(db: Database, settings: Settings, account: int) -> None:
    """A renewal the library made (or the user made elsewhere) must be
    announced, not just recorded in the renewals table."""
    notifier = FakeNotifier()
    await _two_polls_with_renewal(db, settings, account)

    report = await reconcile_pending(db, settings, notifier=notifier)

    assert report.renewed == 1
    assert len(notifier.sent) == 1
    title, body = notifier.sent[0]
    assert "erlängert" in title  # "verlängert"
    assert "Momo" in body
    assert "2026-04-26" in body


async def test_a_rebuild_does_not_re_announce(db: Database, settings: Settings, account: int) -> None:
    """Dedup on (loan, due_date_after): rebuilding the same observations must
    not send the announcement twice."""
    notifier = FakeNotifier()
    await _two_polls_with_renewal(db, settings, account)

    await reconcile_pending(db, settings, notifier=notifier)
    first = len(notifier.sent)
    assert first == 1

    # The maintenance rebuild replays every run from the observations.
    await rebuild_history(db, settings, notifier=notifier)
    assert len(notifier.sent) == first
