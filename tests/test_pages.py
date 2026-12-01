"""The server-rendered pages."""

from __future__ import annotations

import httpx
import pytest
import respx

from tests.conftest import library_fixture, seed_chain

BASE_URL = "http://opac.test"


def _mock(checkouts: str) -> None:
    respx.post(f"{BASE_URL}/cgi-bin/koha/opac-user.pl").mock(return_value=httpx.Response(200, html=checkouts))
    respx.get(f"{BASE_URL}/cgi-bin/koha/opac-user.pl").mock(return_value=httpx.Response(200, html=checkouts))
    respx.get(f"{BASE_URL}/cgi-bin/koha/opac-account.pl").mock(
        return_value=httpx.Response(200, html=library_fixture("remseck_no_fees.html"))
    )


@pytest.mark.parametrize("path", ["/", "/history?state=open", "/history", "/runs"])
async def test_pages_render_without_any_data(client: httpx.AsyncClient, path: str) -> None:
    """A fresh install must not 500 on an empty database."""
    response = await client.get(path)
    assert response.status_code == 200
    assert "<!DOCTYPE html>" in response.text
    assert "bib-tracker" in response.text


async def test_the_shell_links_the_vendored_assets(client: httpx.AsyncClient) -> None:
    body = (await client.get("/")).text
    assert "/static/vendor/htmx.min.js" in body
    assert "/static/vendor/alpine.min.js" in body
    # Nothing may be pulled from a CDN at runtime.
    assert "http://cdn" not in body
    assert "https://cdn" not in body


async def test_an_empty_history_explains_itself(client: httpx.AsyncClient) -> None:
    body = (await client.get("/history")).text
    assert "Keine Ausleihen" in body


async def test_a_skip_link_comes_first(client: httpx.AsyncClient) -> None:
    body = (await client.get("/")).text
    assert body.index('class="skip"') < body.index('class="shell"')


@respx.mock
async def test_history_shows_loans_with_their_date_precision(api: httpx.AsyncClient) -> None:
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    _mock(library_fixture("remseck_checkouts_returned.html"))
    await api.post("/api/accounts/remseck/poll")

    body = (await api.get("/history")).text

    assert "Die unendliche Geschichte" in body
    assert "zurück" in body
    # A start that predates tracking is marked, not silently shown as a date.
    assert "date--unknown" in body or "date--inferred" in body


@respx.mock
async def test_history_filters_narrow_the_list(api: httpx.AsyncClient) -> None:
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")

    body = (await api.get("/history", params={"q": "Momo"})).text
    assert "Momo" in body
    assert "Tschick" not in body


@respx.mock
async def test_an_htmx_request_gets_only_the_fragment(api: httpx.AsyncClient) -> None:
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")

    response = await api.get("/history", headers={"HX-Request": "true"})

    assert response.status_code == 200
    assert "<!DOCTYPE html>" not in response.text
    assert 'id="results"' in response.text
    assert "Momo" in response.text


@respx.mock
async def test_a_history_restore_gets_the_whole_page_back(api: httpx.AsyncClient) -> None:
    """Otherwise the back button leaves a bare fragment on screen."""
    response = await api.get(
        "/history",
        headers={"HX-Request": "true", "HX-History-Restore-Request": "true"},
    )
    assert "<!DOCTYPE html>" in response.text


@respx.mock
async def test_the_media_detail_offers_renewal_for_open_loans(api: httpx.AsyncClient) -> None:
    """Renewals belong to Home Assistant; here they must not be a stray click
    away from a row someone meant to open. The media detail is the one place
    they live, on the open loan's row."""
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")

    loans = (await api.get("/api/history")).json()["loans"]
    media_id = loans[0]["media_id"]

    body = (await api.get(f"/media/{media_id}")).text
    assert "Verlängern" in body
    assert 'hx-post="/api/loans/' in body


