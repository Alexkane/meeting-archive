"""Shared pytest fixtures."""
from pathlib import Path

import pytest

from meeting_archive.store import Store

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def jamie_csv() -> Path:
    """Path to the synthetic Jamie export."""
    return FIXTURES / "jamie_export.csv"


@pytest.fixture
def store(tmp_path):
    """A fresh, empty archive in a temp directory."""
    s = Store(tmp_path / "meetings.db")
    yield s
    s.close()


@pytest.fixture(autouse=True)
def activity_log_stays_in_the_test(tmp_path, monkeypatch):
    """Point the MCP activity log at a temp file for every test.

    The server's default is a file in the user's real Application Support (or
    XDG state) folder. A test that starts the server through the CLI would
    otherwise write its fixture searches into the developer's real record of
    what their assistant has asked.
    """
    path = tmp_path / "activity" / "assistant-activity.jsonl"
    monkeypatch.setenv("MEETING_ARCHIVE_ACTIVITY_LOG", str(path))
    return path

