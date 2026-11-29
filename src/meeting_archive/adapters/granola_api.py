"""Granola: adaptee (REST client) and adapter for Granola's official public API.

Needs a Granola API key (``grn_...``), which Granola currently offers on its
Business and Enterprise plans. Create one in the Granola app's API settings
and pass it via the ``GRANOLA_API_KEY`` environment variable.

Granola's local cache is encrypted and its key is restricted to the Granola
app, so this adapter deliberately does not read it.

API reference: https://docs.granola.ai/introduction
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Callable, Iterator, Optional

from ..store import Meeting
from .base import MeetingSource

BASE_URL = "https://public-api.granola.ai"
USER_AGENT = "meeting-archive (+https://github.com/Alexkane/meeting-archive)"


#: Longest wait between tries. A server asking for an hour (``Retry-After:
#: 3600``) would otherwise park the sync, and inside ``mcp --refresh`` the
#: assistant's tool call with it, for an hour.
MAX_WAIT = 120.0
#: If this many records or more are fetched and every one is skipped, the
#: fault is not in the records (SPEC §5.1).
ALL_SKIPPED_FAILS_AT = 5


class GranolaError(RuntimeError):
    """An error response from the Granola API."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        #: The HTTP status, when the failure was a response rather than the network.
        self.status = status


class GranolaClient:
    """Adaptee: a minimal, dependency-free client for Granola's REST API.

    It speaks Granola's own vocabulary (notes, cursors, transcript items) and
    knows nothing about the archive; :class:`GranolaApiAdapter` translates.
    """

    def __init__(self, api_key: str, base_url: str = BASE_URL, min_interval: float = 0.25,
                 opener: Callable = urllib.request.urlopen, sleep: Callable = time.sleep):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.min_interval = min_interval   # stay well under Granola's rate limit
        self._opener = opener              # injectable for tests
        self._sleep = sleep
        self._last = 0.0

    def get(self, path: str, params: Optional[dict] = None) -> tuple[int, dict]:
        """GET a JSON endpoint; retries on 429/5xx. Returns (status, body)."""
        query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
        url = f"{self.base_url}{path}" + (f"?{query}" if query else "")
        attempts = 6
        problem = "kept failing after retries"
        for attempt in range(attempts):
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                self._sleep(wait)
            self._last = time.monotonic()
            req = urllib.request.Request(url, headers={
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            })
            retry_after = None
            try:
                with self._opener(req, timeout=60) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                if err.code == 429 or err.code >= 500:
                    # Exponential backoff, honouring Retry-After when it is a
                    # number of seconds. Its other form is a date, which
                    # float() raised on and ended the sync; that form simply
                    # falls back to the backoff.
                    try:
                        retry_after = float(err.headers.get("Retry-After")) if err.headers else None
                    except (TypeError, ValueError):
                        retry_after = None
                    problem = f"failed: HTTP {err.code}"
                else:
                    body = err.read().decode("utf-8", "replace")[:500]
                    if err.code == 413:
                        return 413, {}
                    if err.code == 401:
                        raise GranolaError("Granola rejected the API key (401). Check GRANOLA_API_KEY.",
                                           status=401) from err
                    raise GranolaError(f"GET {path} failed: HTTP {err.code} {body}", status=err.code) from err
            except (urllib.error.URLError, OSError) as err:
                # The network, not Granola: a timeout, a dropped connection, a
                # lid closed mid-request. Retried like a 5xx. Raised at once,
                # one Wi-Fi blip threw away every note a long first sync had
                # fetched, and the next attempt started again from nothing.
                # (TimeoutError and ConnectionError are OSErrors.)
                problem = f"failed: {getattr(err, 'reason', None) or err}"
            # No wait after the last try: there is nothing left to wait for.
            if attempt < attempts - 1:
                self._sleep(min(retry_after if retry_after is not None else 2 ** attempt, MAX_WAIT))
        raise GranolaError(f"GET {path} {problem}")

    def list_notes(self, updated_after: Optional[str] = None) -> Iterator[dict]:
        """Yield every accessible note summary, following pagination."""
        cursor = None
        since = granola_datetime(updated_after) if updated_after else None
        while True:
            _, page = self.get("/v1/notes", {"page_size": 30, "cursor": cursor,
                                             "updated_after": since})
            yield from page.get("notes", [])
            cursor = page.get("cursor")
            if not page.get("hasMore") or not cursor:
                return

    def get_note(self, note_id: str) -> dict:
        """Fetch one note with its transcript, paging the transcript if it is large."""
        status, note = self.get(f"/v1/notes/{note_id}", {"include": "transcript"})
        if status == 413:  # transcript too large to inline
            _, note = self.get(f"/v1/notes/{note_id}")
            note["transcript"] = list(self.transcript_pages(note_id))
        return note

    def transcript_pages(self, note_id: str) -> Iterator[dict]:
        """Yield transcript items from the paginated transcript endpoint."""
        cursor = None
        while True:
            _, page = self.get(f"/v1/notes/{note_id}/transcript", {"page_size": 100, "cursor": cursor})
            yield from page.get("transcript", [])
            cursor = page.get("cursor")
            if not page.get("hasMore") or not cursor:
                return


