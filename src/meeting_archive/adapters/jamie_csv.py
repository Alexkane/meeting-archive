"""Jamie (meetjamie.ai): adaptee and adapter for Jamie's CSV export.

Get the file in Jamie under Settings > Data > Export meetings; Jamie emails a
download link that works for 24 hours. The CSV has one row per meeting with
these columns:

    meeting_id, title, start_time, end_time, attendees, tags,
    short_summary, summary, notes, tasks, transcript

Jamie does not mark meetings that were shortened because your plan locked
them. Pass their ids via ``incomplete_ids`` if you know them, so the archive
records that their content is partial.
"""

from __future__ import annotations

import csv
import re
import sys
from pathlib import Path
from typing import Iterable, Iterator, Optional

from ..store import Meeting
from .base import MeetingSource

_NAMED = re.compile(r"^(.*?)\s*<([^<>]+)>$")
REQUIRED_COLUMNS = {"meeting_id", "title", "start_time", "transcript"}


class JamieExport:
    """Adaptee: a Jamie export file, exposing its rows exactly as Jamie wrote them."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def rows(self) -> Iterator[dict[str, str]]:
        """Yield each CSV row as a dict of Jamie's column names to strings."""
        # Transcripts can be far larger than csv's default 128 KB field limit.
        csv.field_size_limit(sys.maxsize)
        with open(self.path, encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            missing = REQUIRED_COLUMNS - set(reader.fieldnames or ())
            if missing:
                raise ValueError(f"{self.path.name} is not a Jamie export: "
                                 f"missing columns {sorted(missing)}")
            yield from reader


def parse_attendees(value: str) -> list[tuple[str, Optional[str]]]:
    """Split Jamie's ';'-separated attendees, which mix ``email`` and ``Name <email>``."""
    out: list[tuple[str, Optional[str]]] = []
    for part in value.split(";"):
        part = part.strip()
        # Parsed by hand: email.utils.parseaddr in Python 3.13+ rejects
        # "addr <addr>", a form Jamie actually emits.
        match = _NAMED.match(part)
        name, email = (match.group(1).strip().strip('"'), match.group(2).strip()) if match else ("", part)
        if "@" not in email:
            continue
        # Jamie sometimes repeats the address as the display name; drop that.
        out.append((email.lower(), name if name and name.lower() != email.lower() else None))
    return out


class JamieCsvAdapter(MeetingSource):
    """Adapter: presents a :class:`JamieExport` as a :class:`MeetingSource`."""

    name = "jamie"

    def __init__(self, export: JamieExport, incomplete_ids: Iterable[str] = ()):
        self.export = export                      # the adaptee, held by composition
        self.incomplete_ids = set(incomplete_ids)

    def describe(self) -> str:
        """Record which export file a sync came from."""
        return f"jamie csv {self.export.path.name}"

    def meetings(self, since: Optional[str] = None) -> Iterator[Meeting]:
        """Translate every export row; ``since`` is ignored (a file has no history)."""
        for row in self.export.rows():
            yield self.to_meeting(row)

    def to_meeting(self, r: dict[str, str]) -> Meeting:
        """Map one Jamie row to a Meeting."""
        # A row shorter than the header comes back with None for the missing
        # columns, and a longer one with its extra fields under the key None.
        # Either made the whole import fail (the Mac app imports the same file
        # fine): missing columns are empty, extra fields are dropped.
        r = {k: ("" if v is None else v) for k, v in r.items() if k is not None}
        return Meeting(
            source=self.name,
            source_id=r["meeting_id"],
            title=r["title"] or "Untitled",
            start_utc=r["start_time"],
            end_utc=r.get("end_time") or None,
            raw=dict(r),
            short_summary=r.get("short_summary", ""),
            summary=r.get("summary", ""),
            notes=r.get("notes", ""),
            tasks=r.get("tasks", ""),
            transcript=r["transcript"],
            incomplete=r["meeting_id"] in self.incomplete_ids,
            attendees=parse_attendees(r.get("attendees", "")),
            tags=[t.strip() for t in r.get("tags", "").split(";") if t.strip()],
        )
