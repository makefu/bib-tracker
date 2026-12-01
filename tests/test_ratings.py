"""Rating your own borrows."""

from __future__ import annotations

from datetime import UTC

import httpx
import respx

from bib_tracker.db import queries
from tests.conftest import library_fixture, seed_chain

BASE_URL = "http://opac.test"


def _mock(checkouts: str) -> None:
    respx.post(f"{BASE_URL}/cgi-bin/koha/opac-user.pl").mock(return_value=httpx.Response(200, html=checkouts))
    respx.get(f"{BASE_URL}/cgi-bin/koha/opac-user.pl").mock(return_value=httpx.Response(200, html=checkouts))
    respx.get(f"{BASE_URL}/cgi-bin/koha/opac-account.pl").mock(
        return_value=httpx.Response(200, html=library_fixture("remseck_no_fees.html"))
    )


async def _first_media_id(api: httpx.AsyncClient) -> int:
    loans = (await api.get("/api/history")).json()["loans"]
    return int(loans[0]["media_id"])


@respx.mock
async def test_rating_a_work_persists_and_returns_the_widget(api: httpx.AsyncClient) -> None:
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    media_id = await _first_media_id(api)

    response = await api.post(f"/api/media/{media_id}/rating", data={"rating": "4"})

    assert response.status_code == 200
    # The swap target comes back with the new value already selected.
    assert 'value="4"' in response.text
    assert "checked" in response.text
    assert (await api.get(f"/media/{media_id}")).text.count("checked") >= 1


@respx.mock
async def test_a_rating_can_be_cleared(api: httpx.AsyncClient) -> None:
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    media_id = await _first_media_id(api)

    await api.post(f"/api/media/{media_id}/rating", data={"rating": "5"})
    await api.post(f"/api/media/{media_id}/rating", data={"rating": "0"})

    body = (await api.get(f"/media/{media_id}")).text
    assert "checked" not in body


@respx.mock
async def test_an_out_of_range_rating_is_refused(api: httpx.AsyncClient) -> None:
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    media_id = await _first_media_id(api)

    assert (await api.post(f"/api/media/{media_id}/rating", data={"rating": "9"})).status_code == 400
    assert (await api.post(f"/api/media/{media_id}/rating", data={"rating": "x"})).status_code == 400


@respx.mock
async def test_notes_are_saved_against_the_work(api: httpx.AsyncClient) -> None:
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    media_id = await _first_media_id(api)

    await api.post(f"/api/media/{media_id}/notes", data={"review": "Beim zweiten Mal besser."})

    assert "Beim zweiten Mal besser." in (await api.get(f"/media/{media_id}")).text


@respx.mock
async def test_the_queue_offers_returned_but_unrated_items(api: httpx.AsyncClient) -> None:
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    _mock(library_fixture("remseck_checkouts_returned.html"))
    await api.post("/api/accounts/remseck/poll")

    body = (await api.get("/rate")).text
    assert "Die unendliche Geschichte" in body
    assert "1 offen" in body


@respx.mock
async def test_an_item_still_on_loan_is_not_in_the_queue(api: httpx.AsyncClient) -> None:
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")

    body = (await api.get("/rate")).text
    assert "Alle Medien bewertet" in body


@respx.mock
async def test_rating_removes_an_item_from_the_queue(api: httpx.AsyncClient) -> None:
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    _mock(library_fixture("remseck_checkouts_returned.html"))
    await api.post("/api/accounts/remseck/poll")

    returned = [loan for loan in (await api.get("/api/history")).json()["loans"] if loan["state"] == "returned"]
    await api.post(f"/api/media/{returned[0]['media_id']}/rating", data={"rating": "3"})

    assert "Alle Medien bewertet" in (await api.get("/rate")).text