def granola_datetime(value: str) -> str:
    """Format any ISO-8601 timestamp the way Granola's API accepts it: UTC with a 'Z'.

    Granola rejects offsets like '+00:00' ("Invalid date"), which is what
    Python's isoformat() produces.
    """
    ts = _parse_ts(value)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(value: str) -> datetime:
    """Parse an ISO-8601 timestamp, accepting a trailing 'Z'."""
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def speaker_label(speaker: dict, owner_name: Optional[str]) -> str:
    """Best available name for a transcript speaker."""
    if speaker.get("name"):
        return speaker["name"]
    if speaker.get("attribution") == "me":
        return owner_name or "Me"
    if speaker.get("diarization_label"):
        return speaker["diarization_label"]
    return "Them" if speaker.get("attribution") == "them" or speaker.get("source") == "speaker" else "Me"


def format_transcript(items: list[dict], owner_name: Optional[str] = None) -> str:
    """Render transcript items as ``[HH:MM:SS - HH:MM:SS] Speaker: text`` lines.

    Offsets are relative to the first utterance, matching the format other
    adapters use, so transcripts from different providers read the same.
    """
    if not items:
        return ""
    t0 = _parse_ts(items[0]["start_time"])

    def offset(ts: str) -> str:
        secs = max(0, int((_parse_ts(ts) - t0).total_seconds()))
        return f"{secs // 3600:02d}:{secs % 3600 // 60:02d}:{secs % 60:02d}"

    return "\n".join(
        f"[{offset(i['start_time'])} - {offset(i['end_time'])}] "
        f"{speaker_label(i.get('speaker') or {}, owner_name)}: {i['text'].strip()}"
        for i in items
    )


class GranolaApiAdapter(MeetingSource):
    """Adapter: presents a :class:`GranolaClient` as a :class:`MeetingSource`."""

    name = "granola"

    def __init__(self, client: GranolaClient):
        self.client = client  # the adaptee, held by composition
        #: ``(id, why)`` for each note the last ``meetings()`` call left out.
        self.skipped: list[tuple[str, str]] = []

    def describe(self) -> str:
        """Record which API a sync came from."""
        return f"granola api {self.client.base_url}"

    def meetings(self, since: Optional[str] = None) -> Iterator[Meeting]:
        """Yield every note updated after ``since`` (all notes if None).

        A note that can't be fetched or translated is left out and named in
        ``skipped``; the others are still yielded (SPEC §5.1). Without this,
        one note Granola lists but won't serve (a shared note whose access was
        withdrawn answers 403) failed the whole run, and because a failed run
        never moves the incremental window on, every later run met the same
        note and failed too: nothing was archived again, with no way out.
        """
        self.skipped.clear()
        yielded = 0
        for summary in self.client.list_notes(updated_after=since):
            if summary.get("deleted_at"):
                continue  # never let a deletion upstream erase archived history
            note_id = str(summary.get("id") or "(a note without an id)")
            try:
                meeting = self.to_meeting(self.client.get_note(summary["id"]))
            except GranolaError as exc:
                # Only what is about this one note. A rejected key (401), a
                # plan without API access (402), rate limiting and the network
                # are about the account or the service, and fail the run.
                if exc.status is None or exc.status in (401, 402, 429) or exc.status >= 500:
                    raise
                self.skipped.append((note_id, f"HTTP {exc.status}"))
                continue
            except (KeyError, ValueError, TypeError, AttributeError) as exc:
                self.skipped.append((note_id, f"unexpected content: {exc!r}"))
                continue
            yielded += 1
            yield meeting
        if not yielded and len(self.skipped) >= ALL_SKIPPED_FAILS_AT:
            raise GranolaError(f"none of {len(self.skipped)} notes could be read "
                               f"(the first: {self.skipped[0][0]}, {self.skipped[0][1]})")

    def to_meeting(self, note: dict) -> Meeting:
        """Map a Granola note (from Get Note, with transcript) to a Meeting."""
        event = note.get("calendar_event") or {}
        items = note.get("transcript") or []
        owner = note.get("owner") or {}
        start = event.get("scheduled_start_time") or note["created_at"]
        end = event.get("scheduled_end_time") or (items[-1]["end_time"] if items else None)

        # Attendees plus calendar invitees, de-duplicated by email. The first
        # real name wins; an empty name, or the address repeated as the name,
        # is not a name (SPEC §4.3).
        people: dict[str, Optional[str]] = {}
        for p in (note.get("attendees") or []) + (event.get("invitees") or []):
            email = (p.get("email") or "").lower()
            if not email:
                continue
            name = p.get("name") or None
            if name and name.lower() == email:
                name = None
            people[email] = people.get(email) or name

        return Meeting(
            source=self.name,
            source_id=note["id"],
            title=note.get("title") or event.get("event_title") or "Untitled",
            start_utc=start,
            end_utc=end,
            raw=note,
            summary=note.get("summary_markdown") or note.get("summary_text") or "",
            notes=note.get("private_notes_markdown") or note.get("private_notes_text") or "",
            transcript=format_transcript(items, owner.get("name")),
            url=note.get("web_url"),
            attendees=sorted(people.items()),
            # Granola has folders rather than tags; archive folder names as tags.
            tags=[f["name"] for f in note.get("folder_membership") or [] if f.get("name")],
        )
