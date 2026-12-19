"""Automatic renewal of loans the user can no longer extend themselves.

The whole point of auto-renew is the save-it-before-it-goes-late case: it
acts only on unextendable loans, asks the library once per (loan, due date),
and re-polls afterwards rather than guessing the new due date. These tests
pin that contract down.
"""

from __future__ import annotations

from datetime import date, timedelta
from urllib.parse import parse_qs

import httpx
import respx

from bib_tracker.config import Settings
from bib_tracker.db.connection import Database
from bib_tracker.services import PollService, RenewalService
from tests.conftest import library_fixture

OPAC = "http://opac.test"
#: The unextendable row in remseck_checkouts.html: 0 of 3 left, "Keine
#: Verlängerung möglich", due 2026-03-01 (overdue, so always inside any
#: threshold).
MOMO_DUE = "2026-03-01"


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


def _checkouts(*, momo_due: str | None = None) -> str:
    """The fixture with Momo's due date moved, for the retry-token tests."""
    html = library_fixture("remseck_checkouts.html")
    if momo_due is not None:
        html = html.replace(f'data-order="{MOMO_DUE} 23:59:00"', f'data-order="{momo_due} 23:59:00"')
    return html


def _mock(
    *,
    renew_ok: bool = True,
    checkouts: str | None = None,
    later_checkouts: str | None = None,
) -> respx.MockRouter:
    html = checkouts if checkouts is not None else _checkouts()
    respx.post(f"{OPAC}/cgi-bin/koha/opac-user.pl").mock(return_value=httpx.Response(200, html=html))
    respx.get(f"{OPAC}/cgi-bin/koha/opac-account.pl").mock(
        return_value=httpx.Response(200, html=library_fixture("remseck_no_fees.html"))
    )
    respx.get(f"{OPAC}/cgi-bin/koha/opac-detail.pl").mock(
        return_value=httpx.Response(200, html=library_fixture("remseck_detail.html"))
    )

    if later_checkouts is None:
        respx.get(f"{OPAC}/cgi-bin/koha/opac-user.pl").mock(return_value=httpx.Response(200, html=html))
    else:
        # First read: the original page. Every re-poll after that sees the
        # moved due date, as a real extension would produce. Koha 25.11 logins
        # begin with a GET of the same page, so the original has to survive
        # the login fetch as well as the poll's own.
        reads = {"n": 0}

        def serve(_request: httpx.Request) -> httpx.Response:
            reads["n"] += 1
            body = html if reads["n"] <= 2 else later_checkouts
            return httpx.Response(200, html=body)

        respx.get(f"{OPAC}/cgi-bin/koha/opac-user.pl").mock(side_effect=serve)

    def renew(request: httpx.Request) -> httpx.Response:
        if not renew_ok:
            return httpx.Response(302, headers={"Location": f"{OPAC}/cgi-bin/koha/opac-user.pl"})
        posted = parse_qs(request.content.decode())
        item = (posted.get("issue") or posted.get("item", [""]))[0]
        return httpx.Response(302, headers={"Location": f"{OPAC}/cgi-bin/koha/opac-user.pl?renewed={item}"})

    respx.post(f"{OPAC}/cgi-bin/koha/opac-renew.pl").mock(side_effect=renew)
    return respx


def _renewal_service(
    db: Database, settings: Settings, poll_service: PollService, notifier: FakeNotifier
) -> RenewalService:
    return RenewalService(db, settings, poll_service, notifier)


async def _attempts(db: Database) -> list[dict]:
    rows = await db.fetch_all("SELECT loan_key, due_date_before, success FROM auto_renew_attempts ORDER BY id")
    return [dict(row) for row in rows]


async def _renew_calls() -> int:
    return respx.calls.call_count  # narrowed by callers via route assertions


@respx.mock
async def test_an_unextendable_due_loan_is_renewed_once_and_announced(
    db: Database, settings: object, poll_service: PollService
) -> None:
    _mock()
    await poll_service.poll("remseck")
    notifier = FakeNotifier()
    service = _renewal_service(db, settings, poll_service, notifier)

    outcomes = await service.auto_renew_pass()

    assert [outcome.title for outcome in outcomes] == ["Momo"]
    attempts = await _attempts(db)
    assert len(attempts) == 1
    assert attempts[0]["success"] == 1
    assert attempts[0]["due_date_before"] == MOMO_DUE
    assert len(notifier.sent) == 1
    assert "Autoverlängerung" in notifier.sent[0][0]

    # A second pass must not re-ask the library nor re-announce: the attempt
    # row is the retry token.
    routes = [call.request for call in respx.calls if "opac-renew.pl" in str(call.request.url)]
    assert len(routes) == 1
    await service.auto_renew_pass()
    assert len(await _attempts(db)) == 1
    assert len(notifier.sent) == 1


