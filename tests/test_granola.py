"""Tests for the Granola API adaptee/adapter pair, against a fake HTTP layer."""
import io
import json
import urllib.error

from meeting_archive.adapters.base import MeetingSource
from meeting_archive.adapters.granola_api import (GranolaApiAdapter, GranolaClient,
                                                  format_transcript, granola_datetime)

ITEM = lambda who, text, s, e: {"speaker": who, "text": text,
                                "start_time": f"2026-04-01T10:00:{s:02d}Z",
                                "end_time": f"2026-04-01T10:00:{e:02d}Z"}
NOTE = {
    "id": "not_AAAAAAAAAAAAAA", "object": "note", "title": "Design review",
    "owner": {"name": "Pat Example", "email": "pat@example.com"},
    "created_at": "2026-04-01T10:05:00Z", "updated_at": "2026-04-01T11:00:00Z",
    "deleted_at": None, "web_url": "https://notes.granola.ai/d/x",
    "calendar_event": {"event_title": "Design review",
                       "invitees": [{"email": "SAM@example.org"}],
                       "scheduled_start_time": "2026-04-01T10:00:00Z",
                       "scheduled_end_time": "2026-04-01T10:30:00Z"},
    "attendees": [{"name": "Pat Example", "email": "pat@example.com"}],
    "folder_membership": [{"id": "fol_x", "name": "Design"}],
    "summary_text": "plain", "summary_markdown": "## Decisions\n- Ship it",
    "private_notes_markdown": "my notes",
    "transcript": [ITEM({"source": "microphone", "attribution": "me"}, "Hi all", 0, 2),
                   ITEM({"source": "speaker", "name": "Sam"}, "Looks good", 3, 5)],
}


class FakeResp(io.BytesIO):
    """Stands in for an http.client response."""
    def __init__(self, body, status=200):
        super().__init__(json.dumps(body).encode())
        self.status = status


def fake_opener(routes, calls):
    """Return an opener that serves ``routes`` keyed by URL path+query prefix."""
    def opener(req, timeout=None):
        url = req.full_url
        calls.append(url)
        for prefix, response in routes:
            if url.startswith("https://api.test" + prefix):
                if isinstance(response, Exception):
                    raise response
                return FakeResp(response)
        raise AssertionError(f"unexpected request {url}")
    return opener


def client(routes, calls):
    return GranolaClient("grn_test", base_url="https://api.test",
                         opener=fake_opener(routes, calls), sleep=lambda s: None)


def test_adapter_implements_target():
    assert isinstance(GranolaApiAdapter(client([], [])), MeetingSource)


def test_translates_note():
    m = GranolaApiAdapter(client([], [])).to_meeting(NOTE)
    assert m.id == "granola:not_AAAAAAAAAAAAAA"
    assert m.start_utc == "2026-04-01T10:00:00Z" and m.end_utc == "2026-04-01T10:30:00Z"
    assert m.attendees == [("pat@example.com", "Pat Example"), ("sam@example.org", None)]
    assert m.summary.startswith("## Decisions") and m.notes == "my notes"
    assert m.tags == ["Design"] and m.url.endswith("/d/x")
    assert m.transcript.splitlines() == ["[00:00:00 - 00:00:02] Pat Example: Hi all",
                                         "[00:00:03 - 00:00:05] Sam: Looks good"]


def test_paginates_and_skips_deleted():
    calls = []
    routes = [
        ("/v1/notes?page_size=30&cursor=c2", {"notes": [{"id": "not_BBBBBBBBBBBBBB", "deleted_at": "x"}],
                                              "hasMore": False, "cursor": None}),
        ("/v1/notes?page_size=30", {"notes": [{"id": NOTE["id"], "deleted_at": None}],
                                    "hasMore": True, "cursor": "c2"}),
        ("/v1/notes/not_AAAAAAAAAAAAAA?include=transcript", NOTE),
    ]
    out = list(GranolaApiAdapter(client(routes, calls)).meetings())
    assert [m.source_id for m in out] == [NOTE["id"]]
    assert not any("not_BBBBBBBBBBBBBB" in c for c in calls)   # deleted note never fetched


def test_large_transcript_falls_back_to_paging():
    calls = []
    too_large = urllib.error.HTTPError("u", 413, "too large", {}, io.BytesIO(b"{}"))
    no_transcript = {**NOTE, "transcript": None}
    routes = [
        ("/v1/notes/not_AAAAAAAAAAAAAA?include=transcript", too_large),
        ("/v1/notes/not_AAAAAAAAAAAAAA/transcript?page_size=100&cursor=p2",
         {"transcript": NOTE["transcript"][1:], "hasMore": False, "cursor": None}),
        ("/v1/notes/not_AAAAAAAAAAAAAA/transcript?page_size=100",
         {"transcript": NOTE["transcript"][:1], "hasMore": True, "cursor": "p2"}),
        ("/v1/notes/not_AAAAAAAAAAAAAA", no_transcript),
    ]
    note = client(routes, calls).get_note(NOTE["id"])
    assert [i["text"] for i in note["transcript"]] == ["Hi all", "Looks good"]


def test_retries_on_429():
    calls, attempts = [], {"n": 0}
    def opener(req, timeout=None):
        calls.append(req.full_url)
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise urllib.error.HTTPError(req.full_url, 429, "slow down", {"Retry-After": "0"}, io.BytesIO(b""))
        return FakeResp({"notes": [], "hasMore": False, "cursor": None})
    c = GranolaClient("k", base_url="https://api.test", opener=opener, sleep=lambda s: None)
    assert list(c.list_notes()) == [] and len(calls) == 2


def test_format_transcript_empty():
    assert format_transcript([]) == ""


def test_updated_after_is_sent_as_utc_z():
    """Granola returns 400 'Invalid date' for '+00:00' offsets; must send ...Z."""
    assert granola_datetime("2026-11-27T05:48:42+00:00") == "2026-11-27T05:48:42Z"
    assert granola_datetime("2026-11-27T00:48:42-05:00") == "2026-11-27T05:48:42Z"
    assert granola_datetime("2026-11-27T05:48:42.123Z") == "2026-11-27T05:48:42Z"
    calls = []
    c = client([("/v1/notes?", {"notes": [], "hasMore": False, "cursor": None})], calls)
    list(c.list_notes(updated_after="2026-11-27T05:48:42+00:00"))
    assert "updated_after=2026-11-27T05%3A48%3A42Z" in calls[0]
