"""A minimal MCP server over the archive, so AI assistants read your meetings from it.

Why: when a note-taker removes or paywalls its own MCP server, the assistant
loses your meeting history with it. Serving the archive yourself means
switching providers never changes what the assistant can see.

Implements just enough of the Model Context Protocol (JSON-RPC 2.0, one
message per line over stdin/stdout) to expose three read-only tools:
``search_meetings``, ``list_meetings`` and ``get_meeting``. Standard library
only. Queries use a read-only connection, so no tool call can modify the archive.

Optionally it acts as a proxy for live providers (sync-on-read): with a
:class:`~meeting_archive.sync.Refresher`, each tool call first pulls recent
changes from e.g. Granola into the archive, then answers from the archive.
Every read therefore also extends your backup, and if the provider is down or
gone, answers still come from what is already archived.

With a :class:`~meeting_archive.activity.Recorder` it also keeps a record of
what each assistant asked for (never the content), in a file of its own.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional, TextIO

from . import __version__
from .store import canonical_utc

DEFAULT_PROTOCOL = "2025-06-18"
TRANSCRIPT_PAGE = 40_000  # characters per get_meeting call
#: Sources that sync on their own. Only these can be "behind" (SPEC §8.2).
LIVE_SOURCES = ("granola",)
#: A live source with no successful sync for this long is reported to the
#: assistant with its results. Two days, like `status --max-age-days`: a
#: nightly job is a day behind by design just before it runs.
STALE_AFTER = timedelta(days=2)
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")

TOOLS = [
    {
        "name": "search_meetings",
        "description": (
            "Full-text search across every archived meeting from every note-taker "
            "(titles, AI summaries, notes, tasks and full transcripts). Returns "
            "matching meetings, best first, with a short excerpt. Plain words are "
            "fine; FTS5 syntax (\"exact phrase\", OR, NOT, prefix*) also works."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Words or phrase to search for"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "list_meetings",
        "description": (
            "List archived meetings, newest first, optionally filtered by date range "
            "and/or an attendee's email address. Use this to browse a period or find "
            "every meeting with someone."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "from_date": {"type": "string", "description": (
                    "First day to include, as YYYY-MM-DD in the user's local time zone "
                    "(e.g. 2026-09-01), or an ISO-8601 timestamp")},
                "to_date": {"type": "string", "description": (
                    "Last day to include, as YYYY-MM-DD in the user's local time zone, "
                    "or an ISO-8601 timestamp")},
                "attendee": {"type": "string", "description": "Email address or part of one"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
        },
    },
    {
        "name": "get_meeting",
        "description": (
            "Get one meeting by id: metadata, attendees, summary, notes, tasks and "
            "the transcript. Long transcripts are returned in pages; pass the "
            "returned next_offset as transcript_offset to continue."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Meeting id, e.g. 'granola:not_…' or 'jamie:…'"},
                "transcript_offset": {"type": "integer", "minimum": 0, "default": 0},
            },
            "required": ["id"],
        },
    },
]


class ToolError(Exception):
    """A tool failed in a way the assistant should see and can recover from."""


def date_bound(name: str, value: str, end: bool) -> tuple[str, str]:
    """Turn a ``from_date``/``to_date`` argument into ``(comparison, canonical UTC time)``.

    A bare date is a day **where the user is**, not a UTC day. Compared as UTC
    (as this once did), "yesterday" asked from Sydney left out every meeting
    before 11:00 and added this morning's, and from New York lost every
    meeting after 19:00: a confidently wrong list, with nothing to show it.

    Anything that isn't a date or a timestamp is an error the assistant can
    see and correct. Passed to SQLite, ``"last week"`` or ``"2026-3-5"``
    simply matched nothing, which reads as "there were no meetings".
    """
    try:
        if not isinstance(value, str):
            raise ValueError  # a number, say: an error to correct, not a crash
        text = value.strip()
        if _DAY.match(text):
            day = date.fromisoformat(text) + timedelta(days=1 if end else 0)
            # A naive datetime's astimezone() reads it as local time.
            moment = datetime(day.year, day.month, day.day).astimezone()
            return ("<" if end else ">="), canonical_utc(moment.isoformat())
        moment = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.astimezone()   # no offset given: the user's local time
        return ("<=" if end else ">="), canonical_utc(moment.isoformat())
    except (ValueError, OverflowError, OSError):
        raise ToolError(f"{name} must be a date like 2026-09-01 or an ISO-8601 timestamp, "
                        f"not {value!r}") from None


class ArchiveReader:
    """Read-only queries against the archive file."""

    def __init__(self, path: str | Path):
        path = Path(path).expanduser()
        if not path.exists():
            raise FileNotFoundError(f"no archive at {path}")
        # mode=ro: this process cannot write to the archive, whatever it is asked.
        # as_uri() percent-encodes the path: pasted in raw, a folder named
        # "50% done" or "notes?" changed what the URI meant.
        self.db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        self.db.row_factory = sqlite3.Row

    def staleness(self, now: Optional[datetime] = None) -> list[str]:
        """One sentence per live source the archive is behind on (SPEC §8.2).

        Results from a stale archive look exactly like results from a current
        one. Without this an assistant asked "did I meet Sam this week?" says
        no, when the truth is that nothing has been copied for three weeks.
        """
        now = now or datetime.now(timezone.utc)
        notes = []
        for source in LIVE_SOURCES:
            row = self.db.execute(
                "SELECT count(*) AS runs, max(CASE WHEN status = 'ok' THEN started_at END) AS last_ok "
                "FROM sync_runs WHERE source = ?", (source,)).fetchone()
            if not row["runs"]:
                continue  # never connected: nothing of this source's is expected here
            if not row["last_ok"]:
                notes.append(f"Note: {source} has never synced successfully, so its meetings "
                             "may be missing from these results.")
                continue
            try:
                last = datetime.fromisoformat(row["last_ok"].replace("Z", "+00:00"))
            except ValueError:
                continue
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            if now - last > STALE_AFTER:
                notes.append(f"Note: {source} has not synced since {last.astimezone(timezone.utc):%Y-%m-%d}, "
                             "so meetings after that may be missing from these results.")
            elif self.db.execute("SELECT status FROM sync_runs WHERE source = ? ORDER BY id DESC LIMIT 1",
                                 (source,)).fetchone()[0] == "error":
                # Recent enough overall, but the newest attempt didn't work:
                # the meeting from ten minutes ago is the one that is missing.
                notes.append(f"Note: the last check of {source} for new meetings failed, "
                             "so the newest may be missing from these results.")
        return notes

    def _attendees(self, meeting_id: str) -> list[str]:
        """Attendees as 'Name <email>' or bare email."""
        return [f"{r['name']} <{r['email']}>" if r["name"] else r["email"]
                for r in self.db.execute(
                    "SELECT email, name FROM attendees WHERE meeting_id = ? ORDER BY email",
                    (meeting_id,))]

    def search(self, query: str, limit: int = 10) -> list[dict]:
        """Full-text search; falls back to plain words if the query isn't valid FTS5."""
        sql = """SELECT m.id, m.source, m.title, m.start_utc,
                        snippet(meetings_fts, -1, '«', '»', ' … ', 16) AS excerpt
                 FROM meetings_fts JOIN meetings m ON m.rowid = meetings_fts.rowid
                 WHERE meetings_fts MATCH ? ORDER BY rank LIMIT ?"""
        try:
            rows = self.db.execute(sql, (query, limit)).fetchall()
        except sqlite3.OperationalError:
            # Assistants send things like "Q3-budget" that FTS5 parses as syntax;
            # retry matching any of the words literally, best matches ranked first.
            words = re.findall(r"\w+", query)
            if not words:
                return []
            rows = self.db.execute(sql, (" OR ".join(f'"{w}"' for w in words), limit)).fetchall()
        return [dict(r) for r in rows]

    def list(self, from_date: Optional[str] = None, to_date: Optional[str] = None,
             attendee: Optional[str] = None, limit: int = 50) -> list[dict]:
        """Meetings newest first, filtered by date range and attendee email."""
        where, params = [], []
        for name, value, end in (("from_date", from_date, False), ("to_date", to_date, True)):
            if value:
                comparison, moment = date_bound(name, value, end)
                where.append(f"m.start_utc {comparison} ?")
                params.append(moment)
        if attendee:
            where.append("m.id IN (SELECT meeting_id FROM attendees WHERE email LIKE ?)")
            params.append(f"%{attendee}%")
        sql = ("SELECT m.id, m.source, m.title, m.start_utc, m.short_summary FROM meetings m"
               + (" WHERE " + " AND ".join(where) if where else "")
               + " ORDER BY m.start_utc DESC LIMIT ?")
        return [dict(r) for r in self.db.execute(sql, (*params, limit))]

    def get(self, meeting_id: str, transcript_offset: int = 0) -> dict:
        """One meeting with a page of its transcript."""
        if transcript_offset < 0:
            # Python would slice from the END, so -100 returned the last 100
            # characters with "next_offset: null", while the Mac app returned
            # the first page. Neither is what a page offset means.
            raise ToolError("transcript_offset must be 0 or more")
        row = self.db.execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
        if not row:
            raise ToolError(f"no meeting with id {meeting_id!r}; use search_meetings or list_meetings to find ids")
        transcript = row["transcript"] or ""
        page = transcript[transcript_offset:transcript_offset + TRANSCRIPT_PAGE]
        end = transcript_offset + len(page)
        out = {k: row[k] for k in ("id", "source", "title", "start_utc", "end_utc", "url",
                                   "short_summary", "summary", "notes", "tasks")}
        out["attendees"] = self._attendees(meeting_id)
        out["tags"] = [r[0] for r in self.db.execute(
            "SELECT tag FROM tags WHERE meeting_id = ? ORDER BY tag", (meeting_id,))]
        if row["incomplete"]:
            out["note"] = "The provider withheld part of this meeting (e.g. plan limits); content may be shortened."
        out["transcript"] = page
        out["transcript_total_chars"] = len(transcript)
        out["next_offset"] = end if end < len(transcript) else None
        return out