@respx.mock
async def test_dismissing_stops_the_prompt_without_inventing_a_rating(api: httpx.AsyncClient) -> None:
    """ "Never ask again" must not show up later as a rating you never gave."""
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    _mock(library_fixture("remseck_checkouts_returned.html"))
    await api.post("/api/accounts/remseck/poll")

    returned = [loan for loan in (await api.get("/api/history")).json()["loans"] if loan["state"] == "returned"]
    media_id = returned[0]["media_id"]
    await api.post(f"/api/media/{media_id}/dismiss")

    assert "Alle Medien bewertet" in (await api.get("/rate")).text
    body = (await api.get(f"/media/{media_id}")).text
    assert "checked" not in body


async def _returned_media(api: httpx.AsyncClient) -> list[dict]:
    loans = (await api.get("/api/history")).json()["loans"]
    return [loan for loan in loans if loan["state"] == "returned"]


@respx.mock
async def test_skipping_leaves_the_rest_of_the_queue_in_front(api: httpx.AsyncClient) -> None:
    """Two returned works, one passed over: the other must be what comes back."""
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    _mock(library_fixture("remseck_checkouts_two_returned.html"))
    await api.post("/api/accounts/remseck/poll")

    returned = await _returned_media(api)
    assert len(returned) == 2
    skipped, other = returned[0], returned[1]

    body = (await api.get("/rate/next", params={"skip": str(skipped["media_id"])})).text
    assert other["title"] in body
    assert f'data-media-id="{skipped["media_id"]}"' not in body
    assert "erneut" not in body


@respx.mock
async def test_a_skipped_item_comes_back_when_it_is_all_that_is_left(api: httpx.AsyncClient) -> None:
    """Skipping is a requeue. With nothing unskipped remaining the queue must
    show a skipped card, not claim that everything was rated."""
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    _mock(library_fixture("remseck_checkouts_two_returned.html"))
    await api.post("/api/accounts/remseck/poll")

    returned = await _returned_media(api)
    skip = ",".join(str(loan["media_id"]) for loan in returned)

    body = (await api.get("/rate/next", params={"skip": skip})).text
    assert "Alle Medien bewertet" not in body
    assert "data-repeated" in body
    assert any(loan["title"] in body for loan in returned)
    assert "erneut" in body


@respx.mock
async def test_a_garbage_skip_list_is_no_skips(api: httpx.AsyncClient) -> None:
    """?skip is user-editable; junk must not 500 or empty the queue."""
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    _mock(library_fixture("remseck_checkouts_two_returned.html"))
    await api.post("/api/accounts/remseck/poll")

    body = (await api.get("/rate/next", params={"skip": "all,%%"})).text
    assert "card stack" in body
    assert "data-repeated" not in body


@respx.mock
async def test_dismissing_honours_the_skip_list(api: httpx.AsyncClient) -> None:
    """'Never ask again' answers the current card; the pass-overs must still
    be pass-overs in the card that follows."""
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    _mock(library_fixture("remseck_checkouts_two_returned.html"))
    await api.post("/api/accounts/remseck/poll")

    returned = await _returned_media(api)
    gone, passed = returned[0], returned[1]

    body = (await api.post(f"/api/media/{gone['media_id']}/dismiss", params={"skip": str(passed["media_id"])})).text
    assert gone["title"] not in body
    # Only the passed-over work is left, so it returns flagged as such.
    assert passed["title"] in body
    assert "data-repeated" in body


@respx.mock
async def test_rating_every_work_empties_the_queue(api: httpx.AsyncClient) -> None:
    """The 'alle bewertet' state means rated or dismissed — not skipped."""
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    _mock(library_fixture("remseck_checkouts_two_returned.html"))
    await api.post("/api/accounts/remseck/poll")

    returned = await _returned_media(api)
    skip = ",".join(str(loan["media_id"]) for loan in returned)
    assert "data-repeated" in (await api.get("/rate/next", params={"skip": skip})).text

    for loan in returned:
        await api.post(f"/api/media/{loan['media_id']}/rating", data={"rating": "4"})

    body = (await api.get("/rate/next", params={"skip": skip})).text
    assert "Alle Medien bewertet" in body
    assert "data-repeated" not in body


