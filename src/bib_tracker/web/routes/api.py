"""JSON API.

The web interface reads the same endpoints as HTMX fragments; for now they are
JSON only, which is what the VM test asserts against.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from ...config import Settings
from ...db import queries
from ...db.connection import Database
from ...library.media_class import MediaClass
from ...library.reconcile import apply_overrides
from ...maintenance import KIND_LABELS, MaintenanceBusy, MaintenanceRunner
from ...metadata import PROVIDER_FACTORIES, identify
from ...metadata.base import ProviderConfig
from ...metadata.http import CachedClient
from ...metadata.shops import ShopBlocked
from ...notifications import Notifier
from ...services import PollInProgressError, PollService, RenewalService
from ..filters import MEDIA_CLASS_LABELS, provider_label
from ..render import render, render_fragment

_LOGGER = logging.getLogger(__name__)

router = APIRouter(prefix="/api")


def _db(request: Request) -> Database:
    db: Database = request.app.state.db
    return db


def _service(request: Request) -> PollService:
    service: PollService | None = getattr(request.app.state, "poll_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Polling is not configured")
    return service


@router.get("/loans")
async def list_loans(request: Request) -> JSONResponse:
    """Everything currently on loan, from the most recent usable poll."""
    db = _db(request)
    accounts = await db.fetch_all("SELECT id, name FROM accounts WHERE removed_at IS NULL ORDER BY name")

    loans: list[dict[str, Any]] = []
    for account in accounts:
        for item in await queries.latest_snapshot(db, account["id"]):
            loans.append(
                {
                    "account": account["name"],
                    "copy_key": item["copy_key"],
                    "title": item["title"],
                    "author": item["author"],
                    "media_type": item["media_type"],
                    "call_number": item["call_number"],
                    "branch": item["branch"],
                    "due_date": item["due_date"],
                    "times_renewed": item["times_renewed"],
                    "max_renewals": item["max_renewals"],
                    "can_be_renewed": bool(item["can_be_renewed"]),
                    "isbn": item["isbn"],
                    "detail_url": item["detail_url"],
                }
            )

    return JSONResponse({"open_loans": len(loans), "loans": loans})


@router.get("/history")
async def history(request: Request, limit: int = 100, state: str | None = None) -> JSONResponse:
    """Everything ever borrowed, current and returned.

    Dates come with their source and bounds so a caller can tell an observed
    date from an inferred one rather than presenting a guess as a fact.
    """
    db = _db(request)
    where = ""
    params: list[Any] = []
    if state in {"open", "returned"}:
        where = "WHERE l.state = ?"
        params.append(state)

    rows = await db.fetch_all(
        f"""
        SELECT
            l.loan_key, l.state, a.name AS account, m.id AS media_id, m.title, m.author,
            m.media_class,
            c.branch, c.call_number,
            COALESCE(o.lend_date, l.lend_date) AS lend_date,
            CASE WHEN o.lend_date IS NOT NULL THEN 'manual' ELSE l.lend_date_source END AS lend_date_source,
            l.lend_date_earliest, l.lend_date_latest,
            COALESCE(o.return_date, l.return_date) AS return_date,
            CASE WHEN o.return_date IS NOT NULL THEN 'manual' ELSE l.return_date_source END
                AS return_date_source,
            l.return_date_earliest, l.return_date_latest,
            l.first_due_date, l.last_due_date, l.times_renewed, l.max_renewals,
            l.was_overdue, l.max_overdue_days, l.duration_days, l.duration_uncertainty_days
        FROM loans l
        JOIN media m ON m.id = l.media_id
        JOIN copies c ON c.id = l.copy_id
        JOIN accounts a ON a.id = l.account_id
        LEFT JOIN loan_overrides o ON o.loan_key = l.loan_key
        {where}
        ORDER BY lend_date DESC, l.id DESC
        LIMIT ?
        """,
        [*params, limit],
    )

    loans = [dict(row) for row in rows]
    for item in loans:
        item["was_overdue"] = bool(item["was_overdue"])
    return JSONResponse({"count": len(loans), "loans": loans})


@router.post("/loans/{loan_key}/override")
async def override_loan(request: Request, loan_key: str) -> JSONResponse:
    """Correct an inferred date by hand.

    Stored outside the derived history so it survives a rebuild.
    """
    db = _db(request)
    payload = await request.json()

    row = await db.fetch_one("SELECT 1 FROM loans WHERE loan_key = ?", (loan_key,))
    if row is None:
        raise HTTPException(status_code=404, detail=f"No loan {loan_key!r}")

    async with db.write() as w:
        await w.execute(
            """
            INSERT INTO loan_overrides (loan_key, lend_date, return_date, state, note)
            VALUES (:loan_key, :lend_date, :return_date, :state, :note)
            ON CONFLICT (loan_key) DO UPDATE SET
                lend_date = excluded.lend_date, return_date = excluded.return_date,
                state = excluded.state, note = excluded.note
            """,
            {
                "loan_key": loan_key,
                "lend_date": payload.get("lend_date"),
                "return_date": payload.get("return_date"),
                "state": payload.get("state"),
                "note": payload.get("note"),
            },
        )

    async with db.write() as w:
        await apply_overrides(w)

    return JSONResponse({"loan_key": loan_key, "status": "corrected"})


@router.get("/runs/latest")
async def latest_run(request: Request, account: str | None = None) -> JSONResponse:
    db = _db(request)
    account_id = None
    if account is not None:
        row = await queries.get_account(db, account)
        if row is None:
            raise HTTPException(status_code=404, detail=f"Unknown account {account!r}")
        account_id = row.id

    run = await queries.latest_run(db, account_id)
    if run is None:
        raise HTTPException(status_code=404, detail="No poll has run yet")
    return JSONResponse(run)


@router.get("/runs/{run_id}")
async def get_run(request: Request, run_id: int) -> JSONResponse:
    run = await queries.get_run(_db(request), run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"No run {run_id}")
    return JSONResponse(run)


@router.post("/accounts/{name}/poll")
async def poll_account(request: Request, name: str) -> JSONResponse:
    service = _service(request)
    try:
        run_id = await service.poll(name, trigger="manual")
    except PollInProgressError as err:
        raise HTTPException(status_code=409, detail=str(err)) from err
    except KeyError as err:
        raise HTTPException(status_code=404, detail=f"Unknown account {name!r}") from err
    return JSONResponse({"run_id": run_id}, status_code=202)


@router.post("/poll")
async def poll_all(request: Request) -> JSONResponse:
    service = _service(request)
    return JSONResponse({"runs": await service.poll_all(trigger="manual")}, status_code=202)


@router.post("/media/{media_id}/rating", response_class=HTMLResponse)
async def rate_media(request: Request, media_id: int) -> HTMLResponse:
    """Set or clear your own rating. Returns the widget, for an HTMX swap."""
    db = _db(request)
    form = await request.form()
    raw = form.get("rating")
    try:
        value = int(str(raw))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="rating must be a number") from None
    if value and not 1 <= value <= 5:
        raise HTTPException(status_code=400, detail="rating must be between 1 and 5")

    media = await db.fetch_one("SELECT id, title FROM media WHERE id = ?", (media_id,))
    if media is None:
        raise HTTPException(status_code=404, detail=f"No media {media_id}")

    async with db.write() as w:
        if value == 0:
            await w.execute(
                "UPDATE ratings SET rating = NULL, updated_at = datetime('now') WHERE media_id = ?",
                (media_id,),
            )
        else:
            await w.execute(
                """
                INSERT INTO ratings (media_id, rating) VALUES (?, ?)
                ON CONFLICT (media_id) DO UPDATE SET
                    rating = excluded.rating, updated_at = datetime('now')
                """,
                (media_id, value),
            )

    # A history row can show the same work twice; the uid round-trips through
    # the form so the swapped-back radios keep row-unique ids.
    uid = str((await request.form()).get("uid", "") or "")
    context = {"media": {"id": media_id, "title": media["title"], "rating": value or None}, "uid": uid}
    return render(request, "partials/rating.html", "partials/rating.html", context)


@router.post("/media/{media_id}/notes", response_class=HTMLResponse)
async def set_notes(request: Request, media_id: int) -> HTMLResponse:
    db = _db(request)
    form = await request.form()
    review = str(form.get("review") or "").strip() or None

    async with db.write() as w:
        await w.execute(
            """
            INSERT INTO ratings (media_id, review) VALUES (?, ?)
            ON CONFLICT (media_id) DO UPDATE SET
                review = excluded.review, updated_at = datetime('now')
            """,
            (media_id, review),
        )

    return render(request, "partials/notes.html", "partials/notes.html", {"media": {"id": media_id, "review": review}})


@router.post("/media/{media_id}/dismiss", response_class=HTMLResponse)
async def dismiss_media(request: Request, media_id: int, skip: str | None = None) -> HTMLResponse:
    """Stop asking about this one, and show the next card.

    The skip list round-trips so the card that follows respects this
    session's pass-overs; the dismissed work itself needs no exclusion,
    `dismissed_at` removes it from the queue server-side.
    """
    db = _db(request)
    async with db.write() as w:
        await w.execute(
            """
            INSERT INTO ratings (media_id, dismissed_at) VALUES (?, datetime('now'))
            ON CONFLICT (media_id) DO UPDATE SET dismissed_at = datetime('now')
            """,
            (media_id,),
        )

    from .pages import _rate_card_context, _skip_set, _unrated

    media, remaining, repeated = await _unrated(db, request.app.state.settings, _skip_set(skip))
    context = await _rate_card_context(request, media, remaining, repeated)
    return render(
        request,
        "partials/rate_card.html",
        "partials/rate_card.html",
        context,
    )


@router.post("/media/{media_id}/price", response_class=HTMLResponse)
async def set_price(request: Request, media_id: int) -> HTMLResponse:
    """Enter a price by hand. Always beats anything a provider reported.

    An empty field or a zero is not a price of zero: it unsets the manual
    entry, so the next-best figure a provider reported shows again.
    """
    from ...metadata.pricing import Price, PriceBasis, clear_price, parse_price_cents, store_price

    db = _db(request)
    form = await request.form()
    try:
        cents = parse_price_cents(str(form.get("price") or ""))
    except ValueError:
        raise HTTPException(status_code=400, detail="price must be a number") from None
    if cents is not None and cents < 0:
        raise HTTPException(status_code=400, detail="price must not be negative")

    media = await db.fetch_one("SELECT id, media_class FROM media WHERE id = ?", (media_id,))
    if media is None:
        raise HTTPException(status_code=404, detail=f"No media {media_id}")

    if cents is None:
        await clear_price(db, request.app.state.settings, media_id)
    else:
        await store_price(db, media_id, Price(cents, PriceBasis.MANUAL), source="manual", note="von Hand")

    updated = await db.fetch_one(
        "SELECT id, media_class, effective_price_cents, price_basis, price_provider FROM media WHERE id = ?",
        (media_id,),
    )
    if updated is None:  # pragma: no cover - the row was there a moment ago
        raise HTTPException(status_code=404, detail=f"No media {media_id}")
    # The caller says which fragment it wants swapped back; form input must
    # never pick the template, so the choice is clamped to these two.
    fragment = str(form.get("fragment") or "partials/price.html")
    if fragment not in ("partials/price.html", "partials/price_cell.html"):
        fragment = "partials/price.html"
    from .pages import _price_context

    context = {"media": dict(updated)} | await _price_context(db, request, media_id, str(updated["price_basis"]))
    return render(request, fragment, fragment, context)


def _renewals(request: Request) -> RenewalService:
    db = _db(request)
    return RenewalService(db, request.app.state.settings, _service(request))


@router.post("/loans/{loan_key}/renew", response_class=HTMLResponse)
async def renew_loan(request: Request, loan_key: str) -> HTMLResponse:
    """Renew one loan, from the row menu."""
    try:
        outcome = await _renewals(request).renew_loan(loan_key)
    except KeyError as err:
        raise HTTPException(status_code=404, detail=str(err)) from err

    return await _renew_fragment(request, [outcome])


@router.post("/accounts/{name}/renew-due", response_class=HTMLResponse)
async def renew_due(request: Request, name: str, days: int | None = None) -> HTMLResponse:
    """Renew everything falling due soon, then show what happened per item.

    Never a bare "done": a library can refuse an individual renewal, and the
    only useful answer says which ones it refused.
    """
    try:
        outcomes = await _renewals(request).renew_due(name, days)
    except KeyError as err:
        raise HTTPException(status_code=404, detail=str(err)) from err

    return await _renew_fragment(request, outcomes)


async def _renew_fragment(request: Request, outcomes: list[Any]) -> HTMLResponse:
    return render(request, "partials/renew_outcome.html", "partials/renew_outcome.html", {"renewals": outcomes})


@router.get("/stats")
async def stats_json(request: Request) -> JSONResponse:
    """Statistics as JSON. Money always carries its basis, never a bare total."""
    from ... import stats as stats_module

    db = _db(request)
    data = await stats_module.overview(db, request.app.state.settings)
    durations = data["durations"]
    return JSONResponse(
        {
            "money_saved": data["money"],
            "durations": {
                "median_days": durations.median_days,
                "mean_days": durations.mean_days,
                "p25_days": durations.p25_days,
                "p75_days": durations.p75_days,
                "counted": durations.counted,
                "excluded_unknown_start": durations.excluded,
                "by_class": durations.by_class,
            },
            "media_mix": data["media_mix"],
            "renewals": data["renewals"],
            "overdue": data["overdue"],
            "quality": data["quality"],
        }
    )


@router.get("/accounts")
async def list_accounts(request: Request) -> JSONResponse:
    rows = await _db(request).fetch_all(
        "SELECT name, library_type, username, enabled, last_success_at, removed_at FROM accounts ORDER BY name"
    )
    return JSONResponse({"accounts": [dict(row) for row in rows]})


def _maintenance(request: Request) -> MaintenanceRunner:
    runner: MaintenanceRunner | None = getattr(request.app.state, "maintenance", None)
    if runner is None:
        raise HTTPException(status_code=503, detail="Maintenance is not available")
    return runner


def _status_dict(app: Any) -> dict[str, Any]:
    runner = getattr(app.state, "maintenance", None)
    if runner is None:
        return {"running": False, "kind": "", "label": "", "total": 0, "done": 0, "error": None, "detail": {}}
    status = runner.status()
    return {
        "running": status.running,
        "kind": status.kind,
        "label": status.label,
        "total": status.total,
        "done": status.done,
        "started_at": status.started_at,
        "finished_at": status.finished_at,
        "error": status.error,
        "detail": status.detail,
    }


@router.get("/maintenance/status")
async def maintenance_status(request: Request) -> JSONResponse:
    return JSONResponse(_status_dict(request.app))


@router.post("/maintenance/{kind}", response_class=HTMLResponse)
async def maintenance_start(request: Request, kind: str) -> HTMLResponse:
    """Start a maintenance task; the response is the card, which polls itself."""
    runner = _maintenance(request)
    if kind not in KIND_LABELS:
        raise HTTPException(status_code=404, detail=f"Unknown maintenance task {kind!r}")
    form = await request.form()
    fresh = str(form.get("fresh") or "") in ("1", "on", "true")
    clear_cache = str(form.get("clear_cache") or "") in ("1", "on", "true")
    scope = str(form.get("scope") or ("missing" if fresh else "all"))
    if scope not in ("all", "missing"):
        scope = "all"
    try:
        runner.start(kind, fresh=fresh, scope=scope, clear_cache=clear_cache)
    except MaintenanceBusy:
        raise HTTPException(status_code=409, detail="Already running") from None
    except RuntimeError as err:
        raise HTTPException(status_code=503, detail=str(err)) from None
    return _maintenance_card(request)


def _maintenance_card(request: Request) -> HTMLResponse:
    settings: Settings = request.app.state.settings
    context = {
        "maintenance": _status_dict(request.app),
        "price_providers": _providers_state(settings, settings.price_providers),
        "cover_providers": _providers_state(settings, settings.image_providers),
        "metadata_enabled": settings.metadata_enabled,
    }
    return render(request, "partials/maintenance_card.html", "partials/maintenance_card.html", context)


def _providers_state(settings: Settings, names: list[str]) -> list[dict[str, Any]]:
    """Every configured provider with why it can or cannot answer.

    Built from the config directly rather than the worker's instances, so the
    settings page renders identically with enrichment disabled; `available()`
    only reads the config anyway.
    """
    out: list[dict[str, Any]] = []
    for name in names:
        if name == "library":
            out.append({"name": name, "available": True, "reason": None})
            continue
        factory = PROVIDER_FACTORIES.get(name)
        if factory is None:
            out.append({"name": name, "available": False, "reason": "unbekannter Anbieter"})
            continue
        provider = factory(
            ProviderConfig(
                name=name,
                base_url=settings.metadata_base_urls.get(name),
                api_key=settings.provider_api_key(name),
                cookie=settings.provider_cookie(name),
                rate_limit_per_minute=settings.provider_rate_limit(name),
            ),
            None,
        )
        usable = provider.available()
        reason = None if usable else ("braucht Zugangsdaten" if provider.requires_credentials else "deaktiviert")
        out.append({"name": name, "available": usable, "reason": reason})
    return out


@router.get("/maintenance/card")
async def maintenance_card(request: Request) -> HTMLResponse:
    return _maintenance_card(request)


#: -- automatic renewal and notifications ------------------------------------


def _scheduler(request: Request) -> Any:
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is None:
        raise HTTPException(status_code=503, detail="Scheduler is not available")
    return scheduler


#: Form field → (setting key, kind, accepted int range). Booleans come from
#: checkboxes; times are HH:MM; ints carry their bounds so a typo never
#: reaches the DB; `classes` is a multi-checkbox group validated against
#: MediaClass. A field is processed only when its `_form` group was posted,
#: so each card owns its keys and one form cannot zero another's checkboxes.
_SETTING_FIELDS: dict[str, tuple[str, str, tuple[int, int] | None]] = {
    "auto_renew_enabled": ("auto_renew_enabled", "bool", None),
    "auto_renew_time": ("auto_renew_time", "time", None),
    "renew_threshold_days": ("renew_threshold_days", "int", (0, 30)),
    "notify_due_days": ("notify_due_days", "int", (0, 30)),
    "notify_due_time": ("notify_due_time", "time", None),
    "notify_overdue_time": ("notify_overdue_time", "time", None),
    "notify_weekly": ("notify_weekly", "bool", None),
    "notify_weekly_time": ("notify_weekly_time", "time", None),
    "rating_backlog_days": ("rating_backlog_days", "int", (1, 3650)),
    "rating_media_classes": ("rating_media_classes", "classes", None),
}


async def _apply_settings_form(request: Request, group: str) -> list[str]:
    """Validate and store one card's overrides. Returns error messages.

    Nothing is stored when any field is bad: a half-saved form would leave the
    operator believing a schedule took effect that did not. A checkbox is
    posted only when checked, so its absence means off rather than "leave the
    old value"; the card is the only writer of these keys.
    """
    db = _db(request)
    form = await request.form()
    errors: list[str] = []
    pending: dict[str, str | None] = {}
    for field, (key, kind, bounds) in _SETTING_FIELDS.items():
        posted = str(form.get("_form", "") or "")
        if posted and posted != group:
            continue
        if kind == "bool":
            raw = str(form[field] or "").strip() if field in form else ""
            pending[key] = "1" if raw in ("1", "on", "true") else "0"
            continue
        if field not in form:
            continue
        raw = str(form[field] or "").strip()
        if kind == "time":
            if queries.valid_time(raw):
                pending[key] = raw
            else:
                errors.append(f"{key}: “{raw}” ist keine Zeit im Format HH:MM")
        elif kind == "classes":
            # Ticked boxes post the same field name once each; a comma list
            # is what the setting stores, so accept either transport.
            values = form.getlist(field) if hasattr(form, "getlist") else [form[field]]
            parts = [part.strip() for value in values for part in str(value).split(",") if part.strip()]
            unknown = [part for part in parts if part not in set(MediaClass)]
            if unknown:
                errors.append(f"{key}: “{', '.join(unknown)}” ist keine bekannte Medienart")
                continue
            # No box ticked is no filter, not "rate nothing": the override is
            # cleared so every class is admitted again.
            pending[key] = ",".join(parts) if parts else None
        else:
            assert bounds is not None
            low, high = bounds
            try:
                number = int(raw)
            except ValueError:
                errors.append(f"{key}: “{raw}” ist keine ganze Zahl")
                continue
            if not low <= number <= high:
                errors.append(f"{key}: {number} ist außerhalb von {low}-{high}")
                continue
            pending[key] = str(number)
    if errors:
        return errors
    for key, value in pending.items():
        await queries.set_setting(db, key, value)
    return []


async def _auto_renew_context(request: Request) -> dict[str, Any]:
    """Effective values for the card, plus why it may be inert."""
    db = _db(request)
    settings: Settings = request.app.state.settings
    notifier: Any = getattr(request.app.state, "notifier", None)
    last = await db.fetch_one(
        "SELECT kind, outcome, sent_at, COUNT(*) AS n FROM notifications GROUP BY kind, outcome ORDER BY sent_at DESC"
    )
    attempts = await db.fetch_one(
        "SELECT COUNT(*) AS n, MAX(attempted_at) AS at FROM auto_renew_attempts WHERE success = 1"
    )
    return {
        "auto": {
            "enabled": await queries.effective_bool(db, settings, "auto_renew_enabled"),
            "auto_renew_time": await queries.effective_time(db, settings, "auto_renew_time", "09:00"),
            "renew_threshold_days": await queries.effective_int(db, settings, "renew_threshold_days"),
            "notify_due_days": await queries.effective_int(db, settings, "notify_due_days"),
            "notify_due_time": await queries.effective_time(db, settings, "notify_due_time", "10:00"),
            "notify_overdue_time": await queries.effective_time(db, settings, "notify_overdue_time", "10:00"),
            "notify_weekly": await queries.effective_bool(db, settings, "notify_weekly"),
            "notify_weekly_time": await queries.effective_time(db, settings, "notify_weekly_time", "09:30"),
        },
        "apprise_configured": notifier is not None and notifier.configured,
        "has_accounts": bool(_service(request).accounts),
        "last_notification": dict(last) if last else None,
        "auto_renew_summary": {"count": int(attempts["n"]), "at": attempts["at"]} if attempts else None,
        "settings_errors": [],
        "notify_result": None,
    }


async def _rating_context(request: Request) -> dict[str, Any]:
    """Effective values for the rating card: every class is offered as a
    chip, the ones the queue would admit come back checked. Its own error
    key, so the two cards coexist in the page context."""
    db = _db(request)
    settings: Settings = request.app.state.settings
    return {
        "rating": {
            "backlog_days": await queries.effective_int(db, settings, "rating_backlog_days"),
            "classes": await queries.effective_list(db, settings, "rating_media_classes", set(MediaClass)),
        },
        "media_classes": [(str(cls), MEDIA_CLASS_LABELS.get(str(cls), str(cls))) for cls in MediaClass],
        "rating_errors": [],
    }


async def _rating_card(request: Request, errors: list[str] | None = None) -> HTMLResponse:
    context = await _rating_context(request)
    context["rating_errors"] = errors or []
    return render(request, "partials/rating_card.html", "partials/rating_card.html", context)


async def _auto_renew_card(
    request: Request, errors: list[str] | None = None, notify_result: str | None = None
) -> HTMLResponse:
    context = await _auto_renew_context(request)
    context["settings_errors"] = errors or []
    context["notify_result"] = notify_result
    return render(request, "partials/auto_renew_card.html", "partials/auto_renew_card.html", context)


@router.get("/settings/card", response_class=HTMLResponse)
async def settings_card(request: Request) -> HTMLResponse:
    return await _auto_renew_card(request)


@router.get("/settings/rating/card", response_class=HTMLResponse)
async def settings_rating_card(request: Request) -> HTMLResponse:
    return await _rating_card(request)


@router.post("/settings", response_class=HTMLResponse)
async def save_settings(request: Request) -> HTMLResponse:
    """Store the operator overrides and re-register the jobs from them."""
    errors = await _apply_settings_form(request, "auto")
    if not errors:
        await _scheduler(request).refresh()
    return await _auto_renew_card(request, errors)


@router.post("/settings/rating", response_class=HTMLResponse)
async def save_rating_settings(request: Request) -> HTMLResponse:
    """Store the rating queue's overrides; nothing schedules them, so no refresh."""
    errors = await _apply_settings_form(request, "rating")
    return await _rating_card(request, errors)


