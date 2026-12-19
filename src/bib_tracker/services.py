"""Poll orchestration.

Owns the locking, the concurrency limit, and the decision of whether a poll's
result may be trusted enough to become history.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from custom_components.stadtbibliothek.backends import create_backend
from custom_components.stadtbibliothek.backends.base import LoanItem

from .config import AccountConfig, Settings
from .db import queries
from .db.connection import Database
from .library.identity import copy_key
from .library.poller import DetailsGate, PollResult, PollStatus, poll_account
from .library.reconcile import reconcile_pending

_LOGGER = logging.getLogger(__name__)


class PollInProgressError(RuntimeError):
    """That account is already being polled."""

    def __init__(self, account: str) -> None:
        super().__init__(f"A poll of account {account!r} is already running")
        self.account = account


class PollService:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        accounts: list[AccountConfig],
        notifier: Any | None = None,
    ) -> None:
        self._db = db
        self._settings = settings
        self._accounts = {account.name: account for account in accounts}
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._semaphore = asyncio.Semaphore(settings.poll_max_concurrent)
        self._client: httpx.AsyncClient | None = None
        self._notifier = notifier

    @property
    def db(self) -> Database:
        return self._db

    @property
    def accounts(self) -> list[AccountConfig]:
        return list(self._accounts.values())

    def is_running(self, name: str) -> bool:
        return self._locks[name].locked()

    def account(self, name: str) -> AccountConfig | None:
        return self._accounts.get(name)

    def shared_client(self) -> httpx.AsyncClient:
        return self._shared_client()

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _shared_client(self) -> httpx.AsyncClient:
        # One client for every account: connection reuse, one place to put a
        # timeout. Safe now that backends only close clients they opened.
        if self._client is None:
            self._client = httpx.AsyncClient(follow_redirects=True, timeout=30.0)
        return self._client

    async def poll(self, name: str, *, trigger: str = "manual") -> int | None:
        """Poll one account and record the outcome. Returns the run id.

        A scheduled or startup poll honours the account's back-off and
        returns None instead of waking a firewall that asked us to go away;
        a manual poll is the operator's deliberate click and always runs.
        """
        account = self._accounts.get(name)
        if account is None:
            raise KeyError(f"Unknown account {name!r}")

        lock = self._locks[name]
        if lock.locked():
            raise PollInProgressError(name)

        async with lock, self._semaphore:
            if trigger in {"schedule", "startup"} and await self._deferred(name):
                return None
            return await self._poll_locked(account, trigger)

    async def _deferred(self, name: str) -> bool:
        """True while the account's site is still telling us to wait."""
        account_id = await queries.account_id_by_name(self._db, name)
        if account_id is None:
            return False
        state = await queries.get_backoff(self._db, account_id)
        if state.until is None or state.until <= datetime.now(UTC):
            return False
        _LOGGER.info(
            "poll of %s deferred until %s (%d consecutive failures)",
            name,
            state.until.isoformat(),
            state.failures,
        )
        return True

    async def poll_all(self, *, trigger: str = "schedule") -> dict[str, int | None]:
        """Poll every enabled account. One failure never affects the others."""

        async def one(account: AccountConfig) -> tuple[str, int | None]:
            try:
                return account.name, await self.poll(account.name, trigger=trigger)
            except PollInProgressError:
                return account.name, None
            except Exception:
                _LOGGER.exception("Polling account %s failed unexpectedly", account.name)
                return account.name, None

        enabled = [a for a in self._accounts.values() if a.enabled]
        results = await asyncio.gather(*(one(account) for account in enabled))
        return dict(results)

    async def _poll_locked(self, account: AccountConfig, trigger: str) -> int:
        row = await queries.get_account(self._db, account.name)
        if row is None:
            raise KeyError(f"Account {account.name!r} is not in the database")

        started = datetime.now(UTC)
        run_id = await queries.start_run(self._db, row.id, trigger, started)

        try:
            password = account.resolve_password()
        except Exception as err:
            await queries.finish_run(
                self._db,
                run_id,
                status=PollStatus.INTERNAL_ERROR.value,
                finished_at=datetime.now(UTC),
                duration_ms=0,
                error_kind=type(err).__name__,
                error_message=str(err),
                account_id=row.id,
            )
            return run_id

        gate = (
            _DetailCache(
                self._db,
                row.id,
                account.library_type,
                max_age_days=self._settings.details_retry_days,
            )
            if self._settings.metadata_enabled
            else None
        )
        result = await poll_account(
            account,
            password,
            client=self._shared_client(),
            fetch_details=self._settings.metadata_enabled,
            details_gate=gate,
        )
        await self._record(run_id, row.id, account, result)
        return run_id

    async def _record(self, run_id: int, account_id: int, account: AccountConfig, result: PollResult) -> None:
        if not result.ok:
            # A failed poll writes no snapshot at all, so nothing downstream
            # can ever read it as "the account was empty".
            _LOGGER.warning(
                "poll of %s failed: %s (%s: %s)",
                account.name,
                result.status.value,
                result.error_kind,
                result.error_message,
            )
            await queries.finish_run(
                self._db,
                run_id,
                status=result.status.value,
                finished_at=result.finished_at,
                duration_ms=result.duration_ms,
                error_kind=result.error_kind,
                error_message=result.error_message,
                account_id=account_id,
            )
            if result.status is PollStatus.RATE_LIMITED:
                until = await queries.bump_backoff(
                    self._db,
                    account_id,
                    base_minutes=self._settings.poll_backoff_base_minutes,
                    max_hours=self._settings.poll_backoff_max_hours,
                    retry_after=result.retry_after,
                )
                _LOGGER.warning(
                    "account %s was rate limited; not polling it again before %s",
                    account.name,
                    until.isoformat(),
                )
            await self._notify_poll_failed(account, result)
            return

        await queries.clear_backoff(self._db, account_id)

        items = [{"copy_key": self._copy_key(account, raw), "raw": raw} for raw in result.serialised_loans()]
        status, reason = await self._assess(account_id, len(items))

        if status == "success":
            # A later poll agreeing with the held-back ones settles it. They
            # are promoted rather than dropped, so the history keeps the date
            # the change was first seen rather than when it was confirmed.
            promoted = await queries.promote_suspect_runs(self._db, account_id)
            if promoted:
                _LOGGER.info("Confirmed %d held-back poll(s) for %s", promoted, account.name)

        await queries.finish_run(
            self._db,
            run_id,
            status=status,
            finished_at=result.finished_at,
            duration_ms=result.duration_ms,
            loan_count=len(items),
            fee_count=len(result.fees),
            fees_supported=result.fees_supported,
            suspect_reason=reason,
            snapshot=items,
            account_id=account_id,
            observed_at=result.finished_at,
        )

        if status == "success":
            await reconcile_pending(self._db, self._settings, self._accounts, notifier=self._notifier)

    async def _notify_poll_failed(self, account: AccountConfig, result: PollResult) -> None:
        """A failed poll must reach the operator, not just the log.

        Dedup on (account, day): a still-broken account is announced once a
        day, not once per poll interval; a failure on a new day is a new
        fact worth repeating.
        """
        if self._notifier is None:
            return
        from .notifications import notify_if_new

        today = datetime.now(UTC).date().isoformat()
        title = f"Poll von {account.name} fehlgeschlagen"
        body = (
            f"Die Bibliotheksdaten von {account.name} konnten nicht aktualisiert werden "
            f"({result.status.value}: {result.error_message or result.error_kind or 'unbekannt'}). "
            "Leihdaten können deshalb veraltet sein."
        )
        await notify_if_new(self._db, self._notifier, "poll_failed", account.name, today, title, body)

    @staticmethod
    def _copy_key(account: AccountConfig, raw: dict[str, Any]) -> str:
        return copy_key(
            account.library_type,
            title=raw["title"],
            item_id=raw.get("item_id"),
            barcode=raw.get("barcode"),
            call_number=raw.get("call_number"),
            author=raw.get("author"),
            media_type=raw.get("media_type"),
        )

    async def _assess(self, account_id: int, loan_count: int) -> tuple[str, str | None]:
        """Decide whether this result is believable enough to become history.

        Both scrapers return an empty list when their table selector misses, so
        a sudden emptiness is at least as likely to be a broken parser as a
        genuine return. Holding such a run back costs one poll interval when
        the emptiness is real, and saves the entire history when it is not.
        """
        previous = await queries.last_successful_loan_count(self._db, account_id)
        if previous is None or previous == 0:
            return "success", None

        if loan_count == 0:
            confirmations = await queries.consecutive_suspect_runs(self._db, account_id)
            if confirmations + 1 < self._settings.zero_result_confirmations:
                return "suspect", f"all {previous} loans vanished at once; awaiting confirmation"
            return "success", None

        # Returning most of a small pile in one trip is ordinary, so this
        # rarely fires for a household-sized account -- there the zero-result
        # rule above is the real guard. It earns its keep on larger accounts,
        # where losing most of the list at once is not a plausible errand.
        dropped = previous - loan_count
        if dropped >= 3 and dropped / previous >= self._settings.suspect_drop_ratio:
            confirmations = await queries.consecutive_suspect_runs(self._db, account_id)
            if confirmations + 1 < self._settings.zero_result_confirmations:
                return "suspect", f"{dropped} of {previous} loans vanished at once; awaiting confirmation"

        return "success", None


