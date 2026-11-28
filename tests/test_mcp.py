"""Tests for the MCP server: protocol handshake, tools, paging, read-only access."""
import io
import json
import sqlite3

import pytest

from meeting_archive import mcp_server
from meeting_archive.adapters.jamie_csv import JamieCsvAdapter, JamieExport
from meeting_archive.mcp_server import ArchiveReader, serve
from meeting_archive.store import Meeting, Store


@pytest.fixture
def db(tmp_path, jamie_csv):
    """An archive with the synthetic Jamie meetings plus one long Granola meeting."""
    path = tmp_path / "m.db"
    s = Store(path)
    s.sync_from(JamieCsvAdapter(JamieExport(jamie_csv), incomplete_ids=["lock00000001"]))
    s.sync("granola", [Meeting(source="granola", source_id="not_X", title="Long one",
                               start_utc="2026-04-01T10:00:00Z", raw={}, transcript="word " * 20_000,
                               attendees=[("pat@example.com", "Pat Example")])])
    s.close()
    return path


def rpc(db, *messages):
    """Run the server over the given messages and return the parsed replies."""
    out = io.StringIO()
    serve(ArchiveReader(db), io.StringIO("".join(json.dumps(m) + "\n" for m in messages)), out)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def call(db, name, **args):
    """Call one tool and return (is_error, decoded payload or text)."""
    reply = rpc(db, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": name, "arguments": args}})[0]["result"]
    text = reply["content"][0]["text"]
    return reply.get("isError", False), (text if reply.get("isError") else json.loads(text))


def test_handshake_and_tool_list(db):
    replies = rpc(db,
                  {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                              "clientInfo": {"name": "t", "version": "0"}}},
                  {"jsonrpc": "2.0", "method": "notifications/initialized"},
                  {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert len(replies) == 2  # the notification gets no reply
    assert replies[0]["result"]["protocolVersion"] == "2025-06-18"
    assert {t["name"] for t in replies[1]["result"]["tools"]} == {
        "search_meetings", "list_meetings", "get_meeting"}


def test_search_spans_sources_and_tolerates_bad_syntax(db):
    _, hits = call(db, "search_meetings", query="word")
    assert [h["source"] for h in hits] == ["granola"]
    _, hits = call(db, "search_meetings", query="budget")
    assert hits[0]["id"] == "jamie:abc123def456"
    err, hits = call(db, "search_meetings", query='Q2-roadmap "unbalanced')
    assert not err and hits[0]["id"] == "jamie:abc123def456"


def test_list_filters(db):
    _, rows = call(db, "list_meetings")
    assert [r["id"] for r in rows][0] == "granola:not_X"      # newest first, all sources
    _, rows = call(db, "list_meetings", attendee="sam@example.org")
    assert [r["id"] for r in rows] == ["jamie:abc123def456"]
    _, rows = call(db, "list_meetings", from_date="2026-03-03", to_date="2026-03-05")
    assert [r["id"] for r in rows] == ["jamie:zzz999yyy888"]


def test_get_meeting_pages_transcript(db):
    _, m = call(db, "get_meeting", id="granola:not_X")
    assert m["attendees"] == ["Pat Example <pat@example.com>"]
    assert len(m["transcript"]) == mcp_server.TRANSCRIPT_PAGE and m["next_offset"] == mcp_server.TRANSCRIPT_PAGE
    text, offset = m["transcript"], m["next_offset"]
    while offset is not None:  # follow next_offset to the end
        _, page = call(db, "get_meeting", id="granola:not_X", transcript_offset=offset)
        text, offset = text + page["transcript"], page["next_offset"]
    assert text == "word " * 20_000
    _, locked = call(db, "get_meeting", id="jamie:lock00000001")
    assert "withheld" in locked["note"]


def test_unknown_meeting_is_a_tool_error(db):
    err, text = call(db, "get_meeting", id="nope")
    assert err and "no meeting" in text


def test_server_is_read_only(db):
    reader = ArchiveReader(db)
    with pytest.raises(sqlite3.OperationalError):
        reader.db.execute("DELETE FROM meetings")


def test_unknown_method_and_bad_json(db):
    out = io.StringIO()
    serve(ArchiveReader(db), io.StringIO('not json\n{"jsonrpc":"2.0","id":5,"method":"x"}\n'), out)
    errors = [json.loads(l)["error"]["code"] for l in out.getvalue().splitlines()]
    assert errors == [-32700, -32601]