@respx.mock
async def test_the_rate_card_carries_a_note_field(api: httpx.AsyncClient) -> None:
    """Rating and noting are one visit: the card must offer the same note the
    media page edits, not a second throwaway box."""
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    _mock(library_fixture("remseck_checkouts_returned.html"))
    await api.post("/api/accounts/remseck/poll")

    returned = await _returned_media(api)
    body = (await api.get("/rate/next")).text
    assert f'hx-post="/api/media/{returned[0]["media_id"]}/notes"' in body
    assert 'name="review"' in body


@respx.mock
async def test_a_note_saved_from_the_rate_card_is_shown_again(api: httpx.AsyncClient) -> None:
    """A note without a rating must not answer the queue, and must come back
    prefilled on the card."""
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    _mock(library_fixture("remseck_checkouts_returned.html"))
    await api.post("/api/accounts/remseck/poll")

    returned = await _returned_media(api)
    media_id = returned[0]["media_id"]
    await api.post(f"/api/media/{media_id}/notes", data={"review": "Verschieben nach Band 2."})

    # Still unrated, so still the card we get.
    body = (await api.get("/rate/next")).text
    assert f'data-media-id="{media_id}"' in body
    assert "Verschieben nach Band 2." in body


@respx.mock
async def test_the_rate_card_shows_the_cover(api: httpx.AsyncClient) -> None:
    """Identifying a work at a glance is the cover's job; asking the operator
    to read the title of every returned book is not. The card asks for the
    uncompressed original, like the detail view's big cover."""
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    _mock(library_fixture("remseck_checkouts_returned.html"))
    await api.post("/api/accounts/remseck/poll")

    returned = await _returned_media(api)
    body = (await api.get("/rate/next")).text
    assert f'src="/media/{returned[0]["media_id"]}/cover/orig.webp' in body


@respx.mock
async def test_the_rate_card_offers_the_price_box(api: httpx.AsyncClient) -> None:
    """Price is the other thing you remember at the moment you rate: the card
    must offer the media page's own price form, not send you away."""
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    _mock(library_fixture("remseck_checkouts_returned.html"))
    await api.post("/api/accounts/remseck/poll")

    returned = await _returned_media(api)
    body = (await api.get("/rate/next")).text
    assert f'hx-post="/api/media/{returned[0]["media_id"]}/price"' in body
    assert 'name="price"' in body


@respx.mock
async def test_saving_a_price_from_the_card_does_not_answer_the_queue(api: httpx.AsyncClient) -> None:
    """The price form swaps itself in place: it must persist the figure,
    return the price fragment, and leave the card in front of you unrated."""
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    _mock(library_fixture("remseck_checkouts_returned.html"))
    await api.post("/api/accounts/remseck/poll")

    returned = await _returned_media(api)
    media_id = returned[0]["media_id"]
    saved = await api.post(
        f"/api/media/{media_id}/price",
        data={"price": "12,50", "fragment": "partials/price.html"},
    )
    assert saved.status_code == 200
    assert "12,50" in saved.text

    body = (await api.get("/rate/next")).text
    assert f'data-media-id="{media_id}"' in body


@respx.mock
async def test_a_coverless_work_still_gets_an_img(api: httpx.AsyncClient) -> None:
    """The cover route answers a stand-in for a work with nothing stored, so
    the card must not branch on it and leave a gap."""
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    _mock(library_fixture("remseck_checkouts_returned.html"))
    await api.post("/api/accounts/remseck/poll")

    returned = await _returned_media(api)
    body = (await api.get("/rate/next")).text
    assert 'alt="Cover von' in body
    assert f"/media/{returned[0]['media_id']}/cover/orig.webp" in body


def _de(days_ago: int) -> str:
    """Mirror filters.de_date_short against the UTC 'today' the view uses."""
    from datetime import datetime, timedelta

    now = datetime.now(UTC)
    d = now.date() - timedelta(days=days_ago)
    return d.strftime("%d.%m." if d.year == now.year else "%d.%m.%y")


