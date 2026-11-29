"""Export the archive as one Markdown file per meeting.

Markdown is the archive's second, human-readable copy: it opens in any editor
(or Obsidian) with no software, and the SQLite file can be rebuilt from it.
"""

from __future__ import annotations

import re
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Optional

from .store import Store


#: Bytes of a meeting's title kept in its file name (see `safe_name`).
MAX_NAME_BYTES = 200


def _ts(value: str, tz: Optional[tzinfo]) -> datetime:
    """Parse an ISO timestamp and convert it to ``tz`` (system local if None)."""
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(tz)


def safe_name(title: str) -> str:
    """Make a title safe for file names on macOS, Windows and Linux."""
    name = re.sub(r"\s+", " ", re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", title)).strip()[:80]
    # File names are limited to 255 BYTES on every common file system, and 80
    # characters of Japanese or emoji are 240 to 320. Cut on a character
    # boundary, leaving room for the date prefix, a " (2)" and ".md".
    name = name.encode("utf-8")[:MAX_NAME_BYTES].decode("utf-8", "ignore")
    # Trailing dots and spaces are stripped LAST: cutting can expose one, and
    # Windows silently drops them, so two names would collide there.
    return name.rstrip(". ") or "Untitled"


def _yaml(value: str) -> str:
    """Quote a string for YAML front matter."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render(row, attendees, tags, tz: Optional[tzinfo] = None) -> str:
    """Render one meeting row as a Markdown document with YAML front matter."""
    start = _ts(row["start_utc"], tz)
    end = _ts(row["end_utc"], tz) if row["end_utc"] else None
    people = [(a["email"], a["name"]) for a in attendees]

    fm = ["---", f"title: {_yaml(row['title'])}", f"id: {row['id']}",
          f"source: {row['source']}", f"start: {start.isoformat()}"]
    if end:
        fm.append(f"end: {end.isoformat()}")
    if row["url"]:
        fm.append(f"url: {row['url']}")
    fm.append("attendees:" + ("" if people else " []"))
    fm += [f"  - {_yaml(f'{n} <{e}>' if n else e)}" for e, n in people]
    fm.append("tags:" + ("" if tags else " []"))
    fm += [f"  - {_yaml(t)}" for t in tags]
    if row["incomplete"]:
        fm.append("incomplete: true")
    fm.append("---")

    body = ["", f"# {row['title']}", ""]
    when = f"{start:%a %b} {start.day}, {start:%Y}, {start:%H:%M}"
    if end:
        when += f" ({round((end - start).total_seconds() / 60)} min)"
    body.append(f"**When:** {when}  ")
    if people:
        body.append("**Attendees:** " + ", ".join(n or e for e, n in people))
    body.append("")
    if row["incomplete"]:
        body += ["> **Note:** the provider withheld part of this meeting "
                 "(for example because of plan limits), so content may be shortened.", ""]
    for heading, key in [("Overview", "short_summary"), ("Summary", "summary"),
                         ("Notes", "notes"), ("Tasks", "tasks")]:
        text = (row[key] or "").strip()
        if not text:
            continue
        if key == "summary":
            # Demote the summary's own headings so they nest under ours.
            text = re.sub(r"^(#{1,5}) ", r"#\1 ", text, flags=re.M)
        body += [f"## {heading}", "", text, ""]
    body += ["## Transcript", "", (row["transcript"] or "").strip() or "_(none)_", ""]
    return "\n".join(fm + body)


def export(store: Store, out_dir: str | Path, tz: Optional[tzinfo] = None) -> int:
    """Write every meeting to ``out_dir``; returns the number of files written."""
    out = Path(out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    used: set[str] = set()
    count = 0
    for row in store.meetings():
        start = _ts(row["start_utc"], tz)
        base = f"{start:%Y-%m-%d %H%M} {safe_name(row['title'])}"
        name, n = base, 2
        while name.lower() in used:  # same title at the same minute
            name, n = f"{base} ({n})", n + 1
        used.add(name.lower())
        doc = render(row, store.attendees_of(row["id"]), store.tags_of(row["id"]), tz)
        (out / f"{name}.md").write_text(doc, encoding="utf-8")
        count += 1
    return count
