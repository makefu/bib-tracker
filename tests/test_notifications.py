"""Operator notifications through apprise.

The notifier must stay silent when no channel is configured, must never
re-announce the same fact (the dedup table), and must survive a broken
channel. The apprise object is injected as a double — respx would only prove
that requests can talk to a mock.
"""

from __future__ import annotations

from bib_tracker.config import Settings
from bib_tracker.db.connection import Database
from bib_tracker.notifications import Notifier, notify_if_new


class FakeApprise:
    """The apprise surface Notifier uses: add + notify + len. Mirrors the
    real Apprise signatures so a rename in the library fails here, not in the
    field; test_the_real_apprise_object_is_compatible checks the mirror."""

    def __init__(self, accept: bool = True) -> None:
        self.accept = accept
        self.urls: list[str] = []
        self.sent: list[dict[str, str]] = []

    def add(self, servers: str, tag: str | None = None) -> bool:
        self.urls.append(servers)
        return True

    def __len__(self) -> int:
        return len(self.urls)

    def notify(self, title: str, body: str) -> bool:
        self.sent.append({"title": title, "body": body})
        return self.accept


def _settings(tmp_path, **kwargs: object) -> Settings:
    return Settings(db_path=tmp_path / "n.db", **kwargs)  # type: ignore[arg-type]


def _notifier(tmp_path, *, url: str | None = None, accept: bool = True) -> tuple[Notifier, FakeApprise]:
    fake = FakeApprise(accept)
    kwargs: dict[str, object] = {"apprise_url": url} if url is not None else {}
    return Notifier(_settings(tmp_path, **kwargs), apprise_factory=lambda: fake), fake


async def test_a_configured_url_sends_every_target(tmp_path) -> None:
    notifier, fake = _notifier(tmp_path, url="jsons://a.test/x; jsons://b.test/y")

    assert notifier.configured is True
    assert await notifier.send("Fällig", "Buch A") is True
    assert fake.urls == ["jsons://a.test/x", "jsons://b.test/y"]
    assert fake.sent == [{"title": "Fällig", "body": "Buch A"}]


async def test_a_rejected_message_reports_false(tmp_path) -> None:
    notifier, fake = _notifier(tmp_path, url="jsons://a.test/x", accept=False)

    assert await notifier.send("Fällig", "Buch A") is False
    assert len(fake.sent) == 1


async def test_no_url_means_no_channel_and_no_send(tmp_path) -> None:
    notifier, fake = _notifier(tmp_path)

    assert notifier.configured is False
    assert await notifier.send("a", "b") is False
    assert fake.sent == []


async def test_a_secret_file_is_read_at_send_time(tmp_path) -> None:
    """The file may not exist when Settings is built; it must exist when we send."""
    secret = tmp_path / "apprise_url"
    fake = FakeApprise()
    notifier = Notifier(
        Settings(db_path=tmp_path / "n.db", apprise_url_file=secret),
        apprise_factory=lambda: fake,
    )
    assert notifier.configured is False
    secret.write_text("jsons://a.test/x\n")

    assert notifier.configured is True
    assert await notifier.send("a", "b") is True
    assert fake.urls == ["jsons://a.test/x"]


async def test_a_broken_channel_is_swallowed(tmp_path) -> None:
    """A raising apprise must read as False, never as an exception the
    scheduler has to guard against."""

    class Exploding(FakeApprise):
        def notify(self, title: str, body: str) -> bool:
            raise RuntimeError("channel down")

    fake = Exploding()
    notifier = Notifier(_settings(tmp_path, apprise_url="jsons://a.test/x"), apprise_factory=lambda: fake)
    assert await notifier.send("a", "b") is False


async def test_the_real_apprise_object_is_compatible(tmp_path, monkeypatch) -> None:
    """FakeApprise is a hand-written mirror of the library. When apprise
    renamed add() the mirror drifted unnoticed and the operator found out
    in production, so pin the notifier to the real object. add() parses a
    url without connecting; notify is patched before it could."""
    from apprise import Apprise

    calls: list[dict[str, object]] = []

    def spy(self: Apprise, **kwargs: object) -> bool:
        calls.append(kwargs)
        return True

    monkeypatch.setattr(Apprise, "notify", spy)
    notifier = Notifier(_settings(tmp_path, apprise_url="jsons://a.test/x; jsons://b.test/y"))

    assert await notifier.send("T", "B") is True
    assert calls == [{"title": "T", "body": "B"}]


async def test_an_unparsable_url_reports_failure_not_success(tmp_path, monkeypatch) -> None:
    """A typo in the credential must not land as 'sent': nothing was added,
    so notify must not even run."""
    from apprise import Apprise

    monkeypatch.setattr(Apprise, "notify", lambda self, **kw: True)
    notifier = Notifier(_settings(tmp_path, apprise_url="not-a-url"))

    assert await notifier.send("T", "B") is False


async def test_notify_if_new_announces_once_per_dedup_key(db: Database) -> None:
    sent: list[tuple[str, str]] = []

    class Rec:
        configured = True

        async def send(self, title: str, body: str) -> bool:
            sent.append((title, body))
            return True

    assert await notify_if_new(db, Rec(), "due_soon", "loan-1", "2026-12-01", "T", "B") is True  # ty: ignore[invalid-argument-type]
    assert await notify_if_new(db, Rec(), "due_soon", "loan-1", "2026-12-01", "T", "B") is False  # ty: ignore[invalid-argument-type]
    # The due date moved: a new fact, so it announces again.
    assert await notify_if_new(db, Rec(), "due_soon", "loan-1", "2026-12-05", "T", "B") is True  # ty: ignore[invalid-argument-type]
    assert len(sent) == 2

    rows = await db.fetch_all("SELECT kind, outcome FROM notifications ORDER BY id")
    assert [tuple(row) for row in rows] == [("due_soon", "sent"), ("due_soon", "sent")]


async def test_a_failed_send_is_retried_by_the_next_pass(db: Database) -> None:
    """Only 'sent' rows suppress. A message the channel rejected did not
    inform anyone, so the next scheduler pass must try again."""
    calls = {"n": 0}

    class Failing:
        configured = True

        async def send(self, title: str, body: str) -> bool:
            calls["n"] += 1
            return False

    assert await notify_if_new(db, Failing(), "weekly", "", "2026-W49", "T", "B") is False  # ty: ignore[invalid-argument-type]
    assert await notify_if_new(db, Failing(), "weekly", "", "2026-W49", "T", "B") is False  # ty: ignore[invalid-argument-type]
    assert calls["n"] == 2

    rows = await db.fetch_all("SELECT outcome, COUNT(*) AS n FROM notifications GROUP BY outcome")
    assert [tuple(row) for row in rows] == [("failed", 2)]


async def test_an_unconfigured_notifier_is_a_no_op(db: Database) -> None:
    class Silent:
        configured = False

        async def send(self, title: str, body: str) -> bool:
            raise AssertionError("must not be called")

    assert await notify_if_new(db, Silent(), "due_soon", "loan-1", "d", "T", "B") is False  # ty: ignore[invalid-argument-type]
    assert await db.fetch_all("SELECT 1 FROM notifications") == []