class _DetailCache(DetailsGate):
    """Gates the per-loan ``fetch_details`` requests against ``detail_lookups``.

    One detail page is one request per loan, which is the traffic pattern the
    Stuttgart firewall punishes. A copy is asked about once per
    ``details_retry_days``, and the answer is applied from the ledger on every
    other poll. A lookup that found nothing is cached as nothing — that is
    the whole point: a title the catalogue has no jacket for must not cost a
    request on each poll.
    """

    def __init__(self, db: Database, account_id: int, library_type: str, *, max_age_days: int) -> None:
        self._db = db
        self._account_id = account_id
        self._library_type = library_type
        self._max_age_days = max_age_days

    async def prepare(self, loans: list[LoanItem]) -> list[LoanItem]:
        cached = await queries.get_detail_lookups(self._db, self._account_id, max_age_days=self._max_age_days)
        pending: list[LoanItem] = []
        for loan in loans:
            entry = cached.get(self._key(loan))
            if entry is None:
                pending.append(loan)
                continue
            # apply what an earlier poll already learned; the listing itself
            # may have covered a field more recently than the ledger did
            if entry["cover_url"] and not loan.cover_url:
                loan.cover_url = entry["cover_url"]
            if entry["isbn"] and not loan.isbn:
                loan.isbn = entry["isbn"]
        return pending

    async def record(self, loan: LoanItem) -> None:
        await queries.store_detail_lookup(
            self._db,
            self._account_id,
            self._key(loan),
            cover_url=loan.cover_url,
            isbn=loan.isbn,
        )

    def _key(self, loan: LoanItem) -> str:
        return copy_key(
            self._library_type,
            title=loan.title,
            item_id=loan.item_id or None,
            barcode=loan.barcode,
            call_number=loan.call_number,
            author=loan.author,
            media_type=loan.media_type,
        )


