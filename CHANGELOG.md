# Changelog


## v0.4.0 — 2026-12-19


- Failures used to be silent by design of omission: a refused extension
  lived only in the attempt ledger, a failed poll only in the log, and an
  extension the library made on its own only in the renewals table. All
  three now announce through the same apprise ledger — *Verlängerung
  fehlgeschlagen* per (loan, error), *Poll … fehlgeschlagen* once per
  account per day, and *Leihung verlängert* per (loan, new due date), so a
  rebuild that replays the observations does not re-announce. Migration 0008
  widens the notification `kind` check for the three new kinds.
- Thirty books went overdue without a single message: the daily reminder
  only covered loans that could no longer be extended, and it deduped on the
  due date, so a renewable loan — or one whose date moved while the job was
  off — could pass its due date in silence. The reminder now covers every
  open loan inside the window and dedupes on the calendar day, and a
  separate daily overdue alert announces every loan already past its due
  date until it is returned, with an explicitly *überfällig* title and body.
  Migration 0007 widens the notification `kind` check accordingly; the time
  is configurable as `notify_overdue_time` / `services.bib-tracker.notify.overdueTime`.
- Being asked about a magazine returned last spring is not a prompt anyone
  answers. The rate queue now honours two operator settings — how far back a
  return may still come up, and which media classes appear at all — on a
  Bewertung card beside the Automatik card on `/settings`, each form owning
  its keys so one save cannot zero the other's checkboxes. The sidebar badge
  and the queue read the same effective values, an unknown class or an
  out-of-range window is refused without storing anything, and nothing ticked
  means every class rather than none. NixOS declares them as
  `services.bib-tracker.rating.{backlogDays,classes}`; the DB override wins
  over the file, as everywhere else.
- The loan that cannot be extended is the one that quietly goes overdue. The
  Automatik card on `/settings` renews those — loans the OPAC refuses outright
  or whose renewal quota is exhausted — once they fall within the threshold,
  and reminds through [apprise](https://github.com/caronc/apprise) (a daily
  due-soon notice plus an optional Sunday digest for the following week). The
  library is asked once per (loan, due date): the attempt row is the retry
  token, so a refusal is not re-asked until the date actually moved, and a
  success re-polls instead of guessing the new date. Reminders dedup the same
  way, in a table rather than in scheduler memory, so a restart does not
  re-announce yesterday. NixOS gains `services.bib-tracker.notify` with an
  `appriseUrlFile` loaded as a systemd credential; *Test senden* on the card
  proves the channel without editing config.
- The rate page drives itself: rating a work loads the next card in a view
  transition, so answering the queue is one keystroke per title and never
  waits on a click. The card shows the cover beside the title, as the detail
  view does — at its width, and served as the uncompressed original bytes (a
  new `orig` image variant; covers stored earlier fall back to the largest
  WebP until *Cover neu laden* backfills) — capped at the height of the text
  beside it so the queue stays one screenful, while small screens keep the
  narrow fixed cover column — recognising a book by its spine is the whole
  point of being asked about it. Skipping stays a pass-over, not an answer: a
  skipped work keeps its place, comes back once the rest of the queue is
  rated, flagged
  *erneut*, and — held in session storage now — stays skipped across a page
  reload instead of landing in front of you again. "Alle Medien bewertet"
  therefore means rated or dismissed, never "the last card was skipped". The
  counter moved into the card so it swaps with it. The card also carries the
  media page's own note box — one `ratings.review`, one endpoint, edited from
  either place — so a thought about a returned work is written down while the
  queue has it on screen, without leaving the page. It carries the price box
  too — the media page's own form, so a figure you remember while rating the
  book goes in there and then; saving it swaps the box in place and does not
  answer the queue.
- "How long is this borrowed" is now the whole story, not the last row of
  it. A missed poll splits one continuous possession into several loans rows,
  and every duration on screen was computed per row — a copy kept since
  October reported eleven days. The rate card and the media page answer from
  `v_media_borrow_totals`, the union of a work's intervals: touching or
  overlapping periods merge into one episode, real gaps are summed separately
  and counted as *(n Episoden)*. Open loans count to today, per-loan tables
  keep their row-local figures — there a row is one loan, and the dashboard
  return feed reports single return events.

## v0.3.0 — 2026-10-06

Prices and covers now come from the shops that actually stock the work, and
the operator gets a surface to drive the backfills that a long-lived database
inevitably needs.

- Six shop front-ends — Buchkatalog.de, Thalia, Amazon.de, buch7.de,
  Lehmanns.de, eBook.de — join the price ladder beside the catalogues
  (VLB/DNB/Google Books). Each is queried by ISBN and by title, every answer
  is stored, and the price field names its source ("Listenpreis von
  buch7.de"); the alternatives show beside it, subdued. A bot wall is its own
  outcome, so "Thalia blocks us" and "Thalia has nothing" stay distinguishable.
- `lookup_probes`: one row per (work, provider, purpose) is the no-retry
  mechanism — a probed source is not asked again, a blocked or errored one
  retries after `price_retry_days`. When nothing answered at all, the UI says
  *keine Quelle gefunden* instead of pretending.
- Covers fall back to a prioritised image-provider list when the OPAC gave
  none; shops never fill bibliographic fields, only price and cover.
- `bib-tracker-lookup ISBN`: the same provider code as a CLI probe tool
  (`--json`, `--provider`, `--fresh`), no database writes.
- `/settings`: database size, completeness, HTTP cache, the probe ledger by
  outcome, and every configured provider marked by whether it can answer —
  a missing key or cookie is shown, not silently skipped. The Wartung card
  runs the backfills one task at a time: re-search prices/covers, re-enrich,
  reload covers after a parser fix, rebuild the history, VACUUM. A work's
  page carries the same actions at one-work scope.
- A failed HTMX request surfaces as a toast; a second maintenance press while
  busy is refused, visibly.
- The version lives in `bib_tracker.__version__`; pyproject, package.nix,
  `/healthz` and the footer read the same line.
- Version formatting follows German rules (`233,5 kB`, dates `06.10.2026`).

Pins ha_stadtbibliothek v1.4.2. Gate: 311 unit tests, Playwright e2e suite,
ruff, mypy strict, NixOS VM test — all green.

## v0.2.0 — 2026-10-05

Stuttgart login works against the current aDIS. Pins ha_stadtbibliothek
v1.4.2 (button clicks by label, JS-driven Ausleihen navigation) and syncs the
recorded OPAC fixtures to the 2026-10-05 captures.
