"""The SQLite store: schema setup, upserts, sync logging, search and backup.

Adapters never touch SQL. They yield :class:`Meeting` objects and hand them
to :meth:`Store.sync`, which records the run in ``sync_runs`` whether it
succeeds or fails.
"""

from __future__ import annotations

import gzip
import json
import re
import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Optional

if TYPE_CHECKING:  # avoid a runtime import cycle with adapters.base
    from .adapters.base import MeetingSource


#: Database format version; must match PRAGMA user_version in schema.sql and SPEC.md.
SCHEMA_VERSION = 1


def canonical_utc(value: Optional[str]) -> Optional[str]:
    """Normalize an ISO-8601 timestamp to the archive's one format: ``YYYY-MM-DDTHH:MM:SS.fffZ``.

    Fixed width and always UTC, so timestamps from any provider sort and
    compare correctly as plain strings (see SPEC.md, "Timestamps").
    Date-only values become midnight UTC; values without an offset are taken as UTC.
    """
    if not value:
        return None
    ts = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    ts = ts.astimezone(timezone.utc)
    return ts.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond // 1000:03d}Z"


def utcnow() -> str:
    """Current time as an ISO-8601 UTC string, to the second."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Meeting:
    """A normalized meeting, independent of which note-taker recorded it."""

    source: str
    source_id: str
    title: str
    start_utc: str
    raw: dict                                    # provider record, stored verbatim
    end_utc: Optional[str] = None
    short_summary: str = ""
    summary: str = ""
    notes: str = ""
    tasks: str = ""
    transcript: str = ""
    url: Optional[str] = None
    incomplete: bool = False
    attendees: list[tuple[str, Optional[str]]] = field(default_factory=list)  # (email, name)
    tags: list[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        """Stable store id, ``'<source>:<source_id>'``."""
        return f"{self.source}:{self.source_id}"


@dataclass
class SyncResult:
    """Counts from one :meth:`Store.sync` run."""

    seen: int = 0
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0


class Store:
    """A meeting archive backed by a single SQLite file."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        # Rollback journal rather than WAL: the archive stays one self-contained
        # file, which is what you want for copying, syncing and backing up.
        self.db.execute("PRAGMA journal_mode = DELETE")
        # Never write to (or silently re-stamp) an archive made by a newer version.
        found = self.db.execute("PRAGMA user_version").fetchone()[0]
        if found > SCHEMA_VERSION:
            self.db.close()
            raise RuntimeError(f"{self.path} uses schema version {found}; this version of "
                               f"meeting-archive understands up to {SCHEMA_VERSION}. Upgrade it.")
        schema = resources.files("meeting_archive").joinpath("schema.sql").read_text()
        self.db.executescript(schema)

    def close(self) -> None:
        """Close the underlying connection."""
        self.db.close()

    # -- writing -------------------------------------------------------------

    def upsert(self, m: Meeting) -> str:
        """Insert or update one meeting; returns 'inserted', 'updated' or 'unchanged'.

        A meeting counts as unchanged when its raw provider record is identical
        to what is stored, so re-running an import is cheap and idempotent.
        """
        raw = json.dumps(m.raw, ensure_ascii=False, sort_keys=True)
        row = self.db.execute("SELECT raw_json FROM meetings WHERE id = ?", (m.id,)).fetchone()
        if row and row["raw_json"] == raw:
            return "unchanged"
        now = utcnow()
        start, end = canonical_utc(m.start_utc), canonical_utc(m.end_utc)
        self.db.execute(
            """INSERT INTO meetings (id, source, source_id, title, start_utc, end_utc,
                   short_summary, summary, notes, tasks, transcript, url, incomplete,
                   raw_json, imported_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                   title=excluded.title, start_utc=excluded.start_utc,
                   end_utc=excluded.end_utc, short_summary=excluded.short_summary,
                   summary=excluded.summary, notes=excluded.notes, tasks=excluded.tasks,
                   transcript=excluded.transcript, url=excluded.url,
                   incomplete=excluded.incomplete, raw_json=excluded.raw_json,
                   updated_at=excluded.updated_at""",
            (m.id, m.source, m.source_id, m.title, start, end,
             m.short_summary, m.summary, m.notes, m.tasks, m.transcript, m.url,
             int(m.incomplete), raw, now, now),
        )
        # Child rows are simply replaced whenever the meeting changes.
        self.db.execute("DELETE FROM attendees WHERE meeting_id = ?", (m.id,))
        self.db.executemany(
            "INSERT OR IGNORE INTO attendees (meeting_id, email, name) VALUES (?,?,?)",
            [(m.id, email, name) for email, name in m.attendees],
        )
        self.db.execute("DELETE FROM tags WHERE meeting_id = ?", (m.id,))
        self.db.executemany(
            "INSERT OR IGNORE INTO tags (meeting_id, tag) VALUES (?,?)",
            [(m.id, t) for t in m.tags],
        )
        return "updated" if row else "inserted"

    def sync(self, source: str, meetings: Iterable[Meeting], detail: str = "") -> SyncResult:
        """Upsert meetings in one transaction and log the run in ``sync_runs``.

        If the adapter raises midway, nothing from this run is kept and the
        failure is still recorded, so ``status`` can report it.
        """
        result = SyncResult()
        started = utcnow()
        status = "error"
        try:
            with self.db:
                for m in meetings:
                    result.seen += 1
                    outcome = self.upsert(m)
                    setattr(result, outcome, getattr(result, outcome) + 1)
            status = "ok"
        except Exception as exc:
            detail = f"{detail} {exc!r}".strip()
            raise
        finally:
            with self.db:
                self.db.execute(
                    """INSERT INTO sync_runs (source, started_at, finished_at, status,
                           seen, inserted, updated, detail) VALUES (?,?,?,?,?,?,?,?)""",
                    (source, started, utcnow(), status, result.seen,
                     result.inserted, result.updated, detail or None),
                )
        return result

    def sync_from(self, source: "MeetingSource", since: Optional[str] = None) -> SyncResult:
        """Pull from any :class:`MeetingSource` adapter and archive the result.

        This is the Adapter pattern's Client side: the store depends only on
        the Target interface, never on a particular provider.
        """
        return self.sync(source.name, source.meetings(since=since), detail=source.describe())

    # -- reading -------------------------------------------------------------

    def last_ok_sync(self, source: str) -> Optional[str]:
        """Start time of the most recent successful run for a source, if any."""
        row = self.db.execute(
            "SELECT max(started_at) FROM sync_runs WHERE source = ? AND status = 'ok'",
            (source,),
        ).fetchone()
        return row[0]

    def search(self, query: str, limit: int = 20) -> list[sqlite3.Row]:
        """Full-text search; returns rows with id, start_utc, title and a snippet.

        ``query`` uses SQLite FTS5 syntax: words, "exact phrases", OR, NOT,
        prefix* and column filters like ``title:budget``.
        """
        return self.db.execute(
            """SELECT m.id, m.start_utc, m.title,
                      snippet(meetings_fts, -1, '[', ']', ' … ', 12) AS snippet
               FROM meetings_fts JOIN meetings m ON m.rowid = meetings_fts.rowid
               WHERE meetings_fts MATCH ?
               ORDER BY rank LIMIT ?""",
            (query, limit),
        ).fetchall()

    def meetings(self) -> list[sqlite3.Row]:
        """All meetings, oldest first."""
        return self.db.execute("SELECT * FROM meetings ORDER BY start_utc").fetchall()

    def attendees_of(self, meeting_id: str) -> list[sqlite3.Row]:
        """Attendees of one meeting."""
        return self.db.execute(
            "SELECT email, name FROM attendees WHERE meeting_id = ? ORDER BY email",
            (meeting_id,),
        ).fetchall()

    def tags_of(self, meeting_id: str) -> list[str]:
        """Tags of one meeting."""
        return [r[0] for r in self.db.execute(
            "SELECT tag FROM tags WHERE meeting_id = ? ORDER BY tag", (meeting_id,))]

    def stats(self) -> list[sqlite3.Row]:
        """Per-source totals and sync health.

        Built from ``sync_runs`` as well as ``meetings``, so a source that has
        synced but archived nothing yet (or keeps failing) is still reported.
        """
        return self.db.execute(
            """WITH sources AS (SELECT source FROM sync_runs UNION SELECT source FROM meetings)
               SELECT s.source,
                      (SELECT count(*) FROM meetings m WHERE m.source = s.source) AS meetings,
                      (SELECT coalesce(sum(incomplete), 0) FROM meetings m WHERE m.source = s.source) AS incomplete,
                      (SELECT min(start_utc) FROM meetings m WHERE m.source = s.source) AS first,
                      (SELECT max(start_utc) FROM meetings m WHERE m.source = s.source) AS last,
                      (SELECT started_at FROM sync_runs r WHERE r.source = s.source
                       ORDER BY r.id DESC LIMIT 1) AS last_run,
                      (SELECT status FROM sync_runs r WHERE r.source = s.source
                       ORDER BY r.id DESC LIMIT 1) AS last_status,
                      (SELECT max(started_at) FROM sync_runs r WHERE r.source = s.source
                       AND r.status = 'ok') AS last_ok
               FROM sources s ORDER BY s.source"""
        ).fetchall()

    # -- maintenance ---------------------------------------------------------

    def backup(self, dest_dir: str | Path, daily: int = 7, weekly: int = 4,
               monthly: int = 12, compress: bool = True) -> Path:
        """Write a verified, dated, compressed snapshot into ``dest_dir`` and prune old ones.

        - ``VACUUM INTO`` produces a consistent copy even while another process
          (e.g. an MCP refresh) is writing; a plain file copy could catch the
          database mid-write and silently produce a corrupt backup.
        - The snapshot is built next to the live database, checked with
          ``PRAGMA integrity_check``, gzipped (text compresses ~2.5x), and only
          then moved into ``dest_dir`` in one step, so a syncing folder (Google
          Drive, Dropbox, iCloud) never sees a partial or unverified file.
        - Retention keeps the newest snapshot of each of the last ``daily`` days,
          ``weekly`` ISO weeks and ``monthly`` months (see :func:`snapshots_to_keep`).
          Only files named ``<stem>-YYYYMMDD-HHMMSS.db[.gz]`` are ever pruned,
          and only after the new snapshot is in place.

        Restore with ``gunzip -c SNAPSHOT.db.gz > meetings.db``.
        """
        dest = Path(dest_dir).expanduser()
        dest.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        name = f"{self.path.stem}-{stamp}.db" + (".gz" if compress else "")
        staging = self.path.with_name(f".{self.path.stem}-{stamp}.db.partial")
        staged_gz = staging.with_name(staging.name + ".gz")
        for leftover in (staging, staged_gz):
            leftover.unlink(missing_ok=True)
        try:
            self.db.execute("VACUUM INTO ?", (str(staging),))
            check = sqlite3.connect(staging)
            try:
                result = check.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                check.close()
            if result != "ok":
                raise RuntimeError(f"backup failed integrity check: {result}")
            ready = staging
            if compress:
                with open(staging, "rb") as src, gzip.open(staged_gz, "wb", compresslevel=6) as out:
                    shutil.copyfileobj(src, out, 1024 * 1024)
                ready = staged_gz
            target = dest / name
            shutil.move(str(ready), str(target))  # rename, or copy+delete across volumes
        finally:
            for leftover in (staging, staged_gz):
                leftover.unlink(missing_ok=True)

        existing = {}
        for f in dest.iterdir():
            m = SNAPSHOT_RE.match(f.name)
            if m and m.group(1) == self.path.stem:
                existing[f] = datetime.strptime(m.group(2), "%Y%m%d-%H%M%S")
        keep = snapshots_to_keep(existing, daily, weekly, monthly)
        for f in existing:
            if f not in keep:
                f.unlink()
        return target


SNAPSHOT_RE = re.compile(r"^(.+)-(\d{8}-\d{6})\.db(?:\.gz)?$")


def snapshots_to_keep(snapshots: dict, daily: int = 7, weekly: int = 4, monthly: int = 12) -> set:
    """Pick which snapshots to retain: grandfather-father-son rotation.

    ``snapshots`` maps any key (e.g. a path) to its timestamp. Keeps the newest
    snapshot in each of the ``daily`` most recent days, ``weekly`` most recent
    ISO weeks and ``monthly`` most recent months that have snapshots, plus the
    newest snapshot overall. Periods without snapshots don't use up a slot, so
    a Mac that was off for a week loses nothing.
    """
    newest_first = sorted(snapshots, key=snapshots.get, reverse=True)
    keep = set(newest_first[:1])
    for count, period in ((daily, lambda t: t.date()),
                          (weekly, lambda t: t.isocalendar()[:2]),
                          (monthly, lambda t: (t.year, t.month))):
        seen = []
        for key in newest_first:
            p = period(snapshots[key])
            if p not in seen:
                if len(seen) >= count:
                    break
                seen.append(p)
                keep.add(key)
    return keep
