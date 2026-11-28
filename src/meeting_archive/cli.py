"""Command-line interface: ``meeting-archive <command>``.

Run ``meeting-archive --help`` for the full list. The database path comes
from ``--db`` or the ``MEETING_ARCHIVE_DB`` environment variable, defaulting
to ``~/MeetingArchive/meetings.db``.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import __version__, markdown
from .adapters.jamie_csv import JamieCsvAdapter, JamieExport
from .store import Store

DEFAULT_DB = Path.home() / "MeetingArchive" / "meetings.db"


def _open(args) -> Store:
    """Open (creating if needed) the store named by --db."""
    path = Path(args.db).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    return Store(path)


def _report(source: str, result) -> None:
    """Print a one-line summary of a sync run."""
    print(f"{source}: {result.seen} seen, {result.inserted} new, "
          f"{result.updated} updated, {result.unchanged} unchanged")


def cmd_import_jamie(args) -> int:
    """Import a Jamie export CSV."""
    store = _open(args)
    source = JamieCsvAdapter(JamieExport(args.csv), incomplete_ids=args.incomplete or ())
    _report(source.name, store.sync_from(source))
    return 0


def cmd_sync_granola(args) -> int:
    """Pull new and changed notes from the Granola API."""
    from .sync import incremental_sync, make_source
    try:
        source = make_source("granola", args.keychain_service)
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 2
    _report(source.name, incremental_sync(_open(args), source, full=args.full))
    return 0


def cmd_search(args) -> int:
    """Full-text search across titles, summaries, notes, tasks and transcripts."""
    store = _open(args)
    rows = store.search(args.query, limit=args.limit)
    for r in rows:
        print(f"{r['start_utc'][:10]}  {r['title']}  ({r['id']})\n    {r['snippet']}")
    if not rows:
        print("no matches")
    return 0


def cmd_export_markdown(args) -> int:
    """Write one Markdown file per meeting."""
    n = markdown.export(_open(args), args.out_dir)
    print(f"wrote {n} files to {args.out_dir}")
    return 0


def cmd_backup(args) -> int:
    """Write a dated snapshot of the database, keeping the newest N."""
    target = _open(args).backup(args.dest_dir, daily=args.daily, weekly=args.weekly,
                                monthly=args.monthly, compress=not args.no_compress)
    print(f"backup written: {target}")
    return 0


def cmd_status(args) -> int:
    """Show per-source counts and sync health; exits 1 if a source looks stale."""
    store = _open(args)
    rows = {r["source"]: r for r in store.stats()}
    now = datetime.now(timezone.utc)
    stale = False
    for r in rows.values():
        span = f", {r['first'][:10]} → {r['last'][:10]}" if r["meetings"] else ""
        print(f"{r['source']}: {r['meetings']} meetings ({r['incomplete']} incomplete){span}; "
              f"last run {r['last_run']} [{r['last_status']}]")
        if args.max_age_days and r["source"] in args.watch:
            last_ok = datetime.fromisoformat(r["last_ok"]) if r["last_ok"] else None
            if not last_ok or now - last_ok > timedelta(days=args.max_age_days):
                print(f"  WARNING: no successful {r['source']} sync in {args.max_age_days} days")
                stale = True
    # A watched source that has never run at all is the most stale of all.
    for source in args.watch:
        if source not in rows:
            print(f"{source}: never synced")
            print(f"  WARNING: no successful {source} sync yet")
            stale = True
    return 1 if stale else 0


def cmd_mcp(args) -> int:
    """Serve the archive to AI assistants over MCP (stdio), optionally refreshing live sources."""
    from functools import partial

    from .mcp_server import ArchiveReader, serve
    from .sync import Refresher, make_source
    refresher = None
    if args.refresh:
        _open(args).close()  # make sure the archive exists before opening it read-only
        refresher = Refresher(args.db, [partial(make_source, n, args.keychain_service)
                                        for n in args.refresh],
                              min_interval=args.refresh_interval)
    try:
        reader = ArchiveReader(args.db)
    except FileNotFoundError as exc:
        print(exc, file=sys.stderr)  # stdout is reserved for the protocol
        return 2
    serve(reader, refresher=refresher)
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Define the CLI."""
    p = argparse.ArgumentParser(prog="meeting-archive", description=__doc__.splitlines()[0])
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--db", default=os.environ.get("MEETING_ARCHIVE_DB", str(DEFAULT_DB)),
                   help="path to the SQLite archive (default: %(default)s)")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("import-jamie", help="import a Jamie 'Export meetings' CSV")
    s.add_argument("csv")
    s.add_argument("--incomplete", nargs="*", metavar="MEETING_ID",
                   help="Jamie meeting ids your plan locked (content is shortened)")
    s.set_defaults(func=cmd_import_jamie)

    s = sub.add_parser("sync-granola", help="pull notes from the Granola API")
    s.add_argument("--full", action="store_true", help="re-fetch everything, not just recent changes")
    s.add_argument("--keychain-service", default="granola-api-key",
                   help="macOS Keychain item holding the key, used when GRANOLA_API_KEY is unset")
    s.set_defaults(func=cmd_sync_granola)

    s = sub.add_parser("search", help="full-text search (SQLite FTS5 syntax)")
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=20)
    s.set_defaults(func=cmd_search)

    s = sub.add_parser("export-markdown", help="write one Markdown file per meeting")
    s.add_argument("out_dir")
    s.set_defaults(func=cmd_export_markdown)

    s = sub.add_parser("backup", help="write a verified, compressed, dated snapshot")
    s.add_argument("dest_dir")
    s.add_argument("--daily", type=int, default=7, help="keep the last N days (default: %(default)s)")
    s.add_argument("--weekly", type=int, default=4, help="keep the last N weeks (default: %(default)s)")
    s.add_argument("--monthly", type=int, default=12, help="keep the last N months (default: %(default)s)")
    s.add_argument("--no-compress", action="store_true", help="write a plain .db instead of .db.gz")
    s.set_defaults(func=cmd_backup)

    s = sub.add_parser("status", help="show counts and sync health")
    s.add_argument("--max-age-days", type=float, default=2,
                   help="warn (exit 1) if a watched source hasn't synced in this long")
    s.add_argument("--watch", nargs="*", default=["granola"],
                   help="sources expected to sync regularly (default: granola)")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("mcp", help="serve the archive to AI assistants over MCP (stdio)")
    s.add_argument("--refresh", action="append", choices=["granola"], default=[],
                   help="sync-on-read: pull recent changes from this live source before answering")
    s.add_argument("--refresh-interval", type=float, default=300,
                   help="minimum seconds between refreshes (default: %(default)s)")
    s.add_argument("--keychain-service", default="granola-api-key",
                   help="macOS Keychain item holding the Granola key")
    s.set_defaults(func=cmd_mcp)
    return p


def main(argv=None) -> int:
    """Entry point for the ``meeting-archive`` command."""
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
