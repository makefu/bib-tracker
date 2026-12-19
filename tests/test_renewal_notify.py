"""Every failed renewal must reach the operator.

A refused extension was only visible in the attempt ledger: the loan stays
open, the due date passes, and nobody hears about it unless they look. The
renewal pass must announce every failed attempt, deduped on (loan, due date)
so a refusal is not re-sent while the date has not moved.
"""

from urllib.parse import parse_qs

import httpx
import respx

from bib_tracker.db.connection import Database
from bib_tracker.services import PollService, RenewalService
from tests.conftest import library_fixture

OPAC = "http://opac.test"
MOMO_DUE = "2026-03-01"


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    @property
    def configured(self) -> bool:
        return True

    async def send(self, title: str, body: str) -> bool:
        self.sent.append((title, body))
        return True


def _mock(*, renew_ok: bool) -> None:
    html = library_fixture("remseck_checkouts.html")
    respx.post(f"{OPAC}/cgi-bin/koha/opac-user.pl").mock(return_value=httpx.Response(200, html=html))
    respx.get(f"{OPAC}/cgi-bin/koha/opac-user.pl").mock(return_value=httpx.Response(200, html=html))
    respx.get(f"{OPAC}/cgi-bin/koha/opac-account.pl").mock(
        return_value=httpx.Response(200, html=library_fixture("remseck_no_fees.html"))
    )

    def renew(request: httpx.Request) -> httpx.Response:
        if not renew_ok:
            return httpx.Response(302, headers={"Location": f"{OPAC}/cgi-bin/koha/opac-user.pl"})
        posted = parse_qs(request.content.decode())
        item = (posted.get("issue") or posted.get("item", [""]))[0]
        return httpx.Response(302, headers={"Location": f"{OPAC}/cgi-bin/koha/opac-user.pl?renewed={item}"})

    respx.post(f"{OPAC}/cgi-bin/koha/opac-renew.pl").mock(side_effect=renew)
    respx.get(f"{OPAC}/cgi-bin/koha/opac-detail.pl").mock(
        return_value=httpx.Response(200, html=library_fixture("remseck_detail.html"))
    )


@respx.mock
async def test_a_refused_auto_renewal_is_announced(db: Database, settings: object, poll_service: PollService) -> None:
    """The library refused; that must not pass in silence."""
    _mock(renew_ok=False)
    await poll_service.poll("remseck")
    notifier = FakeNotifier()
    service = RenewalService(db, settings, poll_service, notifier)

    outcomes = await service.auto_renew_pass()

    assert outcomes and outcomes[0].success is False
    assert len(notifier.sent) == 1
    title, body = notifier.sent[0]
    assert "Verlängerung" in title or "verweigert" in title.lower() or "fehlgeschlagen" in title.lower()
    assert "Momo" in body

    # Dedup on (loan, due date): a second pass at the same date must not
    # re-announce the refusal.
    await service.auto_renew_pass()
    assert len(notifier.sent) == 1


@respx.mock
async def test_a_manual_refused_renewal_is_announced(db: Database, settings: object, poll_service: PollService) -> None:
    """The deliberate click route fails the same way the automatic one does."""
    _mock(renew_ok=False)
    await poll_service.poll("remseck")
    notifier = FakeNotifier()
    service = RenewalService(db, settings, poll_service, notifier)

    rows = await db.fetch_all("SELECT loan_key FROM loans WHERE state = 'open' LIMIT 1")
    outcome = await service.renew_loan(str(rows[0]["loan_key"]))

    assert outcome.success is False
    assert len(notifier.sent) == 1


@respx.mock
async def test_a_successful_renewal_is_not_announced_as_failure(
    db: Database, settings: object, poll_service: PollService
) -> None:
    """The success path keeps its own message; a success must never produce a
    failure announcement."""
    _mock(renew_ok=True)
    await poll_service.poll("remseck")
    notifier = FakeNotifier()
    service = RenewalService(db, settings, poll_service, notifier)

    outcomes = await service.auto_renew_pass()

    assert outcomes and outcomes[0].success is True
    assert len(notifier.sent) == 1
    title, _body = notifier.sent[0]
    assert title == "Autoverlängerung erfolgreich"