@router.post("/notify/test", response_class=HTMLResponse)
async def notify_test(request: Request) -> HTMLResponse:
    """Send one message through the configured channel, inline outcome."""
    notifier: Notifier | None = getattr(request.app.state, "notifier", None)
    if notifier is None or not notifier.configured:
        return await _auto_renew_card(request, notify_result="Kein Benachrichtigungs-Kanal konfiguriert.")
    ok = await notifier.send("bib-tracker: Test", "Diese Nachricht kommt von der Einstellungen-Seite.")
    async with _db(request).write() as w:
        await w.execute(
            "INSERT INTO notifications (kind, loan_key, dedup_key, outcome, detail) VALUES (?, ?, ?, ?, ?)",
            ("test", "", datetime.now(UTC).isoformat(), "sent" if ok else "failed", None),
        )
    return await _auto_renew_card(
        request,
        notify_result="Testnachricht gesendet." if ok else "Senden fehlgeschlagen; Kanal antwortete nicht.",
    )


@router.post("/media/{media_id}/crawl", response_class=HTMLResponse)
async def media_crawl(request: Request, media_id: int) -> HTMLResponse:
    """Re-run the price or cover ladder for one work, forgetting the probes.

    Goes through the same runner as the global sweeps: a button press while a
    sweep is running is a 409, not a second request to the same shop.
    """
    runner = _maintenance(request)
    db = _db(request)
    form = await request.form()
    what = str(form.get("what") or "price")
    if what not in ("price", "cover"):
        raise HTTPException(status_code=400, detail="what must be price or cover")
    if await db.fetch_one("SELECT id FROM media WHERE id = ?", (media_id,)) is None:
        raise HTTPException(status_code=404, detail=f"No media {media_id}")
    try:
        runner.start(what, fresh=True, media_ids=[media_id])
    except MaintenanceBusy:
        raise HTTPException(status_code=409, detail="Already running") from None
    except RuntimeError as err:
        raise HTTPException(status_code=503, detail=str(err)) from None
    return _crawl_status_fragment(request, media_id, what)