class Server:
    """Dispatches MCP JSON-RPC messages to an :class:`ArchiveReader`."""

    def __init__(self, reader: ArchiveReader, refresher=None, activity=None):
        self.reader = reader
        self.refresher = refresher  # optional sync-on-read (see meeting_archive.sync)
        self.activity = activity    # optional record of what was asked (see meeting_archive.activity)
        self.tools: dict[str, Callable[..., Any]] = {
            "search_meetings": lambda a: self.reader.search(a["query"], int(a.get("limit", 10))),
            "list_meetings": lambda a: self.reader.list(a.get("from_date"), a.get("to_date"),
                                                        a.get("attendee"), int(a.get("limit", 50))),
            "get_meeting": lambda a: self.reader.get(a["id"], int(a.get("transcript_offset", 0))),
        }

    def handle(self, msg: dict) -> Optional[dict]:
        """Handle one request; returns the response, or None for notifications."""
        method, msg_id = msg.get("method"), msg.get("id")
        if msg_id is None:
            return None  # notifications (e.g. notifications/initialized) need no reply
        try:
            if method == "initialize":
                if self.activity is not None:
                    client = ((msg.get("params") or {}).get("clientInfo") or {}).get("name")
                    self.activity.connected(client)
                result = {
                    "protocolVersion": (msg.get("params") or {}).get("protocolVersion", DEFAULT_PROTOCOL),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "meeting-archive", "version": __version__},
                    "instructions": ("Meetings from every note-taker the user has used, in one "
                                     "archive. Search here before concluding a meeting isn't recorded."),
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                result = self._call(msg.get("params") or {})
            else:
                return {"jsonrpc": "2.0", "id": msg_id,
                        "error": {"code": -32601, "message": f"method not found: {method}"}}
        except Exception as exc:  # never let one bad request kill the server
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32603, "message": str(exc)}}
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def _call(self, params: dict) -> dict:
        """Run a tool; tool failures are returned as isError results, per MCP."""
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in self.tools:
            return {"isError": True, "content": [{"type": "text", "text": f"unknown tool: {name}"}]}
        if self.refresher is not None:
            self.refresher.maybe_refresh()  # never raises; failures are logged
        try:
            data = self.tools[name](args)
        except (ToolError, KeyError, ValueError, sqlite3.Error) as exc:
            if self.activity is not None:
                self.activity.tool(name, args, error=str(exc))
            return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
        if self.activity is not None:
            self.activity.tool(name, args, result=data)
        content = [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=1)}]
        # A separate block, so the result itself keeps its shape (SPEC §8.2).
        # Only where "is there a meeting?" is being asked: get_meeting returns
        # a meeting that is there.
        if name in ("search_meetings", "list_meetings"):
            try:
                notes = self.reader.staleness()
            except sqlite3.Error:
                notes = []
            if notes:
                content.append({"type": "text", "text": "\n".join(notes)})
        return {"content": content}


def serve(reader: ArchiveReader, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout,
          refresher=None, activity=None) -> None:
    """Read newline-delimited JSON-RPC from stdin and answer on stdout until EOF."""
    server = Server(reader, refresher, activity)
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            reply: Optional[dict] = {"jsonrpc": "2.0", "id": None,
                                     "error": {"code": -32700, "message": "parse error"}}
        else:
            reply = server.handle(msg)
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            stdout.flush()