@respx.mock
async def test_the_card_reports_the_union_of_a_split_chain(api: httpx.AsyncClient, settings) -> None:
    """The reconciler splits one possession into several rows when a poll misses
    the item; the card must answer "how long is this borrowed" across all of
    them, not off the row it was selected by."""
    _mock(library_fixture("remseck_checkouts.html"))
    seed_chain(settings.db_path, 50, "tiptoi Puzzle", [(57, 45), (45, 30), (30, 10), (10, 1), (1, None)])

    body = (await api.get("/rate/next")).text
    assert f"Seit {_de(57)} · 57 Tage ausgeliehen" in body


@respx.mock
async def test_the_card_sums_separate_episodes(api: httpx.AsyncClient, settings) -> None:
    _mock(library_fixture("remseck_checkouts.html"))
    await api.post("/api/accounts/remseck/poll")
    seed_chain(settings.db_path, 51, "Krabat", [(20, 15), (5, 1)])
    body = (await api.get("/rate/next")).text
    assert f"{_de(20)} \u2013 {_de(1)} · 9 Tage gesamt" in body
    assert "(2 Episoden)" in body


@respx.mock
async def test_the_backlog_window_comes_from_the_settings(api: httpx.AsyncClient, settings, db) -> None:
    """The 90-day horizon is a default, not a law: widening it from the
    settings table must let an older return back into the queue."""
    _mock(library_fixture("remseck_checkouts.html"))
    seed_chain(settings.db_path, 60, "Die unendliche Geschichte", [(120, 100)], "book")

    body = (await api.get("/rate/next")).text
    assert "Die unendliche Geschichte" not in body
    assert "Alle Medien bewertet" in body

    await queries.set_setting(db, "rating_backlog_days", "150")
    body = (await api.get("/rate/next")).text
    assert "Die unendliche Geschichte" in body


@respx.mock
async def test_the_window_is_configurable_from_the_config_file(api: httpx.AsyncClient, settings) -> None:
    """Same horizon without a DB row: a declared Settings field must feed the
    queue too, which is how NixOS declares it."""
    _mock(library_fixture("remseck_checkouts.html"))
    seed_chain(settings.db_path, 61, "Krabat", [(120, 100)], "book")
    settings.rating_backlog_days = 150

    body = (await api.get("/rate/next")).text
    assert "Krabat" in body


@respx.mock
async def test_the_class_filter_keeps_works_out_of_the_queue(api: httpx.AsyncClient, settings, db) -> None:
    """Which media classes the queue may ask about. Unchecked classes stay
    in the library of things never rated; a later check re-admits them.
    Only one card renders per request, so queue membership is proven by the
    remaining count, not by whether the name appears."""
    _mock(library_fixture("remseck_checkouts.html"))
    seed_chain(settings.db_path, 62, "Titeuf", [(9, 4)], "game")
    seed_chain(settings.db_path, 63, "Krabat", [(10, 5)], "book")

    body = (await api.get("/rate/next")).text
    assert "Titeuf" in body and 'data-remaining="2"' in body

    await queries.set_setting(db, "rating_media_classes", "book")
    body = (await api.get("/rate/next")).text
    assert "Krabat" in body and "Titeuf" not in body
    assert 'data-remaining="1"' in body  # Titeuf left the queue, not just the card

    await queries.set_setting(db, "rating_media_classes", "book,game")
    assert 'data-remaining="2"' in (await api.get("/rate/next")).text

    # An empty override means no filter at all, not "nothing qualifies".
    await queries.set_setting(db, "rating_media_classes", "")
    assert 'data-remaining="2"' in (await api.get("/rate/next")).text


@respx.mock
async def test_a_junk_window_override_falls_back_to_the_declared_one(api: httpx.AsyncClient, settings, db) -> None:
    """A hand-edited row must not 500 the queue or silently widen it."""
    _mock(library_fixture("remseck_checkouts.html"))
    seed_chain(settings.db_path, 64, "Krabat", [(120, 100)], "book")
    await queries.set_setting(db, "rating_backlog_days", "abc")

    body = (await api.get("/rate/next")).text
    assert "Krabat" not in body
