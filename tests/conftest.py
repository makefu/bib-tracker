"""Shared test fixtures."""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC
from pathlib import Path

import pytest

from bib_tracker.db.connection import Database, connect
from bib_tracker.db.migrator import migrate

FIXTURES = Path(__file__).parent / "fixtures"

# The browser tests import playwright at module level. Where the e2e
# dependencies were not added to the environment, the whole directory is
# ignored at collection rather than failing the run at import.
try:
    import pytest_playwright  # noqa: F401
except ImportError:  # pragma: no cover
    collect_ignore_glob = ["e2e/*"]


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "bib-tracker.db"


@pytest.fixture
def db(db_path: Path) -> Iterator[Database]:
    conn = connect(db_path)
    migrate(conn)
    conn.close()

    database = Database(db_path)
    try:
        yield database
    finally:
        database.close()


@pytest.fixture
def settings(db_path: Path, monkeypatch: pytest.MonkeyPatch):
    from bib_tracker.config import SETTINGS_ENV_PREFIX, Settings

    # A BIB_TRACKER_* var exported in the developer's shell must not leak
    # into a test.
    for key in list(os.environ):
        if key.startswith(SETTINGS_ENV_PREFIX):
            monkeypatch.delenv(key)

    return Settings(db_path=db_path, metadata_enabled=False)


@pytest.fixture
async def client(settings):
    """ASGI client against a fully wired app (lifespan runs the migrations)."""
    import httpx
    from asgi_lifespan import LifespanManager  # type: ignore[import-not-found]

    from bib_tracker.app import create_app

    app = create_app(settings)
    async with LifespanManager(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


@pytest.fixture
def account_config(tmp_path: Path):
    """A Remseck account pointed at a respx-mocked host."""
    from bib_tracker.config import AccountConfig

    password_file = tmp_path / "password"
    password_file.write_text("hunter2\n")
    return AccountConfig(
        name="remseck",
        library_type="remseck",
        username="12345",
        base_url="http://opac.test",
        password_file=password_file,
    )


@pytest.fixture
async def poll_service(db, settings, account_config):
    from bib_tracker.db import queries
    from bib_tracker.services import PollService

    await queries.sync_accounts(db, [account_config])
    service = PollService(db, settings, [account_config])
    try:
        yield service
    finally:
        await service.aclose()


def library_fixture(name: str) -> str:
    return (FIXTURES / "library" / name).read_text(encoding="utf-8")


def recorded_fixture(name: str) -> str:
    """A page as one of the live OPACs actually served it.

    Recorded and anonymised in ha_stadtbibliothek and copied here; refresh
    both with `nix run .#record-fixtures` in that repository.
    """
    return (FIXTURES / "library" / "recorded" / name).read_text(encoding="utf-8")


def seed_chain(
    db_file: Path,
    media_id: int,
    title: str,
    spans: list[tuple[int, int | None]],
    media_class: str = "book",
) -> None:
    """Derived loans rows for one work, as ``(days-ago-lent, days-ago-returned)``.

    A ``None`` return leaves the loan open. Seeded straight into the derived
    table — this is about what the pages render from the rows, not about how
    the reconciler produced them (test_reconcile covers that). Contiguous
    spans reproduce the row-splitting a missed poll causes in production.
    """
    import sqlite3
    from datetime import datetime, timedelta

    def iso(days_ago: int) -> str:
        # The view computes with date('now'), which is UTC. Seeding on the
        # local calendar drifts a day either way of UTC midnight, so both
        # sides of the fixtures must count the same "today".
        today = datetime.now(UTC).date()
        return (today - timedelta(days=days_ago)).isoformat()

    conn = sqlite3.connect(db_file)
    conn.executescript(
        f"""
        INSERT OR IGNORE INTO media (id, media_key, media_class, title, first_seen_at, last_seen_at)
            VALUES ({media_id}, 'chain{media_id}', '{media_class}', '{title}', datetime('now'), datetime('now'));
        INSERT OR IGNORE INTO accounts (id, name, library_type, username, base_url)
            VALUES (9, 'chain', 'koha', '9', 'http://opac.invalid');
        INSERT OR IGNORE INTO poll_runs (id, account_id, trigger, status, started_at, reconciled)
            VALUES (90, 9, 'manual', 'success', datetime('now'), 1);
        INSERT OR IGNORE INTO copies (id, account_id, copy_key, media_id, library_type,
                                      first_seen_at, last_seen_at)
            VALUES ({media_id}, 9, 'chain-copy-{media_id}', {media_id}, 'koha',
                    datetime('now'), datetime('now'));
        """
    )
    for n, (lent, ret) in enumerate(spans):
        conn.execute(
            """
            INSERT INTO loans (loan_key, account_id, copy_id, media_id, state,
                               lend_date, lend_date_source, return_date, return_date_source,
                               first_seen_run_id, last_seen_run_id, closing_run_id,
                               first_seen_at, last_seen_at, first_due_date, last_due_date, derived_at)
            VALUES (?, 9, ?, ?, ?, ?, 'exact', ?, ?, 90, 90, ?,
                    datetime('now'), datetime('now'), ?, ?, datetime('now'))
            """,
            (
                f"chain{media_id}.{n}@90",
                media_id,
                media_id,
                "open" if ret is None else "returned",
                iso(lent),
                None if ret is None else iso(ret),
                None if ret is None else "exact",
                None if ret is None else 90,
                iso(ret if ret is not None else lent),
                iso(ret if ret is not None else lent),
            ),
        )
    conn.commit()
    conn.close()


@pytest.fixture
async def api(settings, account_config, tmp_path):
    """An app with one account, pointed at a respx-mocked OPAC."""
    import httpx
    from asgi_lifespan import LifespanManager

    from bib_tracker.app import create_app

    settings.accounts = [account_config]
    settings.poll_on_startup = False
    settings.metadata_enabled = True

    app = create_app(settings)
    async with LifespanManager(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
