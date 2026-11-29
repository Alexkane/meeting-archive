"""Incremental syncing, shared by the CLI and the MCP server's sync-on-read.

Also resolves provider credentials, so the nightly job, the CLI and the MCP
server all find the Granola key the same way.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from .adapters.base import MeetingSource
from .store import Store, SyncResult

DEFAULT_KEYCHAIN_SERVICE = "granola-api-key"
# Re-fetch a day of overlap so edits made during a previous run are never missed;
# unchanged meetings are skipped cheaply on upsert.
OVERLAP = timedelta(days=1)


def incremental_sync(store: Store, source: MeetingSource, full: bool = False) -> SyncResult:
    """Sync ``source`` into ``store``, fetching only what changed since the last good run."""
    since = None
    if not full:
        last = store.last_ok_sync(source.name)
        if last:
            since = (datetime.fromisoformat(last) - OVERLAP).isoformat()
    return store.sync_from(source, since=since)


def granola_api_key(keychain_service: Optional[str] = DEFAULT_KEYCHAIN_SERVICE) -> Optional[str]:
    """Find the Granola API key: ``GRANOLA_API_KEY`` first, then the macOS Keychain."""
    key = os.environ.get("GRANOLA_API_KEY")
    if key:
        return key
    if keychain_service and sys.platform == "darwin":
        try:
            out = subprocess.run(
                ["security", "find-generic-password", "-s", keychain_service, "-w"],
                capture_output=True, text=True, timeout=30, check=True)
            return out.stdout.strip() or None
        except (subprocess.SubprocessError, OSError):
            return None
    return None


def make_source(name: str, keychain_service: Optional[str] = DEFAULT_KEYCHAIN_SERVICE) -> MeetingSource:
    """Build a live, refreshable source by provider name."""
    if name == "granola":
        from .adapters.granola_api import GranolaApiAdapter, GranolaClient
        key = granola_api_key(keychain_service)
        if not key:
            raise RuntimeError("no Granola API key: set GRANOLA_API_KEY or store it in the "
                               f"Keychain as '{keychain_service}'")
        return GranolaApiAdapter(GranolaClient(key))
    raise ValueError(f"no live source named {name!r} (refreshable: granola)")


class Refresher:
    """Sync-on-read: pulls recent changes from live sources, at most once per interval.

    Failures never propagate. The error is recorded in ``sync_runs`` (so
    ``status`` reports it) and the caller carries on answering from the
    archive, which is the point of keeping one.
    """

    def __init__(self, db_path: str | Path, sources: list[Callable[[], MeetingSource]],
                 min_interval: float = 300, clock: Callable[[], float] = time.monotonic):
        self.db_path = Path(db_path).expanduser()
        self.sources = sources          # factories, so credentials are read lazily
        self.min_interval = min_interval
        self._clock = clock
        self._last: Optional[float] = None

    def maybe_refresh(self) -> list[str]:
        """Refresh if the interval has passed; returns one status line per source."""
        now = self._clock()
        if self._last is not None and now - self._last < self.min_interval:
            return []
        self._last = now
        report = []
        try:
            store = Store(self.db_path)
        except Exception as exc:  # deliberate, as below: a locked or unreadable archive included
            print(f"meeting-archive: refresh failed: {exc}", file=sys.stderr)
            return [f"refresh failed: {exc}"]
        try:
            for factory in self.sources:
                try:
                    source = factory()
                    r = incremental_sync(store, source)
                    report.append(f"{source.name}: {r.inserted} new, {r.updated} updated")
                except Exception as exc:  # deliberate: a refresh must never break a read
                    report.append(f"refresh failed: {exc}")
                    print(f"meeting-archive: refresh failed: {exc}", file=sys.stderr)
        finally:
            store.close()
        return report
