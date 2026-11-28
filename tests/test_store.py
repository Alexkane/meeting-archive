"""Tests for the SQLite store: idempotent sync, search, failure logging, backup."""
import sqlite3

import pytest

from meeting_archive.adapters.base import MeetingSource
from meeting_archive.adapters.jamie_csv import JamieCsvAdapter, JamieExport
from meeting_archive.store import Meeting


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


def test_backup_snapshots_and_prunes(store, jamie_csv, tmp_path):
    store.sync_from(JamieCsvAdapter(JamieExport(jamie_csv)))
    dest = tmp_path / "backups"
    for i in range(3):
        # Distinct names without waiting a second between backups.
        (dest / f"meetings-2020010{i}-000000.db").parent.mkdir(exist_ok=True)
        (dest / f"meetings-2020010{i}-000000.db").write_bytes(b"old")
    (dest / "unrelated.db").write_bytes(b"keep me")
    target = store.backup(dest, keep=2)
    remaining = sorted(p.name for p in dest.iterdir())
    assert target.name in remaining and "unrelated.db" in remaining
    assert len([n for n in remaining if n.startswith("meetings-")]) == 2
    assert sqlite3.connect(target).execute("SELECT count(*) FROM meetings").fetchone()[0] == 3


def test_backup_leaves_no_partial_files(store, jamie_csv, tmp_path):
    store.sync_from(JamieCsvAdapter(JamieExport(jamie_csv)))
    store.backup(tmp_path / "bk")
    assert not list(store.path.parent.glob(".*.partial"))
    assert [p.suffix for p in (tmp_path / "bk").iterdir()] == [".db"]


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
    titles = {r[0] for r in sqlite3.connect(target).execute("SELECT title FROM meetings")}
    assert "half-written" not in titles and len(titles) == 3
