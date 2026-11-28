"""Tests for the SQLite store: idempotent sync, search, failure logging, backup."""
import gzip
import sqlite3
from datetime import datetime, timedelta

import pytest

from meeting_archive.adapters.base import MeetingSource
from meeting_archive.adapters.jamie_csv import JamieCsvAdapter, JamieExport
from meeting_archive.store import Meeting, canonical_utc, snapshots_to_keep


def test_sync_is_idempotent(store, jamie_csv):
    src = JamieCsvAdapter(JamieExport(jamie_csv))
    first = store.sync_from(src)
    second = store.sync_from(src)
    assert (first.inserted, first.updated) == (3, 0)
    assert (second.inserted, second.updated, second.unchanged) == (0, 0, 3)
    assert store.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_changed_meeting_is_updated_and_reindexed(store):
    def m(text):
        return Meeting(source="t", source_id="1", title="T", start_utc="2026-01-01T00:00:00Z",
                       raw={"text": text}, transcript=text, attendees=[("a@b.c", None)])
    store.sync("t", [m("alpha words")])
    r = store.sync("t", [m("beta words")])
    assert r.updated == 1
    assert store.search("beta") and not store.search("alpha")


def test_search_and_attendees(store, jamie_csv):
    store.sync_from(JamieCsvAdapter(JamieExport(jamie_csv)))
    hits = store.search("budget")
    assert {h["id"] for h in hits} == {"jamie:abc123def456"}
    emails = [a["email"] for a in store.attendees_of("jamie:abc123def456")]
    assert emails == ["pat@example.com", "sam@example.org"]


class Broken(MeetingSource):
    """A source that fails midway, to check nothing partial is kept."""
    name = "broken"

    def meetings(self, since=None):
        yield Meeting(source="broken", source_id="1", title="x",
                      start_utc="2026-01-01T00:00:00Z", raw={})
        raise RuntimeError("provider went away")


def test_failed_sync_rolls_back_and_is_logged(store):
    with pytest.raises(RuntimeError):
        store.sync_from(Broken())
    assert store.db.execute("SELECT count(*) FROM meetings").fetchone()[0] == 0
    run = store.db.execute("SELECT status, detail FROM sync_runs").fetchone()
    assert run["status"] == "error" and "provider went away" in run["detail"]


def test_backup_is_compressed_verified_and_restorable(store, jamie_csv, tmp_path):
    store.sync_from(JamieCsvAdapter(JamieExport(jamie_csv)))
    target = store.backup(tmp_path / "bk")
    assert target.name.endswith(".db.gz")
    restored = tmp_path / "restored.db"
    restored.write_bytes(gzip.decompress(target.read_bytes()))
    db = sqlite3.connect(restored)
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert db.execute("SELECT count(*) FROM meetings").fetchone()[0] == 3
    plain = store.backup(tmp_path / "bk2", compress=False)
    assert plain.suffix == ".db"


def test_backup_prunes_only_its_own_snapshots(store, tmp_path):
    dest = tmp_path / "bk"
    dest.mkdir()
    for day in range(1, 21):  # 20 old daily snapshots, mixed formats
        (dest / f"meetings-202001{day:02d}-030000.db{'.gz' if day % 2 else ''}").write_bytes(b"x")
    (dest / "unrelated.db").write_bytes(b"keep me")
    (dest / "other-20200101-030000.db").write_bytes(b"different archive")
    store.backup(dest, daily=3, weekly=0, monthly=0)
    names = sorted(p.name for p in dest.iterdir())
    assert "unrelated.db" in names and "other-20200101-030000.db" in names
    assert len([n for n in names if n.startswith("meetings-")]) == 3   # new one + 2 newest old days


def test_retention_grandfather_father_son():
    start = datetime(2026, 1, 1, 3, 0)
    snaps = {i: start + timedelta(days=i) for i in range(400)}   # a snapshot every day for 400 days
    snaps["extra"] = start + timedelta(days=399, hours=5)        # two on the newest day
    keep = snapshots_to_keep(snaps, daily=7, weekly=4, monthly=12)
    kept_days = sorted({snaps[k].date() for k in keep})
    assert "extra" in keep and 399 not in keep                   # newest per day wins
    assert len(keep) <= 7 + 4 + 12
    assert kept_days[0] >= (start + timedelta(days=399 - 366)).date()  # spans ~a year
    # Gaps don't consume slots: 3 snapshots far apart are all kept as dailies.
    sparse = {"a": start, "b": start + timedelta(days=30), "c": start + timedelta(days=90)}
    assert snapshots_to_keep(sparse, daily=7, weekly=0, monthly=0) == {"a", "b", "c"}


def test_backup_leaves_no_partial_files(store, jamie_csv, tmp_path):
    store.sync_from(JamieCsvAdapter(JamieExport(jamie_csv)))
    store.backup(tmp_path / "bk")
    assert not [p for p in store.path.parent.iterdir() if ".partial" in p.name]
    assert [p.name.endswith(".db.gz") for p in (tmp_path / "bk").iterdir()] == [True]


def test_backup_is_consistent_while_another_connection_writes(store, jamie_csv, tmp_path):
    """An open, uncommitted write elsewhere must not leak into the snapshot."""
    store.sync_from(JamieCsvAdapter(JamieExport(jamie_csv)))
    other = sqlite3.connect(store.path, timeout=0)
    other.execute("BEGIN")
    other.execute("UPDATE meetings SET title = 'half-written'")
    try:
        target = store.backup(tmp_path / "bk")
    finally:
        other.rollback()
        other.close()
    restored = tmp_path / "restored.db"
    restored.write_bytes(gzip.decompress(target.read_bytes()))
    titles = {r[0] for r in sqlite3.connect(restored).execute("SELECT title FROM meetings")}
    assert "half-written" not in titles and len(titles) == 3


def test_timestamps_are_canonical():
    assert canonical_utc("2026-11-27T07:59:42.000Z") == "2026-11-27T07:59:42.000Z"   # Jamie
    assert canonical_utc("2026-04-01T10:00:00Z") == "2026-04-01T10:00:00.000Z"        # Granola
    assert canonical_utc("2026-04-01T06:00:00.123456-04:00") == "2026-04-01T10:00:00.123Z"
    assert canonical_utc("2026-04-01") == "2026-04-01T00:00:00.000Z"
    assert canonical_utc(None) is None and canonical_utc("") is None


def test_store_writes_canonical_timestamps(store):
    store.sync("t", [Meeting(source="t", source_id="1", title="x", raw={},
                             start_utc="2026-04-01T06:00:00-04:00", end_utc="2026-04-01T10:30:00Z")])
    row = store.db.execute("SELECT start_utc, end_utc FROM meetings").fetchone()
    assert tuple(row) == ("2026-04-01T10:00:00.000Z", "2026-04-01T10:30:00.000Z")


def test_refuses_newer_schema(tmp_path):
    path = tmp_path / "future.db"
    db = sqlite3.connect(path)
    db.execute("PRAGMA user_version = 99")
    db.close()
    from meeting_archive.store import Store
    with pytest.raises(RuntimeError, match="schema version 99"):
        Store(path)
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == 99  # untouched
