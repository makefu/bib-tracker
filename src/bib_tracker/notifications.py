"""Operator notifications through apprise.

Apprise is a synchronous requests-based sender, so every call hops through
``asyncio.to_thread``; the apprise object is injectable because the tests
assert on what was sent, not on a webhook. Dedup lives in the
``notifications`` table rather than in the scheduler, which is in-memory by
repo rule: a restart must not re-announce a loan it already announced today.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from .config import Settings
from .db.connection import Database

_LOGGER = logging.getLogger(__name__)


class Notifier:
    """Send one message to every configured apprise target."""

    def __init__(self, settings: Settings, apprise_factory: Callable[[], Any] | None = None) -> None:
        self._settings = settings
        self._apprise_factory = apprise_factory

    @property
    def configured(self) -> bool:
        return self._settings.resolve_apprise_url() is not None

    async def send(self, title: str, body: str) -> bool:
        """True when a target accepted the message. No target is a no-op, not an error."""
        url = self._settings.resolve_apprise_url()
        if url is None:
            return False
        try:
            return await asyncio.to_thread(self._send_sync, url, title, body)
        except Exception:
            # A broken channel must never take a poll or a renewal pass with it.
            _LOGGER.exception("apprise notification failed")
            return False

    def _send_sync(self, url: str, title: str, body: str) -> bool:
        ap = self._apprise_factory() if self._apprise_factory is not None else _default_apprise()
        for target in url.split(";"):
            if target.strip():
                ap.add(target.strip())
        if len(ap) == 0:
            # Nothing parsed: a typo or an unknown scheme. A channel that
            # never learned to speak must read as failed, not as "sent".
            # The url stays out of the log; it carries the topic token.
            _LOGGER.error("no apprise target parsed from the configured url")
            return False
        return bool(ap.notify(title=title, body=body))


def _default_apprise() -> Any:
    from apprise import Apprise

    return Apprise()


async def notify_if_new(
    db: Database,
    notifier: Notifier,
    kind: str,
    loan_key: str,
    dedup_key: str,
    title: str,
    body: str,
) -> bool:
    """Send once per (kind, loan_key, dedup_key).

    Only 'sent' rows suppress: a failure is recorded but leaves the next pass
    free to retry what did not actually go out.
    """
    if not notifier.configured:
        return False
    already = await db.fetch_one(
        "SELECT 1 AS x FROM notifications WHERE kind = ? AND loan_key = ? AND dedup_key = ? AND outcome = 'sent'",
        (kind, loan_key, dedup_key),
    )
    if already is not None:
        return False
    ok = await notifier.send(title, body)
    async with db.write() as w:
        await w.execute(
            "INSERT OR IGNORE INTO notifications (kind, loan_key, dedup_key, outcome, detail) VALUES (?, ?, ?, ?, ?)",
            (
                kind,
                loan_key,
                dedup_key,
                "sent" if ok else "failed",
                None if ok else "apprise nahm die Nachricht nicht an",
            ),
        )
    return ok
