"""Migration runner behaviour."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bib_tracker.db import migrator
from bib_tracker.db.connection import Database, connect
from bib_tracker.db.migrator import SchemaTooNewError, current_version, latest_version, migrate


def _tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
    return {row["name"] for row in rows}


def test_migrate_creates_the_schema_and_records_the_version(db_path: Path) -> None:
    conn = connect(db_path)
    try:
        assert current_version(conn) == 0
        version = migrate(conn)
        assert version == latest_version() == 8
        assert current_version(conn) == 8
        assert {
            "accounts",
            "poll_runs",
            "snapshot_items",
            "loans",
            "media",
            "lookup_probes",
            "detail_lookups",
            "auto_renew_attempts",
            "notifications",
        } <= _tables(conn)
        # 0004: the rebuilt poll_runs accepts the rate-limit status and still
        # rejects a bogus one
        conn.execute("INSERT INTO accounts (name, library_type, username) VALUES ('a', 'remseck', 'u')")
        conn.execute(
            "INSERT INTO poll_runs (account_id, trigger, status, started_at)"
            " VALUES (1, 'manual', 'rate_limited', '2026-01-01T00:00:00+00:00')"
        )
        try:
            conn.execute(
                "INSERT INTO poll_runs (account_id, trigger, status, started_at)"
                " VALUES (1, 'manual', 'bogus', '2026-01-01T00:00:00+00:00')"
            )
            raise AssertionError("CHECK constraint did not reject a bogus status")
        except sqlite3.IntegrityError:
            pass
        # 0007/0008: the rebuilt notifications table accepts the overdue and
        # failure kinds and still rejects a bogus one
        conn.execute(
            "INSERT INTO notifications (kind, loan_key, dedup_key, outcome) VALUES ('overdue', 'k', 'd', 'sent')"
        )
        conn.execute(
            "INSERT INTO notifications (kind, loan_key, dedup_key, outcome) VALUES ('poll_failed', 'k2', 'd', 'sent')"
        )
        try:
            conn.execute(
                "INSERT INTO notifications (kind, loan_key, dedup_key, outcome) VALUES ('bogus', 'k', 'd', 'sent')"
            )
            raise AssertionError("CHECK constraint did not reject a bogus kind")
        except sqlite3.IntegrityError:
            pass
    finally:
        conn.close()


def test_migrate_is_idempotent(db_path: Path) -> None:
    conn = connect(db_path)
    try:
        migrate(conn)
        before = _tables(conn)
        assert migrate(conn) == latest_version()
        assert _tables(conn) == before
    finally:
        conn.close()


def test_migrate_refuses_a_newer_schema(db_path: Path) -> None:
    """After a NixOS rollback the old binary must refuse rather than misread."""
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA user_version = 9999")
        with pytest.raises(SchemaTooNewError):
            migrate(conn)
    finally:
        conn.close()


def test_a_failing_migration_leaves_nothing_behind(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Atomicity matters: a half-applied schema is worse than none at all."""
    broken = [(1, "0001_broken.sql", "CREATE TABLE ok (id INTEGER); CREATE TABLE ok (id INTEGER);")]
    monkeypatch.setattr(migrator, "discover", lambda: broken)

    conn = connect(db_path)
    try:
        with pytest.raises(RuntimeError, match=r"0001_broken\.sql failed"):
            migrate(conn)
        assert current_version(conn) == 0
        assert "ok" not in _tables(conn)
    finally:
        conn.close()


