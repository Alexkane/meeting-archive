"""A record of what AI assistants asked the MCP server for.

The archive is the user's, and so is the knowledge of who has been reading it.
Each time an assistant opens a session, searches, lists or reads a meeting, one
line goes into a JSON Lines file: when, which client, what it asked for and how
much came back. Never the content itself: that is already in the archive, and a
second copy of transcripts in a log would be one more file to protect.

The log is a file of its own, not a table in the archive. The MCP server opens
the archive read-only so that nothing an assistant does can change a meeting,
and writing its own activity there would break that. A plain text file can also
be read, kept or deleted by its owner with no tool at all.

Format and location are in SPEC.md §8.1; the macOS app writes the same file.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

CONNECTED = "connected"
# Past this size the oldest half is dropped. A megabyte is roughly five
# thousand entries: years of ordinary use.
MAX_BYTES = 1_000_000
ENV = "MEETING_ARCHIVE_ACTIVITY_LOG"


def default_path() -> Optional[Path]:
    """Where the log goes, or None when logging is switched off.

    ``MEETING_ARCHIVE_ACTIVITY_LOG`` names another file; set to an empty string
    it turns the log off. Otherwise the log lives with per-user application
    data, not beside the archive: the archive's folder is the user's to copy
    and share, and this file names what they searched for.
    """
    override = os.environ.get(ENV)
    if override is not None:
        return Path(override).expanduser() if override else None
    if sys.platform == "darwin":
        # The same file the macOS app keeps, so its Settings shows what any
        # assistant asked, whichever of the two served it.
        return Path.home() / "Library/Application Support/Meeting Archive/assistant-activity.jsonl"
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(state) / "meeting-archive/assistant-activity.jsonl"


def now() -> str:
    """The current time in the archive's canonical form (SPEC §4.1)."""
    t = datetime.now(timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


class ActivityLog:
    """Appends to, reads and trims the log file."""

    def __init__(self, path: str | Path, max_bytes: int = MAX_BYTES):
        self.path = Path(path).expanduser()
        self.max_bytes = max_bytes

    def append(self, entry: dict) -> None:
        """Add one entry. Raises OSError; callers that must not fail use :class:`Recorder`."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(entry, ensure_ascii=False) + "\n").encode()
        # O_APPEND makes each write land whole at the end even with two servers
        # running (two assistants at once), and 0600 keeps search terms and
        # meeting titles private to this account.
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
            size = os.fstat(fd).st_size
        finally:
            os.close(fd)
        if size > self.max_bytes:
            self._trim()

    def _trim(self) -> None:
        """Keep the newest half, rewritten atomically so a reader sees the old file or the new one.

        An entry another server appends during the rewrite can be lost; that is
        one line of history, once per megabyte.
        """
        lines = [l for l in self.path.read_text(encoding="utf-8", errors="replace").split("\n") if l]
        keep = lines[len(lines) - len(lines) // 2:]
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, ("\n".join(keep) + "\n").encode())
        finally:
            os.close(fd)
        os.replace(tmp, self.path)

    def entries(self, limit: int = 500) -> list[dict]:
        """The newest entries first. A line that doesn't parse (half-written, or from a future version) is skipped."""
        try:
            lines = [l for l in self.path.read_text(encoding="utf-8", errors="replace").split("\n") if l]
        except OSError:
            return []
        found = []
        for line in reversed(lines[-limit:] if limit else lines):
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict) and "at" in entry and "event" in entry:
                found.append(entry)
        return found

    def clear(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


class Recorder:
    """Writes the log on the server's behalf, remembering which client it is talking to.

    Every method swallows its own failures. The log is a courtesy to the
    archive's owner; an assistant's question must be answered whether or not
    it could be written down (a full disk, a read-only home).
    """

    def __init__(self, log: ActivityLog):
        self.log = log
        self.client: Optional[str] = None

    def _write(self, entry: dict) -> None:
        try:
            self.log.append(entry)
        except OSError as exc:
            print(f"meeting-archive: activity not recorded: {exc}", file=sys.stderr)

    def connected(self, client: Optional[str]) -> None:
        """An assistant opened a session; `client` is the name it gave in its handshake."""
        self.client = client if isinstance(client, str) and client else None
        self._write(self._entry(CONNECTED))

    def _entry(self, event: str) -> dict:
        entry: dict[str, Any] = {"at": now()}
        if self.client:
            entry["client"] = self.client
        entry["event"] = event
        return entry

    def tool(self, name: str, arguments: dict, result: Any = None, error: Optional[str] = None) -> None:
        """Record one tool call. `result` is the tool's data before it is wrapped as MCP content."""
        entry = self._entry(name)

        def argument(key: str, field: str) -> None:
            value = arguments.get(key)
            if value:
                entry[field] = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)

        if name == "search_meetings":
            argument("query", "query")
            if isinstance(result, list):
                entry["results"] = len(result)
        elif name == "list_meetings":
            argument("from_date", "from_date")
            argument("to_date", "to_date")
            argument("attendee", "attendee")
            if isinstance(result, list):
                entry["results"] = len(result)
        else:
            argument("id", "meeting_id")
            if isinstance(result, dict):
                if isinstance(result.get("title"), str):
                    entry["title"] = result["title"]
                if isinstance(result.get("transcript"), str):
                    # Characters, the unit the tool itself pages in.
                    entry["characters"] = len(result["transcript"])
        if error is not None:
            entry["error"] = error
        self._write(entry)


# -- Reading an entry back as words ------------------------------------------

def who(entry: dict) -> str:
    """Who asked, in words a person uses. Clients name themselves however they like."""
    client = entry.get("client") or ""
    return {"": "An assistant", "claude-ai": "Claude", "claude-code": "Claude Code"}.get(client.lower(), client)


def what(entry: dict) -> str:
    """What happened, as a plain phrase: Searched for “budget”."""
    event = entry.get("event")
    if event == CONNECTED:
        return "Connected"
    if event == "search_meetings":
        return f"Searched for “{entry.get('query', '')}”"
    if event == "list_meetings":
        parts = []
        if entry.get("from_date"):
            parts.append(f"from {str(entry['from_date'])[:10]}")
        if entry.get("to_date"):
            parts.append(f"to {str(entry['to_date'])[:10]}")
        if entry.get("attendee"):
            parts.append(f"with {entry['attendee']}")
        return "Listed meetings " + " ".join(parts) if parts else "Listed recent meetings"
    if event == "get_meeting":
        return f"Read “{entry.get('title') or entry.get('meeting_id') or 'a meeting'}”"
    return str(event)


def outcome(entry: dict) -> Optional[str]:
    """What it got back: 4 meetings, 12,400 characters of transcript, or why it failed."""
    if entry.get("error") is not None:
        return f"Failed: {entry['error']}"
    if isinstance(entry.get("results"), int):
        n = entry["results"]
        return f"{n} meeting{'' if n == 1 else 's'}"
    if isinstance(entry.get("characters"), int):
        n = entry["characters"]
        return f"{n:,} character{'' if n == 1 else 's'} of transcript"
    return None
