"""Tests for incremental sync and the MCP server's sync-on-read refresher."""
import io
import json

import pytest

from meeting_archive import sync
from meeting_archive.adapters.base import MeetingSource
from meeting_archive.mcp_server import ArchiveReader, serve
from meeting_archive.store import Meeting, Store


class FakeLive(MeetingSource):
    """A live source whose contents the test controls; records each `since` it was asked for."""
    name = "granola"

    def __init__(self):
        self.notes, self.calls, self.fail = {}, [], False

    def meetings(self, since=None):
        self.calls.append(since)
        if self.fail:
            raise RuntimeError("provider unavailable")
        for nid, title in self.notes.items():
            yield Meeting(source=self.name, source_id=nid, title=title,
                          start_utc="2026-12-01T15:00:00Z", raw={"t": title},
                          transcript=f"we discussed {title}")


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "m.db"
    Store(path).close()
    return path


def test_incremental_sync_uses_last_good_run(db):
    src, store = FakeLive(), Store(db)
    sync.incremental_sync(store, src)
    sync.incremental_sync(store, src)
    sync.incremental_sync(store, src, full=True)
    assert src.calls[0] is None and src.calls[1] is not None and src.calls[2] is None


def test_refresher_throttles_and_survives_failures(db):
    src, t = FakeLive(), [0.0]
    r = sync.Refresher(db, [lambda: src], min_interval=300, clock=lambda: t[0])
    src.notes["not_1"] = "kickoff"
    assert r.maybe_refresh() == ["granola: 1 new, 0 updated"]
    t[0] = 10
    assert r.maybe_refresh() == []            # throttled
    t[0] = 400
    src.fail = True
    assert r.maybe_refresh()[0].startswith("refresh failed")   # logged, not raised
    status = Store(db).db.execute("SELECT status FROM sync_runs ORDER BY id DESC").fetchone()[0]
    assert status == "error"


def test_mcp_refreshes_before_answering_and_falls_back(db):
    src = FakeLive()
    refresher = sync.Refresher(db, [lambda: src], min_interval=0)

    def search(q):
        out = io.StringIO()
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "search_meetings", "arguments": {"query": q}}}
        serve(ArchiveReader(db), io.StringIO(json.dumps(msg) + "\n"), out, refresher=refresher)
        return json.loads(json.loads(out.getvalue())["result"]["content"][0]["text"])

    src.notes["not_1"] = "pricing review"
    assert [h["id"] for h in search("pricing")] == ["granola:not_1"]   # fetched on read
    src.fail = True
    assert [h["id"] for h in search("pricing")] == ["granola:not_1"]   # provider down: archive answers


def test_make_source_needs_a_key(monkeypatch):
    monkeypatch.delenv("GRANOLA_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="no Granola API key"):
        sync.make_source("granola", keychain_service=None)
    monkeypatch.setenv("GRANOLA_API_KEY", "grn_test")
    assert sync.make_source("granola").name == "granola"
