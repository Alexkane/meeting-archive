"""Tests for the Jamie CSV adaptee/adapter pair."""
import pytest

from meeting_archive.adapters.base import MeetingSource
from meeting_archive.adapters.jamie_csv import JamieCsvAdapter, JamieExport, parse_attendees


def test_adapter_implements_target(jamie_csv):
    assert isinstance(JamieCsvAdapter(JamieExport(jamie_csv)), MeetingSource)


def test_parse_attendees_mixed_formats():
    assert parse_attendees("Pat Example <PAT@example.com>; sam@example.org; ;") == [
        ("pat@example.com", "Pat Example"), ("sam@example.org", None)]
    # Name identical to the address is dropped.
    assert parse_attendees("x@y.com <x@y.com>") == [("x@y.com", None)]


def test_translates_rows(jamie_csv):
    adapter = JamieCsvAdapter(JamieExport(jamie_csv), incomplete_ids=["lock00000001"])
    meetings = {m.source_id: m for m in adapter.meetings()}
    assert len(meetings) == 3
    m = meetings["abc123def456"]
    assert m.id == "jamie:abc123def456"
    assert m.tags == ["planning", "q2"]
    assert "budget needs another pass" in m.transcript
    assert m.raw["meeting_id"] == "abc123def456"   # original row preserved
    assert meetings["lock00000001"].incomplete and not m.incomplete


def test_rejects_non_jamie_csv(tmp_path):
    bad = tmp_path / "other.csv"
    bad.write_text("a,b\n1,2\n")
    with pytest.raises(ValueError, match="not a Jamie export"):
        list(JamieCsvAdapter(JamieExport(bad)).meetings())
