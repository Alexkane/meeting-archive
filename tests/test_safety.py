"""What must hold for the archive whatever goes wrong: each test is a failure a review found."""
import gzip
import io
import json
import os
import sqlite3
import stat
import time
import urllib.error
from datetime import datetime, timedelta, timezone

import pytest

from meeting_archive import markdown, mcp_server
from meeting_archive.adapters.granola_api import GranolaApiAdapter, GranolaClient, GranolaError
from meeting_archive.adapters.jamie_csv import JamieCsvAdapter, JamieExport
from meeting_archive.mcp_server import ArchiveReader, Server, ToolError, date_bound
from meeting_archive.store import Meeting, NotAnArchive, Store, inspect_archive, snapshots
from meeting_archive.sync import Refresher


def meeting(n="1", text="words", start="2026-01-01T00:00:00Z", **more):
    return Meeting(source="t", source_id=str(n), title="T", start_utc=start,
                   raw={"text": text}, transcript=text, **more)


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


# -- restore -----------------------------------------------------------------

def test_restore_keeps_other_connections_on_the_same_file(store, jamie_csv, tmp_path):
    """An MCP server or the Mac app has the archive open for hours. After a restore it
    must be on the same file, or everything it archives afterwards is lost."""
    store.sync_from(JamieCsvAdapter(JamieExport(jamie_csv)))
    snapshot = store.backup(tmp_path / "bk")
    store.sync("t", [meeting(text="after the backup")])
    other = Store(store.path)                      # another process's connection, opened BEFORE
    reader = ArchiveReader(store.path)
    inode = os.stat(store.path).st_ino

    restored = store.restore(snapshot)

    assert (restored.meetings, restored.previous_meetings) == (3, 4)
    assert os.stat(store.path).st_ino == inode     # same file, new content
    assert len(reader.list()) == 3                 # the old reader sees the restored archive
    other.sync("t", [meeting(9, text="written by the old connection")])
    assert store.db.execute("SELECT count(*) FROM meetings").fetchone()[0] == 4
    assert store.search("old connection")
    assert store.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    # Nothing was lost: the newer state is beside the archive, private, and not a snapshot to prune.
    assert inspect_archive(restored.safety_copy) == 4
    assert mode(restored.safety_copy) == 0o600
    assert snapshots(store.path.parent, "meetings") == {}
    other.close()