@dataclass
class RenewalOutcome:
    loan_key: str
    title: str
    item_id: str
    success: bool
    error: str | None = None


class RenewalService:
    """Renewing loans.

    Not what this application is for -- Home Assistant does the routine
    renewing -- so this exists for the occasional deliberate click, and always
    re-polls afterwards rather than guessing at the new due date.
    """

    def __init__(self, db: Database, settings: Settings, polling: PollService, notifier: Any | None = None) -> None:
        self._db = db
        self._settings = settings
        self._polling = polling
        self._notifier = notifier

    @property
    def db(self) -> Database:
        return self._db

    async def renew_loan(self, loan_key: str) -> RenewalOutcome:
        row = await self._db.fetch_one(
            """
            SELECT l.loan_key, m.title, c.item_id, a.name AS account
            FROM loans l
            JOIN media m ON m.id = l.media_id
            JOIN copies c ON c.id = l.copy_id
            JOIN accounts a ON a.id = l.account_id
            WHERE l.loan_key = ? AND l.state = 'open'
            """,
            (loan_key,),
        )
        if row is None:
            raise KeyError(f"No open loan {loan_key!r}")

        outcomes = await self._renew(row["account"], [dict(row)])
        return outcomes[0]

    async def renew_due(self, account_name: str, threshold_days: int | None = None) -> list[RenewalOutcome]:
        """Renew everything falling due within the threshold."""
        # Validate before querying: an unknown account must be an error, not
        # an empty result that looks like "nothing was due".
        if self._polling.account(account_name) is None:
            raise KeyError(f"Unknown account {account_name!r}")

        threshold = self._settings.renew_threshold_days if threshold_days is None else threshold_days
        rows = await self._db.fetch_all(
            """
            SELECT l.loan_key, m.title, c.item_id
            FROM loans l
            JOIN media m ON m.id = l.media_id
            JOIN copies c ON c.id = l.copy_id
            JOIN accounts a ON a.id = l.account_id
            WHERE l.state = 'open' AND a.name = ? AND l.can_be_renewed = 1
                  AND julianday(l.last_due_date) - julianday(date('now')) <= ?
            ORDER BY l.last_due_date
            """,
            (account_name, threshold),
        )
        return await self._renew(account_name, [dict(row) for row in rows])

    async def _renew(self, account_name: str, loans: list[dict[str, Any]]) -> list[RenewalOutcome]:
        account = self._polling.account(account_name)
        if account is None:
            raise KeyError(f"Unknown account {account_name!r}")
        if not loans:
            return []

        backend = await create_backend(
            account.library_type,
            client=self._polling.shared_client(),
            base_url=account.base_url,
        )
        outcomes: list[RenewalOutcome] = []
        try:
            await backend.login(account.username, account.resolve_password())
            for entry in loans:
                outcomes.append(await self._renew_one(backend, entry))
        except Exception as err:
            outcomes.extend(
                RenewalOutcome(
                    loan_key=entry["loan_key"],
                    title=entry["title"],
                    item_id=entry["item_id"] or "",
                    success=False,
                    error=str(err),
                )
                for entry in loans[len(outcomes) :]
            )
        finally:
            await backend.close()

        for entry, outcome in zip(loans, outcomes, strict=True):
            if not outcome.success:
                await self._notify_renewal_failed(entry, outcome)

        if any(outcome.success for outcome in outcomes):
            # Re-poll rather than assume the new due date: the library decides
            # how long an extension runs, and it is not always a full period.
            with contextlib.suppress(PollInProgressError):
                await self.poll_after_renewal(account_name)

        return outcomes

    async def poll_after_renewal(self, account_name: str) -> int | None:
        return await self._polling.poll(account_name, trigger="manual")

    @staticmethod
    async def _renew_one(backend: Any, entry: dict[str, Any]) -> RenewalOutcome:
        item_id = entry["item_id"] or ""
        try:
            ok = await backend.renew_loan(item_id)
        except Exception as err:
            return RenewalOutcome(entry["loan_key"], entry["title"], item_id, False, str(err))
        return RenewalOutcome(
            entry["loan_key"],
            entry["title"],
            item_id,
            bool(ok),
            None if ok else "Die Bibliothek hat die Verlängerung abgelehnt",
        )

    # -- automatic renewal ---------------------------------------------------

    #: The unextendable predicate: loans the user could *not* extend through
    #: the normal route. Auto-renew exists for the save-it-before-it-goes-late
    #: case only; anything still renewable is left to the manual flow.
    _UNEXTENDABLE = (
        "l.state = 'open' AND (l.can_be_renewed = 0"
        " OR (l.max_renewals IS NOT NULL AND l.times_renewed >= l.max_renewals))"
    )

    async def auto_renew_candidates(self, threshold_days: int) -> list[dict[str, Any]]:
        """Unextendable open loans due within the threshold, all accounts."""
        rows = await self._db.fetch_all(
            f"""
            SELECT l.loan_key, l.account_id, l.last_due_date, m.title, c.item_id, a.name AS account
            FROM loans l
            JOIN media m ON m.id = l.media_id
            JOIN copies c ON c.id = l.copy_id
            JOIN accounts a ON a.id = l.account_id
            WHERE {self._UNEXTENDABLE}
                  AND julianday(l.last_due_date) - julianday('now') <= ?
            ORDER BY l.last_due_date
            """,
            (threshold_days,),
        )
        return [dict(row) for row in rows]

    async def due_soon_candidates(self, days: int) -> list[dict[str, Any]]:
        """Open loans due within *days*, for the daily reminder.

        Every open loan, renewable or not: the reminder is the safety net
        against silently missing a due date, so it must not depend on the
        auto-renew predicate (which deliberately skips loans the user can
        still extend themselves). Overdue loans have a negative remaining
        window and are included by the same ``<=`` comparison.
        """
        rows = await self._db.fetch_all(
            """
            SELECT l.loan_key, l.last_due_date, m.title, a.name AS account
            FROM loans l
            JOIN media m ON m.id = l.media_id
            JOIN accounts a ON a.id = l.account_id
            WHERE l.state = 'open'
                  AND julianday(l.last_due_date) - julianday('now') <= ?
            ORDER BY l.last_due_date
            """,
            (days,),
        )
        return [dict(row) for row in rows]

    async def overdue_candidates(self) -> list[dict[str, Any]]:
        """Open loans already past their due date, for the daily overdue alert.

        Independent of the due-soon window: a loan overdue since before the
        window opened must still be announced every day until returned.
        """
        rows = await self._db.fetch_all(
            """
            SELECT l.loan_key, l.last_due_date, m.title, a.name AS account
            FROM loans l
            JOIN media m ON m.id = l.media_id
            JOIN accounts a ON a.id = l.account_id
            WHERE l.state = 'open'
                  AND julianday(l.last_due_date) - julianday('now') < 0
            ORDER BY l.last_due_date
            """,
        )
        return [dict(row) for row in rows]

    async def next_week_candidates(self) -> list[dict[str, Any]]:
        """Unextendable loans due in the following week (+7..+13 days)."""
        rows = await self._db.fetch_all(
            f"""
            SELECT l.loan_key, l.last_due_date, m.title, a.name AS account
            FROM loans l
            JOIN media m ON m.id = l.media_id
            JOIN accounts a ON a.id = l.account_id
            WHERE {self._UNEXTENDABLE}
                  AND julianday(l.last_due_date) - julianday('now') BETWEEN 7 AND 13
            ORDER BY l.last_due_date
            """,
            (),
        )
        return [dict(row) for row in rows]

    async def auto_renew_pass(self, threshold_days: int | None = None) -> list[RenewalOutcome]:
        """Attempt every unextendable due-soon loan not yet attempted at its
        current due date. Returns one outcome per attempt made.

        The (loan_key, due_date_before) uniqueness is the retry policy: a
        refused renewal is not asked again until the due date actually moved,
        which keeps the library traffic at one request per extension.
        """
        threshold = self._settings.renew_threshold_days if threshold_days is None else threshold_days
        candidates = await self.auto_renew_candidates(threshold)
        if not candidates:
            return []

        todo: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in candidates:
            attempted = await self._db.fetch_one(
                "SELECT 1 AS x FROM auto_renew_attempts WHERE loan_key = ? AND due_date_before = ?",
                (row["loan_key"], row["last_due_date"]),
            )
            if attempted is None:
                todo[str(row["account"])].append(row)

        outcomes: list[RenewalOutcome] = []
        for account_name, rows in todo.items():
            entries = [dict(row) for row in rows]
            batch = await self._renew(account_name, entries)
            outcomes.extend(batch)
            by_key = {outcome.loan_key: outcome for outcome in batch}
            for row in rows:
                outcome = by_key.get(row["loan_key"])
                if outcome is None:  # pragma: no cover - _renew answers every entry
                    continue
                await self._record_attempt(row, outcome)
                if outcome.success:
                    await self._notify_renewed(row)
        return outcomes

    async def _record_attempt(self, row: dict[str, Any], outcome: RenewalOutcome) -> None:
        async with self._db.write() as w:
            await w.execute(
                "INSERT OR IGNORE INTO auto_renew_attempts (loan_key, account_id, due_date_before, success, error)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    row["loan_key"],
                    int(row["account_id"]),
                    str(row["last_due_date"]),
                    int(outcome.success),
                    outcome.error,
                ),
            )

    async def _notify_renewed(self, row: dict[str, Any]) -> None:
        if self._notifier is None:
            return
        from .notifications import notify_if_new

        title = "Autoverlängerung erfolgreich"
        body = f"“{row['title']}” ({row['account']}) war nicht verlängbar und wurde automatisch verlängert."
        # Dedup on the due date it had *before*: a later move is a new fact.
        await notify_if_new(
            self._db, self._notifier, "auto_renewed", str(row["loan_key"]), str(row["last_due_date"]), title, body
        )

    async def _notify_renewal_failed(self, entry: dict[str, Any], outcome: RenewalOutcome) -> None:
        """A refused extension must not pass in silence: the loan stays open
        and its due date approaches, so the operator has to hear about it.

        Dedup on (loan, error): the same refusal of the same loan is one
        message; a new failure mode -- or the same loan failing again after
        its due date moved -- is a new fact.
        """
        if self._notifier is None:
            return
        from .notifications import notify_if_new

        title = "Verlängerung fehlgeschlagen"
        body = f"“{entry['title']}” ({entry.get('account', '')}) konnte nicht verlängert werden: {outcome.error}"
        await notify_if_new(
            self._db,
            self._notifier,
            "renewal_failed",
            str(entry["loan_key"]),
            outcome.error or "unbekannt",
            title,
            body,
        )
