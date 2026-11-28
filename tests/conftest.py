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
