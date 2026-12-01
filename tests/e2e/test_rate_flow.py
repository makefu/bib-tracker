"""The rate page drives itself: rating advances, skipping requeues.

The queue lives in Alpine and htmx, so only a browser can prove it: an ASGI
client would fetch the same card forever and never notice that the widget was
supposed to move on. Each test gets its own server so the queue always starts
with two unrated works.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from playwright.sync_api import Locator, Page

pytestmark = pytest.mark.e2e

FIRST = "Tschick"
SECOND = "Krabat"


def _seed_rate_db(path: Path) -> None:
    """Two returned, unrated works — recent enough for the 90-day queue.

    The shared history seed is useless here: its returns are from 2026-01/02
    and the queue only asks about recent returns, so this module seeds its own
    file with dates relative to today.
    """
    from bib_tracker.db.connection import connect
    from bib_tracker.db.migrator import migrate

    conn = connect(path)
    migrate(conn)
    conn.close()

    recent = (date.today() - timedelta(days=2)).isoformat()
    lent = (date.today() - timedelta(days=16)).isoformat()
    conn = sqlite3.connect(path)
    conn.executescript(
        f"""
        INSERT INTO accounts (id, name, library_type, username, base_url)
            VALUES (1, 'test', 'koha', '4242', 'http://opac.invalid');
        INSERT INTO poll_runs (id, account_id, trigger, status, started_at, reconciled)
            VALUES (1, 1, 'manual', 'success', '{recent} 00:00:00', 1);

        INSERT INTO media (id, media_key, media_class, title, author, first_seen_at, last_seen_at) VALUES
            (1, 'm1', 'book', '{FIRST}', 'Herrndorf', '{lent}', '{recent}'),
            (2, 'm2', 'book', '{SECOND}', 'Preußler', '{lent}', '{recent}');

        INSERT INTO copies (id, account_id, copy_key, media_id, library_type,
                            first_seen_at, last_seen_at) VALUES
            (1, 1, 'c1', 1, 'koha', '{lent}', '{recent}'),
            (2, 1, 'c2', 2, 'koha', '{lent}', '{recent}');

        INSERT INTO loans (loan_key, account_id, copy_id, media_id, state,
                           lend_date, lend_date_source, return_date,
                           first_seen_run_id, last_seen_run_id, closing_run_id,
                           first_seen_at, last_seen_at, first_due_date, last_due_date,
                           times_renewed, derived_at) VALUES
            ('l1@1', 1, 1, 1, 'returned', '{lent}', 'exact', '{recent}',
             1, 1, 1, '{lent}', '{recent}', '{recent}', '{recent}', 0, '{recent}'),
            ('l2@1', 1, 2, 2, 'returned', '{lent}', 'exact', '{recent}',
             1, 1, 1, '{lent}', '{recent}', '{recent}', '{recent}', 0, '{recent}');
        """
    )
    conn.commit()
    conn.close()


@pytest.fixture
def rate_server(tmp_path: Path, serve) -> Iterator[str]:
    """A server per test: the queue has to start with both works unrated."""
    db_file = tmp_path / "rate.db"
    _seed_rate_db(db_file)
    yield from serve(db_file)


def card(page: Page) -> Locator:
    return page.locator("#rate-card .card")


def title_of(page: Page) -> str:
    return card(page).locator("h2 a").inner_text()


def _watch_transitions(page: Page) -> None:
    """Count the view transitions htmx starts, so the switch animation is
    asserted rather than assumed — a plain swap passes every other check."""
    page.add_init_script(
        """
        window.__vt = 0;
        const original = document.startViewTransition?.bind(document);
        document.startViewTransition = (cb) => { window.__vt += 1; return original ? original(cb) : undefined; };
        """
    )


def test_rating_a_card_loads_the_next_one_with_a_transition(rate_server: str, page: Page) -> None:
    _watch_transitions(page)
    page.goto(f"{rate_server}/rate")
    first = title_of(page)
    assert first in (FIRST, SECOND)

    page.keyboard.press("4")  # the number-key shortcut rates four stars

    page.wait_for_function(
        """(first) => {
            const a = document.querySelector('#rate-card .card h2 a');
            return a && a.textContent.trim() !== first;
        }""",
        arg=first,
    )
    assert title_of(page) in (FIRST, SECOND) and title_of(page) != first
    assert page.evaluate("window.__vt") > 0, "the card swap did not run in a view transition"


def test_the_advance_follows_a_persisted_rating(rate_server: str, page: Page) -> None:
    """Not a UI-side illusion: the rating must be saved before the card moves."""
    page.goto(f"{rate_server}/rate")
    first = title_of(page)
    media_id = 1 if first == FIRST else 2

    page.keyboard.press("5")
    page.wait_for_function(
        """(first) => {
            const a = document.querySelector('#rate-card .card h2 a');
            return a && a.textContent.trim() !== first;
        }""",
        arg=first,
    )

    page.goto(f"{rate_server}/media/{media_id}")
    assert page.locator(".rating .star.is-on").count() == 5


def test_rating_everything_shows_the_done_state(rate_server: str, page: Page) -> None:
    page.goto(f"{rate_server}/rate")
    for _ in range(2):
        page.keyboard.press("3")
        page.wait_for_timeout(400)
    done = page.locator("#rate-card .card.empty strong", has_text="Alle Medien bewertet")
    done.wait_for()
    # The queue is empty, not merely skipped over: nothing is flagged as back.
    assert page.locator("#rate-card [data-repeated]").count() == 0


def test_skipping_requeues_the_item(rate_server: str, page: Page) -> None:
    """Skip is a pass-over, not an answer: both works stay in the queue."""
    page.goto(f"{rate_server}/rate")
    first = title_of(page)
    assert first in (FIRST, SECOND)

    page.keyboard.press("n")
    page.wait_for_function(
        """(first) => {
            const a = document.querySelector('#rate-card .card h2 a');
            return a && a.textContent.trim() !== first;
        }""",
        arg=first,
    )
    second = title_of(page)
    assert second != first
    assert card(page).locator('[data-tone="warn"]', has_text="erneut").count() == 0

    # Skipping the last unskipped work must not claim the queue is done.
    page.keyboard.press("n")
    card(page).locator("h2 a", has_text=first).wait_for()
    assert card(page).locator('[data-tone="warn"]', has_text="erneut").count() == 1

    # A repeated card skipped again starts a fresh pass, so N does not stick.
    page.keyboard.press("n")
    page.wait_for_function(
        """(first) => {
            const a = document.querySelector('#rate-card .card h2 a');
            return a && a.textContent.trim() !== first;
        }""",
        arg=first,
    )
    assert title_of(page) in (FIRST, SECOND)


def test_keyboard_shortcuts_do_not_double_advance(rate_server: str, page: Page) -> None:
    """Mashing 1-5 during a flight must not race two card swaps."""
    page.goto(f"{rate_server}/rate")
    first = title_of(page)
    page.keyboard.press("4")
    page.keyboard.press("4")
    page.keyboard.press("n")

    page.wait_for_function(
        """(first) => {
            const a = document.querySelector('#rate-card .card h2 a');
            return a && a.textContent.trim() !== first;
        }""",
        arg=first,
    )
    page.wait_for_timeout(400)
    # Exactly one card is on screen, and the unrated one is still reachable.
    assert page.locator("#rate-card .card").count() == 1


def test_a_note_saved_from_the_card_does_not_advance_it(rate_server: str, page: Page) -> None:
    """The note box lives inside the queue component and autosaves through
    htmx. Its swap must not be mistaken for an answer — the card may only
    move on a rating — and the text must survive a reload."""
    page.goto(f"{rate_server}/rate")
    first = title_of(page)
    media_id = 1 if first == FIRST else 2

    note = card(page).locator(f"textarea#review-{media_id}")
    note.click()
    with page.expect_response(lambda r: f"/api/media/{media_id}/notes" in r.url and r.status == 200):
        page.keyboard.type("Als Hörbuch besser.", delay=10)

    # The autosave swapped the notes form, not the card.
    assert title_of(page) == first

    page.reload()
    assert title_of(page) == first  # a note is not a rating: still queued
    assert card(page).locator("textarea").input_value() == "Als Hörbuch besser."


def test_the_card_shows_the_cover(rate_server: str, page: Page) -> None:
    """The cover is how you recognise a book at a glance; a card without it
    makes the operator read every title."""
    page.goto(f"{rate_server}/rate")
    first = title_of(page)
    media_id = 1 if first == FIRST else 2

    cover = card(page).locator("img.cover")
    cover.wait_for()
    assert cover.get_attribute("src").startswith(f"/media/{media_id}/cover/orig.webp")
    assert first in cover.get_attribute("alt")
    # A stand-in is served for a work with nothing stored, so the image must
    # actually load rather than sit broken.
    assert page.evaluate(
        """() => {
            const img = document.querySelector('#rate-card .card img.cover');
            return img.complete && img.naturalWidth > 0;
        }"""
    )


def test_the_cover_is_capped_at_the_height_of_the_text(rate_server: str, page: Page) -> None:
    """Big screens get the detail-view grid, but the cover must never make the
    card taller than the words beside it — the queue is one screenful."""
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(f"{rate_server}/rate")

    geometry = page.evaluate(
        """() => {
            const card = document.querySelector('#rate-card .card');
            const img = card.querySelector('img.cover');
            const text = card.querySelector('.rate-card__detail > :last-child');
            const title = card.querySelector('h2');
            const grid = getComputedStyle(card.querySelector('.rate-card__detail'));
            return {
                img: img.getBoundingClientRect().toJSON(),
                text: text.getBoundingClientRect().toJSON(),
                title: title.getBoundingClientRect().toJSON(),
                columns: grid.gridTemplateColumns,
            };
        }"""
    )
    img, text, title = geometry["img"], geometry["text"], geometry["title"]
    assert img["x"] < title["x"], "cover and title are not side by side"
    assert img["height"] <= text["height"] + 1, "the cover is taller than the text column"
    assert img["width"] <= 200 + 1
    assert geometry["columns"].split()[0] == "200px"


def test_the_cover_stacks_on_a_phone(rate_server: str, page: Page) -> None:
    """Small screens keep the shipped layout: a narrow left column, cover
    sized by its own width rather than stretched to the text."""
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{rate_server}/rate")

    geometry = page.evaluate(
        """() => {
            const card = document.querySelector('#rate-card .card');
            const img = card.querySelector('img.cover');
            const title = card.querySelector('h2');
            return {
                img: img.getBoundingClientRect().toJSON(),
                title: title.getBoundingClientRect().toJSON(),
            };
        }"""
    )
    img, title = geometry["img"], geometry["title"]
    assert img["x"] < title["x"], "the cover no longer sits in the left column"
    assert img["width"] <= 100 + 1


def test_typing_a_price_does_not_rate_or_advance(rate_server: str, page: Page) -> None:
    """The number keys rate the card; the price box is a text input you type
    figures into. The two must not interfere, and saving a price is not an
    answer to the queue."""
    page.goto(f"{rate_server}/rate")
    first = title_of(page)
    media_id = 1 if first == FIRST else 2

    price = card(page).locator(f"input#price-{media_id}")
    price.click()
    page.keyboard.type("15", delay=20)
    assert title_of(page) == first, "typing in the price box advanced the queue"
    assert card(page).locator(".rating input:checked").count() == 0, "typing rated the work"

    with page.expect_response(lambda r: f"/api/media/{media_id}/price" in r.url and r.status == 200):
        card(page).locator("#price button[type=submit]").click()

    assert title_of(page) == first
    assert card(page).locator(f"input#price-{media_id}").input_value() == "15,00"
    page.reload()
    assert title_of(page) == first, "a price must not answer the queue"


def test_skipped_items_do_not_come_back_after_a_reload(rate_server: str, page: Page) -> None:
    """The pass-overs belong to this sitting, not to the page load: refreshing
    must not hand back the book that was just skipped."""
    page.goto(f"{rate_server}/rate")
    first = title_of(page)

    page.keyboard.press("n")
    page.wait_for_function(
        """(first) => {
            const a = document.querySelector('#rate-card .card h2 a');
            return a && a.textContent.trim() !== first;
        }""",
        arg=first,
    )
    assert title_of(page) != first

    page.reload()
    # The server still opens on the skipped title (it knows nothing of the
    # list), so the component has to move on its own before it is seen.
    page.wait_for_function(
        """(first) => {
            const a = document.querySelector('#rate-card .card h2 a');
            return a && a.textContent.trim() !== first;
        }""",
        arg=first,
    )
    assert title_of(page) != first
