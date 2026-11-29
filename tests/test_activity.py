"""Tests for the activity log: what the MCP server records about assistants' requests."""
import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from meeting_archive import activity
from meeting_archive.activity import ActivityLog, Recorder
from meeting_archive.cli import main
from meeting_archive.mcp_server import ArchiveReader, serve
from meeting_archive.store import Meeting, Store

AT = "2026-11-29T10:00:00.000Z"


@pytest.fixture
def db(tmp_path, jamie_csv):
    """An archive with one Granola meeting whose title and transcript are awkward on purpose."""
    path = tmp_path / "m.db"
    s = Store(path)
    s.sync("granola", [Meeting(source="granola", source_id="not_1", title='Budget "review"\nQ4',
                               start_utc="2026-04-01T10:00:00Z", raw={}, transcript="we agreed the budget " * 3_000,
                               attendees=[("pat@example.com", "Pat Example")])])
    s.close()
    return path


@pytest.fixture
def log(tmp_path, monkeypatch):
    monkeypatch.setattr(activity, "now", lambda: AT)
    return ActivityLog(tmp_path / "log" / "activity.jsonl")


def run(db, log, *messages):
    """Run the server with a recorder over the given messages; return its replies."""
    out = io.StringIO()
    serve(ArchiveReader(db), io.StringIO("".join(json.dumps(m) + "\n" for m in messages)), out,
          activity=Recorder(log) if log is not None else None)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def call(n, name, **arguments):
    return {"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


HELLO = {"jsonrpc": "2.0", "id": 0, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "claude-ai", "version": "1"}}}