def test_restore_refuses_what_is_not_an_archive(store, jamie_csv, tmp_path):
    store.sync_from(JamieCsvAdapter(JamieExport(jamie_csv)))
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).execute("VACUUM")
    foreign = tmp_path / "foreign.db"
    con = sqlite3.connect(foreign)
    con.execute("CREATE TABLE notes (body)")
    con.commit()
    con.close()
    zero = tmp_path / "zero.db"
    zero.write_bytes(b"")
    text = tmp_path / "readme.db"
    text.write_text("this is not a database, however it is named")
    whole = store.backup(tmp_path / "bk")
    cut = tmp_path / "cut.db.gz"
    cut.write_bytes(whole.read_bytes()[: whole.stat().st_size // 2])
    # Something with a table of the right name, even the right version, but not the archive's tables.
    lookalike = tmp_path / "lookalike.db"
    con = sqlite3.connect(lookalike)
    con.executescript("CREATE TABLE meetings (id); INSERT INTO meetings VALUES ('x'); PRAGMA user_version = 1;")
    con.close()
    unversioned = tmp_path / "unversioned.db"
    store.db.execute("VACUUM INTO ?", (str(unversioned),))
    con = sqlite3.connect(unversioned)
    con.execute("PRAGMA user_version = 0")       # every table, but not stamped as an archive
    con.close()

    for wrong in (empty, foreign, zero, text, cut, lookalike, unversioned):
        with pytest.raises(NotAnArchive):
            store.restore(wrong)
    assert store.db.execute("SELECT count(*) FROM meetings").fetchone()[0] == 3
    leftovers = [p.name for p in store.path.parent.iterdir() if "before-restore" in p.name or ".partial" in p.name]
    assert leftovers == []


def test_an_archive_with_no_meetings_never_replaces_one_with_meetings(store, jamie_csv, tmp_path):
    blank = Store(tmp_path / "blank.db")
    snapshot = blank.backup(tmp_path / "bk")       # a real archive, just empty
    store.sync_from(JamieCsvAdapter(JamieExport(jamie_csv)))
    with pytest.raises(NotAnArchive, match="no meetings"):
        store.restore(snapshot)
    Store(tmp_path / "other.db").restore(snapshot)  # onto an empty archive it is harmless


def test_a_damaged_archive_can_still_be_restored_over(store, tmp_path):
    store.sync("t", [meeting(n, text=f"word{n} " * 2000) for n in range(40)])
    snapshot = store.backup(tmp_path / "bk")
    store.close()
    size = store.path.stat().st_size
    with open(store.path, "r+b") as fh:            # scribble over the middle, not the first page
        fh.seek(size // 2)
        fh.write(b"\xab" * 16_384)
    damaged = Store(store.path)
    restored = damaged.restore(snapshot)
    assert restored.meetings == 40 and restored.safety_copy.exists()
    assert damaged.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    damaged.close()


# -- backup ------------------------------------------------------------------

def test_the_snapshot_just_written_is_never_pruned(store, tmp_path):
    """With the clock set back its stamp is the oldest in the folder, and rotation deleted it at once."""
    store.sync("t", [meeting()])
    for day in (10, 11, 12):
        store.backup(tmp_path / "bk", daily=2, weekly=0, monthly=0, now=datetime(2026, 6, day, 3, 17))
    early = store.backup(tmp_path / "bk", daily=2, weekly=0, monthly=0, now=datetime(2026, 1, 1, 3, 17))
    assert early.exists()
    with gzip.open(early, "rb") as fh:
        assert fh.read(16) == b"SQLite format 3\x00"


def test_backup_files_are_private_and_nothing_is_left_behind(store, tmp_path):
    store.sync("t", [meeting()])
    packed = store.backup(tmp_path / "bk")
    plain = store.backup(tmp_path / "bk2", compress=False)
    assert mode(packed) == 0o600 and mode(plain) == 0o600
    assert mode(store.path) == 0o600               # a new archive is made private too
    assert [p.name for p in store.path.parent.iterdir() if ".partial" in p.name] == []


def test_abandoned_working_files_are_swept_but_fresh_ones_are_not(store, tmp_path):
    store.sync("t", [meeting()])
    folder = store.path.parent
    old, fresh, unrelated = (folder / ".meetings-20260101-031700-deadbeef.partial",
                             folder / ".meetings-20260102-031700-cafef00d.partial",
                             folder / ".other-20260101-031700-deadbeef.partial")
    for work in (old, fresh, unrelated):
        work.mkdir()
        (work / "meetings.db").write_text("x")
    long_ago = time.time() - 3 * 86_400
    for stale in (old, unrelated):
        os.utime(stale, (long_ago, long_ago))
    store.backup(tmp_path / "bk")
    assert not old.exists()
    assert fresh.exists()                          # another run may still be writing it
    assert unrelated.exists()                      # not this archive's


def test_a_file_with_a_snapshots_shape_but_no_real_date_does_not_break_pruning(store, tmp_path):
    store.sync("t", [meeting()])
    odd = tmp_path / "bk" / "meetings-20261345-999999.db.gz"
    odd.parent.mkdir()
    odd.write_bytes(b"not ours")
    assert store.backup(tmp_path / "bk").exists()   # strptime raised here and failed every backup
    assert odd.exists()


# -- opening and writing ------------------------------------------------------

def test_another_programs_database_is_refused_and_not_changed(tmp_path):
    path = tmp_path / "photos.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE albums (name)")
    con.commit()
    con.close()
    before = path.read_bytes()
    with pytest.raises(NotAnArchive):
        Store(path)
    assert path.read_bytes() == before


def test_a_half_made_archive_is_finished(tmp_path):
    """The schema sets the version before it makes the tables; cut off in between it
    left a file that said "version 1" with nothing in it, and never repaired it."""
    path = tmp_path / "meetings.db"
    con = sqlite3.connect(path)
    con.execute("PRAGMA user_version = 1")
    con.close()
    store = Store(path)
    store.sync("t", [meeting(text="budget")])
    assert store.search("budget")


def test_opening_an_archive_that_is_complete_takes_no_write_lock(store):
    """`status` and `search` must not wait on whichever process is mid-sync."""
    writer = sqlite3.connect(store.path, timeout=0)
    writer.execute("BEGIN IMMEDIATE")              # another process, mid-sync
    try:
        Store(store.path).close()                  # raised "database is locked" when the schema ran on every open
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_a_lone_surrogate_is_stored_not_fatal(store):
    """JSON may escape half a surrogate pair. SQLite refused the text, the insert raised,
    and every later sync met the same note and failed too."""
    note = json.loads('{"text": "caf\\ud83d broken"}')
    result = store.sync("t", [Meeting(source="t", source_id="1", title="T\ud83d", start_utc="2026-01-01T00:00:00Z",
                                      raw=note, transcript=note["text"], attendees=[("a@b.c", "N\udc00")],
                                      tags=["x\ud800"])])
    assert result.inserted == 1
    row = store.db.execute("SELECT transcript, raw_json FROM meetings").fetchone()
    assert row["transcript"] == "caf� broken" and "�" in row["raw_json"]
    assert store.sync("t", [Meeting(source="t", source_id="1", title="T\ud83d", start_utc="2026-01-01T00:00:00Z",
                                    raw=note, transcript=note["text"])]).unchanged == 1


def test_incomplete_is_never_cleared_by_an_update(store):
    store.sync("t", [meeting(text="first half only")])
    assert store.mark_incomplete("t", ["1"]) == 1
    assert store.sync("t", [meeting(text="first half only, retitled")]).updated == 1
    assert store.db.execute("SELECT incomplete FROM meetings").fetchone()[0] == 1


def test_one_record_that_cannot_be_stored_is_skipped_and_named(store):
    result = store.sync("t", [meeting(1), meeting(2, start="not a time"), meeting(3)], detail="d")
    assert (result.seen, result.inserted) == (3, 2)
    assert [i for i, _ in result.skipped] == ["t:2"]
    run = store.db.execute("SELECT status, detail FROM sync_runs").fetchone()
    assert run["status"] == "ok" and run["detail"].startswith("d skipped 1: t:2 (")


def test_the_write_lock_is_not_held_while_the_provider_is_fetched(store):
    """A sync reads its meetings from the network. Reading inside the transaction locked
    every other process out of the archive for as long as the provider took."""
    seen = []

    def slow_provider():
        other = sqlite3.connect(store.path, timeout=0)
        other.execute("BEGIN IMMEDIATE")           # another process writes mid-fetch: must not be locked out
        other.execute("ROLLBACK")
        other.close()
        seen.append(True)
        yield meeting()

    assert store.sync("t", slow_provider()).inserted == 1 and seen


# -- Granola -----------------------------------------------------------------

class Resp(io.BytesIO):
    def __init__(self, body, status=200):
        super().__init__(json.dumps(body).encode())
        self.status = status


def http_error(code, headers=None, body=b"{}"):
    return urllib.error.HTTPError("https://api.test", code, "x", headers or {}, io.BytesIO(body))


def client(responses, sleeps=None):
    """A client whose requests get `responses` in order; the last one repeats."""
    queue = list(responses)

    def opener(req, timeout=None):
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if callable(item):
            item = item(req.full_url)
        if isinstance(item, Exception):
            raise item
        return Resp(item)
    return GranolaClient("k", base_url="https://api.test", min_interval=0, opener=opener,
                         sleep=(sleeps.append if sleeps is not None else lambda s: None))


def test_a_dropped_connection_is_retried_not_fatal():
    sleeps = []
    c = client([urllib.error.URLError("connection reset"), TimeoutError("timed out"), {"notes": []}], sleeps)
    assert c.get("/v1/notes") == (200, {"notes": []})
    assert sleeps == [1, 2]
    with pytest.raises(GranolaError, match="unreachable"):
        client([urllib.error.URLError("unreachable")]).get("/v1/notes")


def test_retry_after_as_a_date_or_an_hour_neither_crashes_nor_parks_the_sync():
    sleeps = []
    c = client([http_error(429, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}),
                http_error(503, {"Retry-After": "3600"}), {"ok": 1}], sleeps)
    assert c.get("/x") == (200, {"ok": 1})
    assert sleeps == [1, 120]                      # backoff for the date form; an hour capped at two minutes
    sleeps.clear()
    with pytest.raises(GranolaError):
        client([http_error(500)], sleeps).get("/x")
    assert len(sleeps) == 5                        # six tries, and no wait after the last


NOTE = {"id": "not_ok", "title": "Fine", "created_at": "2026-04-01T10:00:00Z", "transcript": []}


def adapter(details):
    """An adapter over a fake API listing `details`' ids; each value is a note or an exception."""
    def opener(req, timeout=None):
        url = req.full_url
        if "/v1/notes?" in url:
            return Resp({"notes": [{"id": i} for i in details], "hasMore": False})
        item = details[url.split("/v1/notes/")[1].split("?")[0]]
        if isinstance(item, Exception):
            raise item
        return Resp(item)
    return GranolaApiAdapter(GranolaClient("k", base_url="https://api.test", min_interval=0,
                                           opener=opener, sleep=lambda s: None))


def test_one_note_granola_will_not_serve_does_not_stop_the_rest(store):
    source = adapter({"not_ok": NOTE,
                      "not_gone": http_error(403),
                      "not_odd": {"id": "not_odd", "title": "no start time at all"},
                      "not_torn": {**NOTE, "id": "not_torn", "transcript": [{"text": "no times"}]}})
    result = store.sync_from(source)
    assert (result.inserted, len(result.skipped)) == (1, 3)
    assert dict(result.skipped)["not_gone"] == "HTTP 403"
    run = store.db.execute("SELECT status, detail FROM sync_runs").fetchone()
    assert run["status"] == "ok" and "skipped 3: not_gone (HTTP 403)" in run["detail"]
    # The window moves on, so the next run is not stuck behind the same note.
    assert store.last_ok_sync("granola")


def test_a_rejected_key_or_a_dead_network_still_fails_the_run(store):
    for failure in (http_error(401), http_error(402), urllib.error.URLError("offline")):
        with pytest.raises(GranolaError):
            store.sync_from(adapter({"not_a": failure}))
    assert store.last_ok_sync("granola") is None


def test_when_every_note_fails_the_fault_is_not_in_the_notes(store):
    with pytest.raises(GranolaError, match="none of 5 notes"):
        store.sync_from(adapter({f"not_{n}": http_error(403) for n in range(5)}))


def test_an_address_is_not_a_name():
    note = {**NOTE, "attendees": [{"email": "Pat@x.com", "name": "pat@x.com"}, {"email": "sam@x.com", "name": ""},
                                  {"email": "lee@x.com", "name": "Lee"}]}
    assert adapter({}).to_meeting(note).attendees == [("lee@x.com", "Lee"), ("pat@x.com", None), ("sam@x.com", None)]


# -- Jamie, Markdown -----------------------------------------------------------

def test_a_ragged_row_is_imported_not_fatal(store, tmp_path):
    path = tmp_path / "ragged.csv"
    path.write_text("meeting_id,title,start_time,end_time,attendees,tags,short_summary,summary,notes,tasks,transcript\n"
                    "short1,Short row,2026-01-01T10:00:00Z\n"
                    "long1,Long row,2026-01-02T10:00:00Z,,,,,,,,the transcript,an extra field,another\n")
    result = store.sync_from(JamieCsvAdapter(JamieExport(path)))
    assert result.inserted == 2 and result.skipped == []
    assert store.search("transcript")[0]["id"] == "jamie:long1"


def test_file_names_fit_in_255_bytes_whatever_the_script(store, tmp_path):
    store.sync("t", [Meeting(source="t", source_id="1", title="会議" * 60, start_utc="2026-01-01T00:00:00Z", raw={}),
                     Meeting(source="t", source_id="2", title="🎉" * 90, start_utc="2026-01-02T00:00:00Z", raw={})])
    assert markdown.export(store, tmp_path / "md") == 2      # ENAMETOOLONG stopped the export partway
    assert all(len(p.name.encode()) <= 255 for p in (tmp_path / "md").iterdir())
    assert markdown.safe_name("a" * 79 + ". b") == "a" * 79  # cutting can expose a trailing dot


# -- what the assistant is told -------------------------------------------------

@pytest.fixture
def sydney(monkeypatch):
    monkeypatch.setenv("TZ", "Australia/Sydney")   # UTC+11 in March, +10 in July
    time.tzset()
    yield
    monkeypatch.delenv("TZ")
    time.tzset()


def test_a_date_is_a_day_where_the_user_is(store, sydney):
    """ "Yesterday" asked from Sydney used to leave out every meeting before 11:00 and add this morning's."""
    store.sync("t", [meeting("early", start="2026-03-04T22:30:00Z"),    # Thu 5 Mar, 09:30 in Sydney
                     meeting("late", start="2026-03-05T11:00:00Z"),     # Thu 5 Mar, 22:00
                     meeting("next", start="2026-03-05T22:30:00Z")])    # Fri 6 Mar, 09:30
    reader = ArchiveReader(store.path)
    ids = lambda **range_: {m["id"] for m in reader.list(**range_)}
    assert ids(from_date="2026-03-05", to_date="2026-03-05") == {"t:early", "t:late"}
    assert ids(from_date="2026-03-06") == {"t:next"}
    assert ids(to_date="2026-03-04") == set()
    # A timestamp is an instant; without an offset it is local time.
    assert ids(from_date="2026-03-05T11:00:00Z") == {"t:late", "t:next"}
    assert ids(from_date="2026-03-05T22:00:00") == {"t:late", "t:next"}
    assert ids(to_date="2026-03-05T11:00:00.000Z") == {"t:early", "t:late"}
    assert date_bound("from_date", "2026-07-01", False) == (">=", "2026-06-30T14:00:00.000Z")   # winter: UTC+10


def test_what_is_not_a_date_is_an_error_not_an_empty_list(store):
    reader = ArchiveReader(store.path)
    for wrong in ("last week", "2026-3-5", "yesterday", "2026-13-45"):
        with pytest.raises(ToolError, match="must be a date like"):
            reader.list(from_date=wrong)
        with pytest.raises(ToolError, match="to_date must be"):
            reader.list(to_date=wrong)
    reply = Server(reader)._call({"name": "list_meetings", "arguments": {"to_date": "last week"}})
    assert reply["isError"] and "last week" in reply["content"][0]["text"]


def test_a_negative_offset_is_an_error(store):
    store.sync("t", [meeting(text="x" * 100)])
    reader = ArchiveReader(store.path)
    with pytest.raises(ToolError, match="0 or more"):
        reader.get("t:1", -100)
    assert reader.get("t:1", 100)["transcript"] == ""


def run_at(store, when, status="ok", source="granola"):
    store.db.execute("INSERT INTO sync_runs (source, started_at, finished_at, status) VALUES (?,?,?,?)",
                     (source, when.isoformat(timespec="seconds"), when.isoformat(timespec="seconds"), status))
    store.db.commit()


def test_the_assistant_is_told_when_the_archive_is_behind(store):
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    reader = ArchiveReader(store.path)
    assert reader.staleness(now) == []                         # Granola never connected: nothing is expected
    run_at(store, now - timedelta(days=1), "error")
    assert reader.staleness(now) == ["Note: granola has never synced successfully, so its meetings "
                                     "may be missing from these results."]
    run_at(store, now - timedelta(days=21))
    run_at(store, now - timedelta(hours=1), "error")           # still trying, still failing
    assert reader.staleness(now) == ["Note: granola has not synced since 2026-11-08, so meetings "
                                     "after that may be missing from these results."]
    run_at(store, now - timedelta(hours=30))                   # a nightly job is a day behind by design
    assert reader.staleness(now) == []
    run_at(store, now - timedelta(minutes=5), "error")         # current overall, but the newest check failed
    assert reader.staleness(now) == ["Note: the last check of granola for new meetings failed, "
                                     "so the newest may be missing from these results."]
    run_at(store, now - timedelta(minutes=1))
    assert reader.staleness(now) == []
    run_at(store, now - timedelta(days=30), source="jamie")    # an import is not expected to recur
    assert reader.staleness(now) == []


def test_the_note_travels_beside_the_results_not_inside_them(store, monkeypatch):
    store.sync("t", [meeting(text="budget")])
    run_at(store, datetime.now(timezone.utc) - timedelta(days=9))
    server = Server(ArchiveReader(store.path))
    for tool, args in (("search_meetings", {"query": "budget"}), ("list_meetings", {})):
        content = server._call({"name": tool, "arguments": args})["content"]
        assert isinstance(json.loads(content[0]["text"]), list)          # the result keeps its shape
        assert len(content) == 2 and content[1]["text"].startswith("Note: granola has not synced since")
    assert len(server._call({"name": "get_meeting", "arguments": {"id": "t:1"}})["content"]) == 1


def test_a_refresh_that_just_failed_is_passed_on(store):
    """A failed refresh records an error run, and the next answer says so."""
    store.sync("t", [meeting(text="budget")])
    run_at(store, datetime.now(timezone.utc) - timedelta(hours=3))

    class Down:
        name = "granola"
        def describe(self):
            return "granola api"
        def meetings(self, since=None):
            raise RuntimeError("provider went away")
            yield

    refresher = Refresher(store.path, [Down], min_interval=0)
    server = Server(ArchiveReader(store.path), refresher)
    content = server._call({"name": "list_meetings", "arguments": {}})["content"]
    assert content[-1]["text"] == ("Note: the last check of granola for new meetings failed, "
                                   "so the newest may be missing from these results.")
    # A refresh that cannot even open the archive must not break the read either.
    refresher.db_path = store.path.parent / "no-such-folder" / "m.db"
    assert "isError" not in server._call({"name": "list_meetings", "arguments": {}})


def test_a_path_with_uri_characters_opens(tmp_path):
    folder = tmp_path / "50% done? #1"
    folder.mkdir()
    Store(folder / "m.db").close()
    assert ArchiveReader(folder / "m.db").list() == []
