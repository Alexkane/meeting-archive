"""The SQLite store: schema setup, upserts, sync logging, search and backup.

Adapters never touch SQL. They yield :class:`Meeting` objects and hand them
to :meth:`Store.sync`, which records the run in ``sync_runs`` whether it
succeeds or fails.
"""

from __future__ import annotations

import errno
import gzip
import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Optional

if TYPE_CHECKING:  # avoid a runtime import cycle with adapters.base
    from .adapters.base import MeetingSource


#: Database format version; must match PRAGMA user_version in schema.sql and SPEC.md.
SCHEMA_VERSION = 1
#: Every table schema.sql creates. A file is only treated as an archive (to
#: open, or to restore from) if it has all of them.
TABLES = frozenset({"meetings", "attendees", "tags", "meetings_fts", "sync_runs"})
#: Half-made files older than this belong to a run that died; see `_sweep_abandoned`.
ABANDONED_AFTER = 86_400


class NotAnArchive(RuntimeError):
    """The file is a database, or was meant to be one, but not a meeting archive."""


def storable(text: Optional[str]) -> Optional[str]:
    """Replace lone UTF-16 surrogates with U+FFFD so SQLite will take the text.

    JSON may escape half of a surrogate pair on its own (``"\\ud83d"``), and
    ``json.loads`` passes it through as a string no UTF-8 encoder accepts.
    One such character in one note made every insert raise, and with it every
    later sync of that source, for good.
    """
    if text is None:
        return None
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _private(path: Path) -> None:
    """Owner read/write only. Best effort: some network and FAT volumes refuse."""
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _flush(path: Path) -> None:
    """Force a file (or a folder's list of names) onto the disk. Best effort."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def inspect_archive(path: Path) -> int:
    """Check that ``path`` is a sound meeting archive; returns how many meetings it holds.

    ``PRAGMA integrity_check`` alone is not enough to restore from: an empty
    file passes it, and so does any other program's SQLite database.
    """
    try:
        check = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise NotAnArchive(f"backup failed integrity check: {exc}") from exc
    try:
        result = check.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise NotAnArchive(f"backup failed integrity check: {result}")
        version = check.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise NotAnArchive(f"{path} uses schema version {version}; this version of "
                               f"meeting-archive understands up to {SCHEMA_VERSION}. Upgrade it.")
        tables = {r[0] for r in check.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if version != SCHEMA_VERSION or not TABLES <= tables:
            raise NotAnArchive(f"{Path(path).name} is not a meeting-archive backup")
        return check.execute("SELECT count(*) FROM meetings").fetchone()[0]
    except sqlite3.Error as exc:
        raise NotAnArchive(f"backup failed integrity check: {exc}") from exc
    finally:
        check.close()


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
    #: ``(id, why)`` for each record that could not be fetched, translated or
    #: stored. The rest of the run is kept (SPEC §5.1).
    skipped: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class Restored:
    """What :meth:`Store.restore` did."""

    safety_copy: Path
    meetings: int
    previous_meetings: int


def skipped_note(skipped: list[tuple[str, str]]) -> str:
    """The part of ``sync_runs.detail`` that names skipped records (SPEC §5.1)."""
    if not skipped:
        return ""
    shown = "; ".join(f"{i} ({why})" for i, why in skipped[:10])
    more = f"; and {len(skipped) - 10} more" if len(skipped) > 10 else ""
    return f"skipped {len(skipped)}: {shown}{more}"


class Store:
    """A meeting archive backed by a single SQLite file."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        is_new = not self.path.exists()
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        # Never write to (or silently re-stamp) an archive made by a newer
        # version. Checked before anything that writes: setting the journal
        # mode first, as this once did, already rewrites the header of a WAL
        # file from some future version.
        found = self.db.execute("PRAGMA user_version").fetchone()[0]
        if found > SCHEMA_VERSION:
            self.db.close()
            raise RuntimeError(f"{self.path} uses schema version {found}; this version of "
                               f"meeting-archive understands up to {SCHEMA_VERSION}. Upgrade it.")
        tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        # Another program's database (--db pointed at the wrong file) is
        # version 0 like a new file, but it is not empty. Without this it
        # would be stamped as an archive and have these tables added to it.
        if found == 0 and tables and "meetings" not in tables:
            self.db.close()
            raise NotAnArchive(f"{self.path} is a database, but not a meeting archive. "
                               "Nothing in it was changed.")
        # Every transcript is in this file, and SQLite creates it readable by
        # every account on the machine. Only a file made here is narrowed: an
        # existing archive's permissions are its owner's decision.
        if is_new:
            _private(self.path)
        self.db.execute("PRAGMA foreign_keys = ON")
        # Rollback journal rather than WAL: the archive stays one self-contained
        # file, which is what you want for copying, syncing and backing up.
        self.db.execute("PRAGMA journal_mode = DELETE")
        # Only a new or unfinished file needs the schema. Run on every open, it
        # takes the write lock each time just to set user_version to what it
        # already is, so `status` or `search` would wait on (or time out
        # against) whichever process is mid-sync.
        if found != SCHEMA_VERSION or not TABLES <= tables:
            schema = resources.files("meeting_archive").joinpath("schema.sql").read_text()
            # One transaction. The script sets the version FIRST, so run bare
            # and interrupted it leaves a file that claims to be complete and
            # has no tables.
            try:
                self.db.executescript("BEGIN IMMEDIATE;\n" + schema + "\nCOMMIT;")
            except BaseException:
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                raise

    def close(self) -> None:
        """Close the underlying connection."""
        self.db.close()

    # -- writing -------------------------------------------------------------

    def upsert(self, m: Meeting) -> str:
        """Insert or update one meeting; returns 'inserted', 'updated' or 'unchanged'.

        A meeting counts as unchanged when its raw provider record is identical
        to what is stored, so re-running an import is cheap and idempotent.
        """
        raw = storable(json.dumps(m.raw, ensure_ascii=False, sort_keys=True))
        row = self.db.execute("SELECT raw_json FROM meetings WHERE id = ?", (m.id,)).fetchone()
        if row and row["raw_json"] == raw:
            return "unchanged"
        now = utcnow()
        start, end = canonical_utc(m.start_utc), canonical_utc(m.end_utc)
        if start is None:
            raise ValueError(f"{m.start_utc!r} is not a timestamp the archive can store")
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
                   incomplete=max(incomplete, excluded.incomplete), raw_json=excluded.raw_json,
                   updated_at=excluded.updated_at""",
            # `incomplete` only ever goes up here (SPEC §3.2). It is not part
            # of the raw record, so a provider editing a title would otherwise
            # quietly clear a flag the user set to say "this was cut short".
            (m.id, m.source, m.source_id, storable(m.title), start, end,
             storable(m.short_summary), storable(m.summary), storable(m.notes), storable(m.tasks),
             storable(m.transcript), m.url, int(m.incomplete), raw, now, now),
        )
        # Child rows are simply replaced whenever the meeting changes.
        self.db.execute("DELETE FROM attendees WHERE meeting_id = ?", (m.id,))
        self.db.executemany(
            "INSERT OR IGNORE INTO attendees (meeting_id, email, name) VALUES (?,?,?)",
            [(m.id, storable(email), storable(name)) for email, name in m.attendees],
        )
        self.db.execute("DELETE FROM tags WHERE meeting_id = ?", (m.id,))
        self.db.executemany(
            "INSERT OR IGNORE INTO tags (meeting_id, tag) VALUES (?,?)",
            [(m.id, storable(t)) for t in m.tags],
        )
        return "updated" if row else "inserted"

    def mark_incomplete(self, source: str, source_ids: Iterable[str]) -> int:
        """Set ``incomplete`` on meetings the provider shortened; returns how many rows changed.

        A direct update, not a re-import with the ids: ``incomplete`` is not
        part of the raw record, so re-importing an already archived meeting
        counts as unchanged and would leave the flag as it was.
        """
        changed = 0
        with self.db:
            for source_id in source_ids:
                changed += self.db.execute(
                    "UPDATE meetings SET incomplete = 1, updated_at = ? WHERE id = ? AND incomplete = 0",
                    (utcnow(), f"{source}:{source_id}")).rowcount
        return changed

    def sync(self, source: str, meetings: Iterable[Meeting], detail: str = "",
             skipped: Optional[list[tuple[str, str]]] = None) -> SyncResult:
        """Upsert meetings in one transaction and log the run in ``sync_runs``.

        ``meetings`` is read to its end BEFORE the transaction opens. An
        adapter fetches as it yields, so reading inside the transaction (as
        this once did) held the write lock on the archive across every network
        request of a sync, locking out the other processes that share the file
        for as long as the provider took.

        If the adapter raises, nothing from this run is kept and the failure
        is still recorded, so ``status`` can report it. One record that cannot
        be stored is different: it is skipped and named in the run's detail,
        and the rest are kept (SPEC §5.1). ``skipped`` is the list the adapter
        fills in as it goes with records it could not fetch or translate.
        """
        result = SyncResult()
        started = utcnow()
        status = "error"
        try:
            batch = list(meetings)
            if skipped:
                result.skipped.extend(skipped)
            with self.db:
                # IMMEDIATE takes the write lock up front. A deferred
                # transaction reads first and upgrades later, and two processes
                # doing that at once deadlock: SQLite fails one with "database
                # is locked" without waiting out the busy timeout.
                self.db.execute("BEGIN IMMEDIATE")
                for m in batch:
                    result.seen += 1
                    try:
                        outcome = self.upsert(m)
                    except (ValueError, TypeError, sqlite3.IntegrityError) as exc:
                        result.skipped.append((m.id, str(exc)))
                        continue
                    setattr(result, outcome, getattr(result, outcome) + 1)
            status = "ok"
        except Exception as exc:
            detail = f"{detail} {exc!r}".strip()
            raise
        finally:
            if status == "ok":
                detail = f"{detail} {skipped_note(result.skipped)}".strip()
            with self.db:
                self.db.execute(
                    """INSERT INTO sync_runs (source, started_at, finished_at, status,
                           seen, inserted, updated, detail) VALUES (?,?,?,?,?,?,?,?)""",
                    (source, started, utcnow(), status, result.seen,
                     result.inserted, result.updated, storable(detail) or None),
                )
        return result

    def sync_from(self, source: "MeetingSource", since: Optional[str] = None) -> SyncResult:
        """Pull from any :class:`MeetingSource` adapter and archive the result.

        This is the Adapter pattern's Client side: the store depends only on
        the Target interface, never on a particular provider.
        """
        skipped = getattr(source, "skipped", None)
        if skipped is not None:
            skipped.clear()
        return self.sync(source.name, source.meetings(since=since), detail=source.describe(),
                         skipped=skipped)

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
               monthly: int = 12, compress: bool = True, now: Optional[datetime] = None) -> Path:
        """Write a verified, dated, compressed snapshot into ``dest_dir`` and prune old ones.

        - ``VACUUM INTO`` produces a consistent copy even while another process
          (e.g. an MCP refresh) is writing; a plain file copy could catch the
          database mid-write and silently produce a corrupt backup.
        - The snapshot is built next to the live database, checked, gzipped
          (text compresses ~2.5x), read back, and only then moved into
          ``dest_dir`` in one step, so a syncing folder (Google Drive, Dropbox,
          iCloud) never sees a partial or unverified file.
        - Retention keeps the newest snapshot of each of the last ``daily`` days,
          ``weekly`` ISO weeks and ``monthly`` months (see :func:`snapshots_to_keep`),
          and always the one just written. Only files named
          ``<stem>-YYYYMMDD-HHMMSS.db[.gz]`` are ever pruned, and only after
          the new snapshot is in place.

        Restore with :meth:`restore` (``meeting-archive restore SNAPSHOT``).
        """
        dest = Path(dest_dir).expanduser()
        dest.mkdir(parents=True, exist_ok=True)
        stem = self.path.stem
        # A run that was killed leaves its half-made copy behind, as large as
        # the archive, and nothing else ever looks at these hidden files.
        _sweep_abandoned(self.path.parent, stem)
        _sweep_abandoned(dest, stem)
        stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M%S")
        name = f"{stem}-{stamp}.db" + (".gz" if compress else "")
        # A private folder, unique per run. Private, because SQLite creates the
        # copy readable by every account and it stays so for as long as the
        # copy takes. Unique, because two backups started in the same second
        # (the nightly job and one by hand) would otherwise each delete the
        # other's half-made file.
        work = _private_folder(self.path.parent, f".{stem}-{stamp}-{uuid.uuid4().hex[:8]}.partial")
        try:
            staging = work / f"{stem}.db"
            self.db.execute("VACUUM INTO ?", (str(staging),))
            _private(staging)
            inspect_archive(staging)
            ready = staging
            if compress:
                staged_gz = work / f"{stem}.db.gz"
                with open(os.open(staged_gz, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as raw, \
                        gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=6, mtime=0) as out, \
                        open(staging, "rb") as src:
                    shutil.copyfileobj(src, out, 1024 * 1024)
                # The database check above was on the uncompressed copy. This
                # reads the file that is actually kept back through to its
                # checksum, so a compressor that failed quietly (a full disk)
                # can't leave a broken snapshot as the newest one while older
                # ones are pruned.
                try:
                    with gzip.open(staged_gz, "rb") as back:
                        while back.read(1024 * 1024):
                            pass
                except (OSError, EOFError) as exc:
                    raise RuntimeError(f"the compressed snapshot didn't read back correctly: {exc}") from exc
                ready = staged_gz
            _flush(ready)
            target = dest / name
            _move_into_place(ready, target)
            _flush(dest)
        finally:
            shutil.rmtree(work, ignore_errors=True)

        existing = snapshots(dest, stem)
        # The file just written is kept whatever the dates say. With the clock
        # set back its stamp is older than every other snapshot's, and rotation
        # alone would delete it the moment it was made.
        keep = snapshots_to_keep(existing, daily, weekly, monthly) | {target}
        for f in existing:
            if f not in keep:
                try:
                    f.unlink()
                except OSError:
                    pass  # the backup itself succeeded; offered for pruning again tomorrow
        return target

    def restore(self, snapshot: str | Path, now: Optional[datetime] = None) -> Restored:
        """Replace the archive's content with a snapshot's, after a safety copy.

        - The content is replaced **in place**, through SQLite's backup API.
          Writing a new file over the path (``gunzip -c SNAPSHOT > meetings.db``,
          which this project once documented) pulls the file out from under
          every process that has it open: an MCP server or the Mac app goes on
          reading and writing the old file, and what it archives afterwards is
          lost without an error anywhere.
        - The snapshot must be a sound meeting archive (:func:`inspect_archive`),
          and one with no meetings never replaces one that has some.
        - The current archive is first copied to
          ``<stem>-before-restore-<stamp>.db`` beside it, byte for byte, under
          an exclusive lock. Not ``VACUUM INTO``: that refuses a damaged
          archive, and a damaged archive is the commonest reason to restore.
          The lock is let go between the copy and the restore (Python's
          ``backup`` takes its own), so a writer already waiting can slip one
          commit in between; a sync's is fetched again by the next sync,
          because the restored archive's run log is older.
        """
        snapshot = Path(snapshot).expanduser()
        if not snapshot.is_file():
            raise FileNotFoundError(f"no snapshot at {snapshot}")
        stem, folder = self.path.stem, self.path.parent
        stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M%S")
        work = _private_folder(folder, f".{stem}-restore-{stamp}-{uuid.uuid4().hex[:8]}.partial")
        safety: Optional[Path] = None
        try:
            staging = work / f"{stem}.db"
            with open(os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
                with open(snapshot, "rb") as peek:
                    gzipped = peek.read(2) == b"\x1f\x8b"
                try:
                    with (gzip.open(snapshot, "rb") if gzipped else open(snapshot, "rb")) as src:
                        shutil.copyfileobj(src, out, 1024 * 1024)
                except (OSError, EOFError) as exc:
                    raise NotAnArchive(f"{snapshot.name} is damaged and can't be unpacked") from exc
            incoming = inspect_archive(staging)
            try:
                current = self.db.execute("SELECT count(*) FROM meetings").fetchone()[0]
            except sqlite3.Error:
                current = 0  # too damaged to count; anything sound is an improvement
            if incoming == 0 and current > 0:
                raise NotAnArchive(f"that backup has no meetings in it, and the archive has {current}. "
                                   "It was left alone.")

            safety = folder / f"{stem}-before-restore-{stamp}.db"
            n = 2
            while safety.exists():  # two restores in one second must not overwrite the first copy
                safety = folder / f"{stem}-before-restore-{stamp}-{n}.db"
                n += 1
            self.db.execute("BEGIN EXCLUSIVE")
            try:
                shutil.copyfile(self.path, safety)
                _private(safety)
                if safety.stat().st_size != self.path.stat().st_size:
                    raise OSError("couldn't make a safety copy of the archive (is the disk full?)")
                _flush(safety)
            finally:
                self.db.execute("ROLLBACK")
            source = sqlite3.connect(f"{staging.resolve().as_uri()}?mode=ro", uri=True)
            try:
                source.backup(self.db)
            finally:
                source.close()
        except BaseException:
            # Nothing was replaced, so the copy is only a duplicate of the
            # archive; left behind it would read as evidence of a restore.
            if safety is not None:
                safety.unlink(missing_ok=True)
            raise
        finally:
            shutil.rmtree(work, ignore_errors=True)
        self.db.execute("PRAGMA journal_mode = DELETE")
        # The search index is separate tables that integrity_check doesn't
        # compare with the text they index. Rebuilt only if it disagrees.
        try:
            with self.db:
                self.db.execute("INSERT INTO meetings_fts(meetings_fts) VALUES('integrity-check')")
        except sqlite3.Error:
            with self.db:
                self.db.execute("INSERT INTO meetings_fts(meetings_fts) VALUES('rebuild')")
        return Restored(safety_copy=safety, meetings=incoming, previous_meetings=current)


def _private_folder(parent: Path, name: str) -> Path:
    """A hidden, owner-only folder for half-made files; `_sweep_abandoned` knows the name."""
    work = parent / name
    work.mkdir(mode=0o700)
    return work


def _sweep_abandoned(folder: Path, stem: str, now: Optional[float] = None) -> None:
    """Remove half-made files (``.<stem>….partial…``) that no run can still be writing."""
    now = time.time() if now is None else now
    try:
        entries = list(folder.iterdir())
    except OSError:
        return
    for entry in entries:
        if not (entry.name.startswith(f".{stem}") and ".partial" in entry.name):
            continue
        try:
            if now - entry.stat().st_mtime <= ABANDONED_AFTER:
                continue
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink()
        except OSError:
            pass


def _move_into_place(source: Path, target: Path) -> None:
    """Move a finished snapshot into the destination in one step (SPEC §9, step 4).

    ``shutil.move`` copies straight to the final name when the destination is
    on another volume, which shows a sync client a growing file under a
    snapshot's name, and leaves a truncated one there if the copy is cut
    short: pruning then counts on a snapshot that can't be restored.
    """
    try:
        os.rename(source, target)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    hidden = target.with_name(f".{target.name}.partial")
    hidden.unlink(missing_ok=True)
    try:
        shutil.copyfile(source, hidden)
        if hidden.stat().st_size != source.stat().st_size:
            raise OSError("couldn't write to the backup folder: the copy came out short (is it full?)")
        _private(hidden)
        _flush(hidden)
        os.replace(hidden, target)
    finally:
        hidden.unlink(missing_ok=True)


def snapshots(folder: Path, stem: str) -> dict:
    """Snapshots of the archive named ``stem`` in ``folder``, with the time in each name."""
    found = {}
    for f in folder.iterdir():
        m = SNAPSHOT_RE.match(f.name)
        if m and m.group(1) == stem:
            try:
                found[f] = datetime.strptime(m.group(2), "%Y%m%d-%H%M%S")
            except ValueError:
                continue  # 20261345-999999 has the right shape and is not a date; not ours to prune
    return found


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