def test_a_session_is_written_down_one_line_per_request(db, log):
    replies = run(db, log, HELLO,
                  {"jsonrpc": "2.0", "method": "notifications/initialized"},
                  {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                  call(2, "search_meetings", query="budget", limit=5),
                  call(3, "list_meetings", from_date="2026-04-01", attendee="pat@", to_date=""),
                  call(4, "get_meeting", id="granola:not_1"),
                  call(5, "get_meeting", id="nope"),
                  call(6, "search_meetings"),
                  call(7, "no_such_tool"))
    assert len(replies) == 8  # every request with an id was answered, logged or not
    lines = log.path.read_text(encoding="utf-8").splitlines()
    # The exact bytes matter: the macOS app reads and writes this same file (SPEC §8.1).
    assert lines == [
        f'{{"at": "{AT}", "client": "claude-ai", "event": "connected"}}',
        f'{{"at": "{AT}", "client": "claude-ai", "event": "search_meetings", "query": "budget", "results": 1}}',
        # An empty filter is no filter, and isn't recorded as one.
        f'{{"at": "{AT}", "client": "claude-ai", "event": "list_meetings", "from_date": "2026-04-01", '
        '"attendee": "pat@", "results": 1}',
        # A quote and a newline in a title must not break one-entry-per-line.
        f'{{"at": "{AT}", "client": "claude-ai", "event": "get_meeting", "meeting_id": "granola:not_1", '
        '"title": "Budget \\"review\\"\\nQ4", "characters": 40000}',
        f'{{"at": "{AT}", "client": "claude-ai", "event": "get_meeting", "meeting_id": "nope", '
        '"error": "no meeting with id \'nope\'; use search_meetings or list_meetings to find ids"}',
        f'{{"at": "{AT}", "client": "claude-ai", "event": "search_meetings", "error": "\'query\'"}}',
        # tools/list and an unknown tool touched no meeting, so there is nothing to record.
    ]


def test_the_log_never_holds_what_was_said(db, log):
    run(db, log, HELLO, call(1, "get_meeting", id="granola:not_1"), call(2, "search_meetings", query="agreed"))
    text = log.path.read_text(encoding="utf-8")
    assert "we agreed the budget" not in text   # not the transcript
    assert "«" not in text                       # nor a search excerpt
    assert log.path.stat().st_size < 600


def test_nothing_is_recorded_without_a_recorder(db, log):
    run(db, None, HELLO, call(1, "search_meetings", query="budget"))
    assert not log.path.exists()


def test_a_client_that_gives_no_name_is_recorded_without_one(db, log):
    run(db, log, {"jsonrpc": "2.0", "id": 0, "method": "initialize"}, call(1, "list_meetings"))
    assert [json.loads(l) for l in log.path.read_text().splitlines()] == [
        {"at": AT, "event": "connected"}, {"at": AT, "event": "list_meetings", "results": 1}]


def test_the_time_is_in_the_archives_canonical_form():
    assert activity.now.__module__ == "meeting_archive.activity"
    import re
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", activity.now())


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_the_file_is_private_to_its_owner_and_stays_so_when_trimmed(tmp_path):
    log = ActivityLog(tmp_path / "a.jsonl", max_bytes=2_000)
    log.append({"at": AT, "event": "connected"})
    assert stat.S_IMODE(log.path.stat().st_mode) == 0o600
    for n in range(60):
        log.append({"at": AT, "event": "search_meetings", "query": f"q{n}", "results": n})
    kept = log.entries()
    assert log.path.stat().st_size <= 2_200           # one entry past the limit at most
    assert 8 <= len(kept) < 61                         # trimmed, not emptied
    assert kept[0]["query"] == "q59"                   # the newest is there,
    assert all(e.get("query") != "q0" for e in kept)   # and it is the oldest that went
    assert [e["results"] for e in kept if "results" in e] == sorted(
        (e["results"] for e in kept if "results" in e), reverse=True)
    assert stat.S_IMODE(log.path.stat().st_mode) == 0o600
    assert not log.path.with_name("a.jsonl.tmp").exists()


def test_entries_come_back_newest_first_and_a_damaged_line_is_skipped(tmp_path):
    log = ActivityLog(tmp_path / "a.jsonl")
    log.append({"at": AT, "event": "connected"})
    with open(log.path, "a") as f:
        f.write('{"at": "2026-11-29T10:00:00.0\n[1, 2]\n{"no": "time"}\n')   # cut short; not entries
    log.append({"at": AT, "event": "list_meetings", "results": 2})
    assert log.entries() == [{"at": AT, "event": "list_meetings", "results": 2}, {"at": AT, "event": "connected"}]
    assert log.entries(limit=1) == [{"at": AT, "event": "list_meetings", "results": 2}]
    log.clear()
    assert log.entries() == [] and not log.path.exists()
    log.clear()   # clearing nothing is not an error


def test_a_log_that_cannot_be_written_never_fails_the_question(db, tmp_path, capsys):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("")
    replies = run(db, ActivityLog(blocker / "a.jsonl"), HELLO, call(1, "search_meetings", query="budget"))
    assert replies[0]["result"]["serverInfo"]["name"] == "meeting-archive"
    assert json.loads(replies[1]["result"]["content"][0]["text"])[0]["id"] == "granola:not_1"
    assert "activity not recorded" in capsys.readouterr().err   # said on stderr, never on the protocol's stdout


def test_where_the_log_lives(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.delenv(activity.ENV)
    monkeypatch.setattr(sys, "platform", "darwin")
    # The same file the macOS app keeps.
    assert activity.default_path() == tmp_path / "Library/Application Support/Meeting Archive/assistant-activity.jsonl"
    monkeypatch.setattr(sys, "platform", "linux")
    assert activity.default_path() == tmp_path / ".local/state/meeting-archive/assistant-activity.jsonl"
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert activity.default_path() == tmp_path / "state/meeting-archive/assistant-activity.jsonl"
    monkeypatch.setenv(activity.ENV, str(tmp_path / "elsewhere.jsonl"))
    assert activity.default_path() == tmp_path / "elsewhere.jsonl"
    monkeypatch.setenv(activity.ENV, "")
    assert activity.default_path() is None   # empty switches it off


def test_entries_read_as_plain_sentences():
    search = {"at": AT, "client": "claude-ai", "event": "search_meetings", "query": "budget", "results": 1}
    assert (activity.who(search), activity.what(search), activity.outcome(search)) == (
        "Claude", "Searched for “budget”", "1 meeting")
    listed = {"at": AT, "client": "claude-code", "event": "list_meetings", "from_date": "2026-11-01T00:00:00Z",
              "attendee": "sam@example.org", "results": 12}
    assert (activity.who(listed), activity.what(listed), activity.outcome(listed)) == (
        "Claude Code", "Listed meetings from 2026-11-01 with sam@example.org", "12 meetings")
    assert activity.what({"at": AT, "event": "list_meetings", "results": 0}) == "Listed recent meetings"
    read = {"at": AT, "client": "Cursor", "event": "get_meeting", "title": "Roadmap", "characters": 12_400}
    assert (activity.who(read), activity.what(read), activity.outcome(read)) == (
        "Cursor", "Read “Roadmap”", "12,400 characters of transcript")
    failed = {"at": AT, "event": "get_meeting", "meeting_id": "x", "error": "no meeting"}
    assert (activity.who(failed), activity.what(failed), activity.outcome(failed)) == (
        "An assistant", "Read “x”", "Failed: no meeting")
    assert activity.what({"at": AT, "event": "connected"}) == "Connected"
    assert activity.outcome({"at": AT, "event": "connected"}) is None


# -- Through the command line -------------------------------------------------

def serve_through_cli(db, monkeypatch, *extra):
    """Start the server as an assistant does: its own process, a session on its stdin.

    The package's folder is put on the path so this also passes from a checkout
    that isn't installed. The log's location comes from the environment, which
    the autouse fixture has already pointed at a temp file.
    """
    session = "".join(json.dumps(m) + "\n" for m in (HELLO, call(1, "search_meetings", query="budget")))
    env = {**os.environ, "PYTHONPATH": str(Path(activity.__file__).resolve().parent.parent)}
    done = subprocess.run([sys.executable, "-m", "meeting_archive.cli", "--db", str(db), "mcp", *extra],
                          input=session, capture_output=True, text=True, env=env)
    assert len(done.stdout.splitlines()) == 2, done.stderr   # both requests answered
    return done.returncode


def test_the_server_records_by_default_and_activity_shows_it(db, monkeypatch, capsys, activity_log_stays_in_the_test):
    assert serve_through_cli(db, monkeypatch) == 0
    capsys.readouterr()
    assert main(["--db", str(db), "activity"]) == 0
    out = capsys.readouterr().out.splitlines()
    # Newest first, in words, with where the file is.
    assert out[0].endswith("Claude        Searched for “budget”  (1 meeting)")
    assert out[1].endswith("Claude        Connected")
    assert out[-1] == str(activity_log_stays_in_the_test)

    assert main(["--db", str(db), "activity", "--clear"]) == 0
    assert not activity_log_stays_in_the_test.exists()
    capsys.readouterr()
    assert main(["--db", str(db), "activity"]) == 0
    assert capsys.readouterr().out.startswith("nothing recorded yet")


def test_the_log_can_be_declined(db, monkeypatch, capsys, activity_log_stays_in_the_test):
    assert serve_through_cli(db, monkeypatch, "--no-activity-log") == 0
    assert not activity_log_stays_in_the_test.exists()
    monkeypatch.setenv(activity.ENV, "")
    assert serve_through_cli(db, monkeypatch) == 0
    assert not activity_log_stays_in_the_test.exists()
    capsys.readouterr()
    assert main(["--db", str(db), "activity"]) == 0
    assert "switched off" in capsys.readouterr().out