def _crawl_status_fragment(request: Request, media_id: int, what: str) -> HTMLResponse:
    return render(
        request,
        "partials/media_crawl.html",
        "partials/media_crawl.html",
        {"crawl": _status_dict(request.app), "media_id": media_id, "what": what},
    )


@router.get("/media/{media_id}/crawl/status", response_class=HTMLResponse)
async def media_crawl_status(request: Request, media_id: int) -> HTMLResponse:
    return _crawl_status_fragment(request, media_id, str(request.query_params.get("what") or "price"))


#: -- identify ---------------------------------------------------------------


def _sse(payload: dict[str, Any]) -> str:
    """One server-sent event. JSON escapes the newlines in a card's markup,
    so a message stays a single `data:` line."""
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.get("/media/{media_id}/identify/search")
async def identify_search(request: Request, media_id: int, q: str = "") -> StreamingResponse:
    """Ask every source at once and stream the answers as they arrive.

    The slowest shop sets the pace of a plain request; a picker where the
    fast sources fill in while the slow one spins is usable at library
    network speeds. The client cancels by closing the stream.
    """
    db = _db(request)
    settings: Settings = request.app.state.settings
    row = await db.fetch_one("SELECT media_class, isbn13 FROM media WHERE id = ?", (media_id,))
    if row is None:
        raise HTTPException(status_code=404, detail=f"No media {media_id}")
    query = identify.parse_query(row["media_class"], q, row["isbn13"])
    names = identify.provider_names(settings)

    async def stream() -> AsyncIterator[str]:
        async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(30.0)) as raw:
            http = CachedClient(db, raw, contact=settings.user_agent_contact)
            providers = identify.build_for(settings, http, names, MediaClass(row["media_class"]))
            yield _sse(
                {
                    "event": "begin",
                    "providers": [{"name": n, "label": provider_label(n)} for n in providers],
                    "skipped": [n for n in names if n not in providers],
                }
            )
            tasks = {asyncio.create_task(identify.search_cards(p, query)): n for n, p in providers.items()}
            try:
                while tasks:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        name = tasks.pop(task)
                        try:
                            cards = task.result()
                        except ShopBlocked:
                            yield _sse(_provider_status(name, "blocked", "haltet uns hinaus"))
                            continue
                        except Exception as err:  # one dead source must not end the stream
                            _LOGGER.warning("identify %s failed: %s", name, err)
                            yield _sse(_provider_status(name, "error", "Fehler"))
                            continue
                        for card in cards:
                            yield _sse(
                                {
                                    "event": "card",
                                    "provider": name,
                                    "html": render_fragment(request, "partials/identify_card.html", {"card": card}),
                                }
                            )
                        yield _sse(
                            _provider_status(
                                name,
                                "found" if cards else "none",
                                f"{len(cards)} Treffer" if cards else "nichts gefunden",
                            )
                        )
            finally:
                for task in tasks:
                    task.cancel()
            yield _sse({"event": "done"})

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def _provider_status(name: str, status: str, note: str) -> dict[str, Any]:
    return {"event": "status", "provider": name, "status": status, "note": note}