async def test_the_loans_page_redirects_to_history(client: httpx.AsyncClient) -> None:
    """Bookmarks and dashboard links keep working after the merge."""
    response = await client.get("/loans", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"].startswith("/history?state=open")


@respx.mock
async def test_the_dashboard_offers_to_renew_each_due_loan(api: httpx.AsyncClient) -> None:
    """The due-soon list is where a renewal gets clicked, so every row carries
    its renewal count, its colour, and the button."""
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")

    body = (await api.get("/")).text

    assert body.count('hx-post="/api/loans/') == 4
    # Remseck fixture, times_renewed/max_renewals: Momo 3/3 (refused),
    # die Geschichte 2/3, Tschick 0/2, Krabat 0/3.
    assert 'data-renew-tone="none"' in body
    assert 'data-renew-tone="last"' in body
    assert 'data-renew-tone="two"' in body
    assert "3/3 Verl." in body
    assert "2/3 Verl." in body
    assert "0/2 Verl." in body
    assert "0/3 Verl." in body
    assert 'disabled aria-disabled="true"' in body


@respx.mock
async def test_the_due_soon_list_refreshes_as_a_fragment(api: httpx.AsyncClient) -> None:
    """The row button re-pulls the list after renewing; an HTMX GET must get
    the partial back, not the whole shell."""
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")

    response = await api.get("/", headers={"HX-Request": "true"})
    assert response.text.lstrip().startswith('<div class="card"')
    assert "<!DOCTYPE" not in response.text


@respx.mock
async def test_the_history_table_shows_price_and_stars(api: httpx.AsyncClient) -> None:
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    media_id = (await api.get("/api/history")).json()["loans"][0]["media_id"]
    await api.post(f"/api/media/{media_id}/price", data={"price": "12,34"})
    await api.post(f"/api/media/{media_id}/rating", data={"rating": "3"})

    body = (await api.get("/history")).text
    assert "12,34\u00a0\u20ac" in body
    assert "cell-price" in body
    assert 'name="price"' in body
    assert 'name="rating"' in body
    assert "\u2605" in body


@respx.mock
async def test_the_media_page_lists_every_borrow_of_a_work(api: httpx.AsyncClient) -> None:
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")

    loans = (await api.get("/api/history")).json()["loans"]
    media_id = loans[0]["media_id"]

    response = await api.get(f"/media/{media_id}")

    assert response.status_code == 200
    assert loans[0]["title"] in response.text
    # The detail page is where repeat borrows of one work are collected.
    assert "Ausgeliehen" in response.text


async def test_an_unknown_work_is_a_404(client: httpx.AsyncClient) -> None:
    assert (await client.get("/media/9999")).status_code == 404


@respx.mock
async def test_the_media_page_answers_how_long_the_work_is_borrowed(api: httpx.AsyncClient, settings) -> None:
    """The loans table is per row; the page must also state the union of the
    work's intervals, because the reconciler splits one continuous possession
    into several rows whenever a poll misses the item."""
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    seed_chain(settings.db_path, 60, "tiptoi Puzzle", [(57, 45), (45, 30), (30, 10), (10, 1), (1, None)])

    body = (await api.get("/media/60")).text
    assert "Insgesamt 1 Ausleihe, 57 Tage" in body


@respx.mock
async def test_the_media_page_counts_separate_episodes(api: httpx.AsyncClient, settings) -> None:
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    seed_chain(settings.db_path, 61, "Krabat", [(20, 15), (5, 1)])

    body = (await api.get("/media/61")).text
    assert "Insgesamt 2 Ausleihen, 9 Tage" in body


@respx.mock
async def test_an_open_loan_row_renders_its_duration(api: httpx.AsyncClient, settings) -> None:
    """The generated duration_days is NULL while a loan runs; the row must
    still say how long it has been held instead of rendering an em dash."""
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    seed_chain(settings.db_path, 62, "Momo", [(7, None)])

    body = (await api.get("/media/62")).text
    assert "Verl\u00e4ngern" in body  # the row is open
    assert "7 Tage" in body


async def test_a_work_without_loans_hides_the_borrow_summary(client: httpx.AsyncClient, settings) -> None:
    """No loans means no totals row; the page must not render a bare label."""
    seed_chain(settings.db_path, 63, "Ohne Ausleihe", [])

    body = (await client.get("/media/63")).text
    assert "Ohne Ausleihe" in body
    assert "Insgesamt" not in body