def test_rebuilding_a_parent_table_keeps_its_children(db_path: Path) -> None:
    """0004 drops and recreates poll_runs while `fees` still REFERENCES it.

    With foreign-key enforcement on — which is how the service opens its
    connection — SQLite refuses to drop a parent that has referencing rows.
    This is the live failure the migration first hit on omo: the unit test
    above passed only because its tables were empty. Reproduce it with a
    version-3 database that holds real observations.
    """
    conn = connect(db_path)
    try:
        for target, _name, sql in migrator.discover():
            if target > 3:
                continue
            conn.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {target};\nCOMMIT;")
        conn.execute("INSERT INTO accounts (name, library_type, username) VALUES ('a', 'remseck', 'u')")
        conn.execute(
            "INSERT INTO poll_runs (id, account_id, trigger, status, started_at)"
            " VALUES (1, 1, 'manual', 'success', '2026-01-01')"
        )
        conn.execute(
            "INSERT INTO fees (account_id, fee_key, description, amount_cents, first_seen_run_id, last_seen_run_id)"
            " VALUES (1, 'f', 'late fee', 150, 1, 1)"
        )

        assert migrate(conn) == 8
        # 0005..0008 ride along: the auto-renew bookkeeping, the notification
        # kinds and the rebuilt notifications table exist on the rebuilt db.
        assert conn.execute("SELECT COUNT(*) AS n FROM auto_renew_attempts").fetchone()["n"] == 0

        # The child kept its foreign key — and it is enforced afterwards.
        assert any(row["table"] == "poll_runs" for row in conn.execute("PRAGMA foreign_key_list(fees)"))
        assert int(conn.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
        try:
            conn.execute(
                "INSERT INTO fees (account_id, fee_key, description, amount_cents, first_seen_run_id, last_seen_run_id)"
                " VALUES (1, 'g', 'ghost', 1, 999, 1)"
            )
            raise AssertionError("foreign keys stopped being enforced after the migration")
        except sqlite3.IntegrityError:
            pass
        # The observations survived the rebuild.
        assert conn.execute("SELECT status FROM poll_runs WHERE id = 1").fetchone()["status"] == "success"
    finally:
        conn.close()


def test_a_migration_is_rejected_when_it_breaks_a_foreign_key(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """FK enforcement is off while statements run; the foreign_key_check at
    the end of each script is what still catches broken references."""
    conn = connect(db_path)
    try:
        conn.executescript(
            "CREATE TABLE parent (id INTEGER PRIMARY KEY); CREATE TABLE kid (p INTEGER REFERENCES parent(id));"
        )
        broken = [(1, "0001_orphan.sql", "INSERT INTO kid VALUES (42);")]
        monkeypatch.setattr(migrator, "discover", lambda: broken)
        with pytest.raises(RuntimeError, match="0001_orphan\\.sql failed"):
            migrate(conn)
        assert current_version(conn) == 0
    finally:
        conn.close()


def test_duplicate_versions_are_rejected() -> None:
    dupes = [(1, "0001_a.sql", ""), (1, "0001_b.sql", "")]
    with pytest.raises(RuntimeError, match="Duplicate migration version 1"):
        migrator._reject_duplicates(dupes)


# -- v_media_borrow_totals ---------------------------------------------------
# The reconciler splits one continuous possession into several loans rows
# whenever a poll misses the item, so "how long is this borrowed" must be the
# union of the work's intervals, not any single row's duration. These seed
# the real observation/derived tables and read the view back.


def _ago(days: int) -> str:
    # The view closes open loans with date('now'), which is UTC; seeding on
    # the local calendar drifts a day either way of UTC midnight.
    return (datetime.now(UTC).date() - timedelta(days=days)).isoformat()


async def _seed_loan(db: Database, media_id: int, loan_key: str, state: str, lend: str, ret: str | None) -> None:
    """One derived loan row with its account, run, copy and (once) media."""
    async with db.write() as w:
        await w.execute(
            "INSERT OR IGNORE INTO media (id, media_key, media_class, title, first_seen_at, last_seen_at)"
            " VALUES (?, ?, 'book', ?, datetime('now'), datetime('now'))",
            (media_id, f"m{media_id}", f"Werk {media_id}"),
        )
        account_id = await w.execute(
            "INSERT INTO accounts (name, library_type, username) VALUES (?, 'koha', ?)",
            (loan_key, loan_key),
        )
        run_id = await w.execute(
            "INSERT INTO poll_runs (account_id, trigger, status, started_at)"
            " VALUES (?, 'manual', 'success', datetime('now'))",
            (account_id,),
        )
        copy_id = await w.execute(
            "INSERT INTO copies (account_id, copy_key, media_id, library_type, first_seen_at, last_seen_at)"
            " VALUES (?, ?, ?, 'koha', datetime('now'), datetime('now'))",
            (account_id, f"copy-{loan_key}", media_id),
        )
        await w.execute(
            """
            INSERT INTO loans (loan_key, account_id, copy_id, media_id, state,
                               lend_date, lend_date_source, return_date, return_date_source,
                               first_seen_run_id, last_seen_run_id, closing_run_id,
                               first_seen_at, last_seen_at, first_due_date, last_due_date, derived_at)
            VALUES (?, ?, ?, ?, ?, ?, 'exact', ?, ?, ?, ?, ?, datetime('now'), datetime('now'), ?, ?, datetime('now'))
            """,
            (
                loan_key,
                account_id,
                copy_id,
                media_id,
                state,
                lend,
                ret,
                "exact" if ret else None,
                run_id,
                run_id,
                run_id if ret else None,
                ret or lend,
                ret or lend,
            ),
        )


async def _totals(db: Database, media_id: int) -> sqlite3.Row:
    row = db.fetch_one_sync("SELECT * FROM v_media_borrow_totals WHERE media_id = ?", (media_id,))
    assert row is not None
    return row


async def test_a_split_contiguous_chain_merges_into_one_episode(db: Database) -> None:
    """The live tiptoi story: five rows, contiguous dates, open tail."""
    for n, (lend, ret) in enumerate(
        [(_ago(57), _ago(45)), (_ago(45), _ago(33)), (_ago(33), _ago(20)), (_ago(20), _ago(10))]
    ):
        await _seed_loan(db, 1, f"l1.{n}", "returned", lend, ret)
    await _seed_loan(db, 1, "l1.open", "open", _ago(10), None)

    row = await _totals(db, 1)
    assert row["episodes"] == 1
    assert row["total_days"] == 57
    assert row["first_lend_date"] == _ago(57)
    assert row["has_open"] == 1


async def test_two_periods_with_a_gap_are_summed(db: Database) -> None:
    await _seed_loan(db, 2, "l2.a", "returned", _ago(30), _ago(25))
    await _seed_loan(db, 2, "l2.b", "returned", _ago(10), _ago(4))

    row = await _totals(db, 2)
    assert row["episodes"] == 2
    assert row["total_days"] == 5 + 6
    assert row["first_lend_date"] == _ago(30)
    assert row["last_end_date"] == _ago(4)
    assert row["has_open"] == 0


async def test_an_overlapping_open_and_returned_loan_merge(db: Database) -> None:
    await _seed_loan(db, 3, "l3.r", "returned", _ago(20), _ago(15))
    await _seed_loan(db, 3, "l3.o", "open", _ago(17), None)

    row = await _totals(db, 3)
    assert row["episodes"] == 1
    assert row["total_days"] == 20
    assert row["has_open"] == 1


async def test_a_plain_open_loan_counts_to_today(db: Database) -> None:
    await _seed_loan(db, 4, "l4.o", "open", _ago(7), None)

    row = await _totals(db, 4)
    assert row["episodes"] == 1
    assert row["total_days"] == 7
    assert row["first_lend_date"] == _ago(7)
    assert row["has_open"] == 1