@router.post("/media/{media_id}/identify/apply")
async def identify_apply(request: Request, media_id: int) -> JSONResponse:
    """Adopt the picked record. The dialog hands over provider and external
    id; everything else is re-fetched, so a stale tile cannot be applied."""
    db = _db(request)
    settings: Settings = request.app.state.settings
    if await db.fetch_one("SELECT id FROM media WHERE id = ?", (media_id,)) is None:
        raise HTTPException(status_code=404, detail=f"No media {media_id}")
    form = await request.form()
    provider = str(form.get("provider") or "")
    external_id = str(form.get("external_id") or "")
    if not provider or not external_id:
        raise HTTPException(status_code=400, detail="provider and external_id are required")
    async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(30.0)) as raw:
        http = CachedClient(db, raw, contact=settings.user_agent_contact)
        try:
            final = await identify.apply_choice(db, settings, http, media_id, provider, external_id)
        except LookupError:
            raise HTTPException(status_code=422, detail="Ergebnis nicht verfügbar") from None
        except RuntimeError as err:
            raise HTTPException(status_code=503, detail=str(err)) from None
    # The id can move: adopting an ISBN merges the row into the work that
    # already carries it.
    return JSONResponse({"media_id": final}, headers={"HX-Redirect": f"/media/{final}"})