@respx.mock
async def test_a_moved_due_date_is_attempted_again(db: Database, settings: object, poll_service: PollService) -> None:
    """Retry only when the due date actually moved — that is the token's job."""
    moved = (date.today() + timedelta(days=1)).isoformat()
    _mock(later_checkouts=_checkouts(momo_due=moved))
    await poll_service.poll("remseck")
    notifier = FakeNotifier()
    service = _renewal_service(db, settings, poll_service, notifier)

    await service.auto_renew_pass()
    # The re-poll after the renewal already saw the new due date.
    first = await _attempts(db)
    assert len(first) == 1

    await service.auto_renew_pass()
    second = await _attempts(db)
    assert len(second) == 2
    assert {row["due_date_before"] for row in second} == {MOMO_DUE, moved}
    assert len(notifier.sent) == 2

    # Nothing moved since; a third pass changes nothing.
    await service.auto_renew_pass()
    assert len(await _attempts(db)) == 2


@respx.mock
async def test_renewable_loans_are_left_to_the_manual_route(
    db: Database, settings: object, poll_service: PollService
) -> None:
    """Only Momo is unextendable in the fixture; the other three still have
    renewals left and must not be touched."""
    _mock()
    await poll_service.poll("remseck")
    service = _renewal_service(db, settings, poll_service, FakeNotifier())

    outcomes = await service.auto_renew_pass()

    assert {outcome.title for outcome in outcomes} == {"Momo"}


@respx.mock
async def test_a_loan_not_due_yet_is_untouched(db: Database, settings: object, poll_service: PollService) -> None:
    in_ten = (date.today() + timedelta(days=10)).isoformat()
    _mock(checkouts=_checkouts(momo_due=in_ten))
    await poll_service.poll("remseck")
    notifier = FakeNotifier()
    service = _renewal_service(db, settings, poll_service, notifier)

    assert await service.auto_renew_pass() == []
    assert await _attempts(db) == []
    assert notifier.sent == []


@respx.mock
async def test_a_refused_renewal_is_recorded_and_announced(
    db: Database, settings: object, poll_service: PollService
) -> None:
    """A refusal must reach the operator: the loan stays open and its due
    date approaches, so silence is how books go unnoticed."""
    _mock(renew_ok=False)
    await poll_service.poll("remseck")
    notifier = FakeNotifier()
    service = _renewal_service(db, settings, poll_service, notifier)

    outcomes = await service.auto_renew_pass()

    assert outcomes[0].success is False
    attempts = await _attempts(db)
    assert len(attempts) == 1
    assert attempts[0]["success"] == 0
    assert len(notifier.sent) == 1
    title, _body = notifier.sent[0]
    assert "fehlgeschlagen" in title.lower()

    # Refused at this due date: not asked again until the date moves, and
    # the same refusal is not announced twice either.
    await service.auto_renew_pass()
    assert len(await _attempts(db)) == 1
    assert len(notifier.sent) == 1


@respx.mock
async def test_overdue_loans_count_as_due(db: Database, settings: object, poll_service: PollService) -> None:
    """Momo's fixture due date is long past; `<= threshold` includes it."""
    _mock()
    await poll_service.poll("remseck")
    service = _renewal_service(db, settings, poll_service, FakeNotifier())

    candidates = await service.auto_renew_candidates(3)

    assert [row["title"] for row in candidates] == ["Momo"]
    assert await service.auto_renew_candidates(-100000) == []


@respx.mock
async def test_the_weekly_window_is_the_following_week(
    db: Database, settings: object, poll_service: PollService
) -> None:
    """+7..+13 days for the Sunday digest; Momo's overdue date must not match.
    The weekly digest remains unextendable-only: it is a heads-up for the
    loans auto-renew cannot save, not a general due-date reminder."""
    in_ten = (date.today() + timedelta(days=10)).isoformat()
    _mock(checkouts=_checkouts(momo_due=in_ten))
    await poll_service.poll("remseck")
    service = _renewal_service(db, settings, poll_service, FakeNotifier())

    assert [row["title"] for row in await service.next_week_candidates()] == ["Momo"]
