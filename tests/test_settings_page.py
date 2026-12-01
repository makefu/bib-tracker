"""The /settings card for automatic renewal and notifications.

The card is an HTMX fragment: the POST endpoints answer with exactly the card
markup, validation errors prevent every write (a half-saved form would leave
the operator believing a schedule took effect that did not), and saving must
re-register the scheduler jobs at once rather than at the next restart.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from bib_tracker.db import queries

from .test_notifications import FakeApprise

CARD = 'id="auto-renew-card"'


@pytest.fixture
async def wired(settings):
    """Client plus the app behind it, for scheduler/state assertions."""
    from asgi_lifespan import LifespanManager

    from bib_tracker.app import create_app

    app = create_app(settings)
    async with LifespanManager(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield SimpleNamespace(app=app, client=client)


async def test_the_settings_page_carries_the_auto_renew_card(wired) -> None:
    body = (await wired.client.get("/settings")).text
    assert CARD in body
    assert "Automatik" in body


async def test_saving_an_override_sticks_and_reregisters_the_jobs(wired, db) -> None:
    response = await wired.client.post(
        "/api/settings",
        data={"auto_renew_enabled": "1", "auto_renew_time": "07:15", "renew_threshold_days": "5"},
    )
    assert response.status_code == 200
    assert CARD in response.text

    assert await queries.get_setting(db, "auto_renew_enabled") == "1"
    assert await queries.get_setting(db, "auto_renew_time") == "07:15"
    assert await queries.get_setting(db, "renew_threshold_days") == "5"

    # refresh() ran as part of the save: the job exists without a restart.
    jobs = {job.id for job in wired.app.state.scheduler.get_jobs()}
    assert "auto-renew" in jobs


async def test_an_unchecked_checkbox_means_off(wired, db) -> None:
    """The form posts the checkbox only when checked; absence is an explicit 0."""
    await queries.set_setting(db, "auto_renew_enabled", "1")
    response = await wired.client.post("/api/settings", data={"auto_renew_time": "09:00"})
    assert CARD in response.text
    assert await queries.get_setting(db, "auto_renew_enabled") == "0"


async def test_a_bad_time_saves_nothing_and_names_the_field(wired, db) -> None:
    """Atomic: the valid threshold must not be stored next to a rejected time."""
    response = await wired.client.post(
        "/api/settings",
        data={"renew_threshold_days": "7", "auto_renew_time": "25:99"},
    )
    assert response.status_code == 200
    assert "Nicht gespeichert" in response.text
    assert "auto_renew_time" in response.text
    assert await queries.get_setting(db, "renew_threshold_days") is None
    assert "auto-renew" not in {job.id for job in wired.app.state.scheduler.get_jobs()}


async def test_an_out_of_range_threshold_is_refused(wired, db) -> None:
    response = await wired.client.post("/api/settings", data={"notify_due_days": "900"})
    assert "900" in response.text and "außerhalb" in response.text
    assert await queries.get_setting(db, "notify_due_days") is None


async def test_the_test_button_sends_and_records(wired, settings, monkeypatch, db) -> None:
    fake = FakeApprise()
    monkeypatch.setattr("bib_tracker.notifications._default_apprise", lambda: fake)
    settings.apprise_url = "jsons://notify.test/x"

    response = await wired.client.post("/api/notify/test")
    assert "Testnachricht gesendet." in response.text
    assert fake.urls == ["jsons://notify.test/x"]
    assert fake.sent[0]["title"] == "bib-tracker: Test"

    row = await db.fetch_one("SELECT kind, outcome FROM notifications WHERE kind = 'test'")
    assert dict(row) == {"kind": "test", "outcome": "sent"}


async def test_an_unconfigured_channel_is_reported_as_such(wired) -> None:
    """Not a send failure: the operator has not set a URL at all, so nothing
    must even reach apprise."""
    assert wired.app.state.notifier.configured is False
    response = await wired.client.post("/api/notify/test")
    assert "Kein Benachrichtigungs-Kanal konfiguriert." in response.text


async def test_the_settings_page_carries_the_rating_card(wired) -> None:
    body = (await wired.client.get("/settings")).text
    assert 'id="rating-card"' in body
    assert "Bewertung" in body
    # The known classes appear as chips the operator can tick.
    assert 'name="rating_media_classes"' in body
    assert "Hörbuch" in body


async def test_saving_the_rating_form_sticks(wired, db) -> None:
    response = await wired.client.post(
        "/api/settings/rating",
        data={"_form": "rating", "rating_backlog_days": "150", "rating_media_classes": "book,audiobook"},
    )
    assert response.status_code == 200
    assert 'id="rating-card"' in response.text
    assert await queries.get_setting(db, "rating_backlog_days") == "150"
    assert await queries.get_setting(db, "rating_media_classes") == "book,audiobook"


async def test_an_empty_class_selection_means_no_filter(wired, db) -> None:
    """No checkbox ticked is not "rate nothing": the override is cleared, so
    the queue admits every class again."""
    await queries.set_setting(db, "rating_media_classes", "book")
    response = await wired.client.post(
        "/api/settings/rating", data={"_form": "rating", "rating_media_classes": "", "rating_backlog_days": "90"}
    )
    assert response.status_code == 200
    assert await queries.get_setting(db, "rating_media_classes") is None


async def test_an_unknown_class_is_refused_and_nothing_is_stored(wired, db) -> None:
    """Atomic like the schedule fields: a typo in a chip must not save the
    valid window beside it."""
    response = await wired.client.post(
        "/api/settings/rating",
        data={"_form": "rating", "rating_backlog_days": "120", "rating_media_classes": "book,zeitschrift"},
    )
    assert "zeitschrift" in response.text
    assert "außerhalb" not in response.text
    assert await queries.get_setting(db, "rating_backlog_days") is None
    assert await queries.get_setting(db, "rating_media_classes") is None


async def test_an_out_of_range_backlog_is_refused(wired, db) -> None:
    response = await wired.client.post("/api/settings/rating", data={"_form": "rating", "rating_backlog_days": "5000"})
    assert "5000" in response.text and "außerhalb" in response.text
    assert await queries.get_setting(db, "rating_backlog_days") is None


async def test_the_chips_reflect_the_stored_override(wired, db) -> None:
    await queries.set_setting(db, "rating_media_classes", "book,magazine")
    body = (await wired.client.get("/settings")).text
    assert 'name="rating_media_classes" value="book" checked' in body
    assert 'name="rating_media_classes" value="magazine" checked' in body
    assert 'name="rating_media_classes" value="game"' in body
    assert 'value="game" checked' not in body
