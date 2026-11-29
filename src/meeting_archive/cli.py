"""Command-line interface: ``meeting-archive <command>``.

Run ``meeting-archive --help`` for the full list. The database path comes
from ``--db`` or the ``MEETING_ARCHIVE_DB`` environment variable, defaulting
to ``~/MeetingArchive/meetings.db``.
"""

from __future__ import annotations

import argparse
import os
import plistlib
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import __version__, markdown
from .adapters.jamie_csv import JamieCsvAdapter, JamieExport
from .store import NotAnArchive, Store

DEFAULT_DB = Path.home() / "MeetingArchive" / "meetings.db"
#: launchd label of the nightly job. The macOS app looks for this agent by
#: name (MACOS_APP.md, "Coexisting with the CLI"), so it must not change.
NIGHTLY_LABEL = "com.meeting-archive.nightly"


def _open(args) -> Store:
    """Open (creating if needed) the store named by --db."""
    path = Path(args.db).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    return Store(path)


def _report(source: str, result) -> None:
    """Print a one-line summary of a sync run."""
    print(f"{source}: {result.seen} seen, {result.inserted} new, "
          f"{result.updated} updated, {result.unchanged} unchanged")
    # A skipped record is kept out of the archive but never out of sight.
    for record, why in result.skipped:
        print(f"  skipped {record}: {why}", file=sys.stderr)


def cmd_import_jamie(args) -> int:
    """Import a Jamie export CSV."""
    store = _open(args)
    source = JamieCsvAdapter(JamieExport(args.csv), incomplete_ids=args.incomplete or ())
    _report(source.name, store.sync_from(source))
    if args.incomplete:
        # Set directly as well. The flag isn't part of Jamie's record, so a
        # meeting imported before counts as unchanged and the import above
        # leaves it as it was: `--incomplete` on a second run did nothing.
        marked = store.mark_incomplete(source.name, args.incomplete)
        if marked:
            print(f"{source.name}: {marked} marked incomplete")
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


def cmd_restore(args) -> int:
    """Replace the archive's content with a snapshot, keeping a copy of what was there."""
    try:
        restored = _open(args).restore(args.snapshot)
    except (NotAnArchive, FileNotFoundError, OSError) as exc:
        print(f"nothing was changed: {exc}", file=sys.stderr)
        return 1
    print(f"restored {restored.meetings} meetings from {args.snapshot}")
    print(f"the previous archive ({restored.previous_meetings} meetings) was kept as {restored.safety_copy}")
    return 0


def _print_status(store: Store, watch: list[str], max_age_days: float) -> bool:
    """Print per-source counts and sync health; returns True if a watched source is stale."""
    rows = {r["source"]: r for r in store.stats()}
    now = datetime.now(timezone.utc)
    stale = False
    for r in rows.values():
        span = f", {r['first'][:10]} → {r['last'][:10]}" if r["meetings"] else ""
        print(f"{r['source']}: {r['meetings']} meetings ({r['incomplete']} incomplete){span}; "
              f"last run {r['last_run']} [{r['last_status']}]")
        if max_age_days and r["source"] in watch:
            last_ok = datetime.fromisoformat(r["last_ok"]) if r["last_ok"] else None
            if not last_ok or now - last_ok > timedelta(days=max_age_days):
                print(f"  WARNING: no successful {r['source']} sync in {max_age_days} days")
                stale = True
    # A watched source that has never run at all is the most stale of all.
    for source in watch:
        if source not in rows:
            print(f"{source}: never synced")
            print(f"  WARNING: no successful {source} sync yet")
            stale = True
    return stale


def cmd_status(args) -> int:
    """Show per-source counts and sync health; exits 1 if a source looks stale."""
    return 1 if _print_status(_open(args), args.watch, args.max_age_days) else 0


def notify(message: str) -> None:
    """Report a failure on stderr (the nightly job's log) and as a macOS notification.

    The notification is the point of the nightly job: a sync or backup that
    fails at 03:17 must not go unnoticed. It is best effort; the log line is not.
    """
    print(f"meeting-archive: {message}", file=sys.stderr)
    if sys.platform != "darwin":
        return
    try:
        # The message is passed as an argument, not pasted into the script:
        # an error text containing a quote would otherwise break the
        # AppleScript (or be run as part of it).
        subprocess.run(["osascript", "-e", "on run argv",
                        "-e", 'display notification (item 1 of argv) with title "meeting-archive"',
                        "-e", "end run", message], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


def cmd_nightly(args) -> int:
    """Sync, back up and check health in one go; notify if anything fails.

    This is what the scheduled job runs (see ``install-nightly``). Each step
    runs even if an earlier one failed: a Granola outage must not also cost
    that night's backup.
    """
    from .sync import incremental_sync, make_source
    store = _open(args)
    failed = False
    if not args.no_granola:
        try:
            source = make_source("granola", args.keychain_service)
            _report(source.name, incremental_sync(store, source))
        except Exception as exc:  # deliberate: report it, then carry on to the backup
            notify(f"Granola sync failed: {exc}")
            failed = True
    if args.backup_dir:
        try:
            print(f"backup written: {store.backup(args.backup_dir)}")
        except Exception as exc:  # deliberate: still run the health check
            notify(f"backup failed: {exc}")
            failed = True
    # Without Granola there is no source expected to sync regularly, so
    # nothing can be stale.
    if _print_status(store, [] if args.no_granola else ["granola"], args.max_age_days):
        notify("a source hasn't synced recently; run: meeting-archive status")
        failed = True
    return 1 if failed else 0


def _launchctl(*arguments: str) -> int:
    """Run ``launchctl``; returns its exit code. Separate so tests can stand in for it."""
    return subprocess.run(["launchctl", *arguments], capture_output=True, timeout=60).returncode


def _installed_for(python: str) -> bool:
    """Whether ``python`` can import this package the way launchd will run it.

    launchd starts the job with no PYTHONPATH and no working directory, so a
    package that only imports because of either (a source checkout that was
    never installed) would schedule fine and then fail every night at 03:17.
    """
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    try:
        return subprocess.run([python, "-c", "import meeting_archive"], cwd="/", env=env,
                              capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


#: Run by /bin/sh with the interpreter as $0 (see `cmd_install_nightly`).
#: Exit 78 is sysexits' EX_CONFIG.
NIGHTLY_WRAPPER = """if [ -x "$0" ]; then exec "$0" "$@"; fi
echo "meeting-archive: $0 is missing (was Python upgraded?). Reinstall meeting-archive, then run: meeting-archive install-nightly" >&2
/usr/bin/osascript -e 'display notification "The nightly job could not start. Reinstall meeting-archive, then run install-nightly again." with title "meeting-archive"' >/dev/null 2>&1
exit 78"""


def _nightly_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{NIGHTLY_LABEL}.plist"


def cmd_install_nightly(args) -> int:
    """Schedule ``nightly`` with launchd: write the agent and load it."""
    if sys.platform != "darwin":
        print("install-nightly uses launchd, which is macOS only. On other systems, schedule "
              "`meeting-archive nightly --backup-dir DIR` with cron or a systemd timer.", file=sys.stderr)
        return 2
    if not _installed_for(sys.executable):
        print("meeting-archive isn't installed for this Python, so a scheduled job couldn't run it. "
              "Install it first (pipx install git+https://github.com/Alexkane/meeting-archive), "
              "then run install-nightly again.", file=sys.stderr)
        return 2
    command = [
        # Through /bin/sh, which checks the interpreter is still there. pipx's
        # python is a link to Homebrew's, and `brew upgrade` (3.12 to 3.13)
        # leaves it pointing at nothing. launchd then can't start the job at
        # all, Python never runs, so neither does notify(): no notification
        # and nothing in the log, which is exactly what this job exists to
        # prevent. $0 is the interpreter and "$@" the rest of this list.
        "/bin/sh", "-c", NIGHTLY_WRAPPER,
        # This interpreter, not "meeting-archive": launchd starts jobs with a
        # bare PATH that doesn't include ~/.local/bin, where pipx puts the
        # command, and this python is the one that has the package installed.
        sys.executable, "-m", "meeting_archive.cli",
        # Spelled out, so the job uses this archive whatever MEETING_ARCHIVE_DB
        # is (or isn't) in launchd's environment.
        "--db", str(Path(args.db).expanduser().resolve()), "nightly",
    ]
    if args.backup_dir:
        backup = Path(args.backup_dir).expanduser().resolve()
        if not backup.is_dir():
            # Refused rather than created: a mistyped Google Drive path would
            # otherwise become a local folder that nothing syncs, and the
            # nightly "backups" would never leave this Mac.
            print(f"{backup} is not a folder. Create it first (inside a folder your cloud drive syncs).",
                  file=sys.stderr)
            return 2
        command += ["--backup-dir", str(backup)]
    if args.no_granola:
        command.append("--no-granola")
    elif args.keychain_service != "granola-api-key":
        command += ["--keychain-service", args.keychain_service]

    log = Path.home() / "Library" / "Logs" / "meeting-archive.log"
    plist = {
        "Label": NIGHTLY_LABEL,
        "ProgramArguments": command,
        # If the Mac is asleep at this time, launchd runs the job when it wakes.
        "StartCalendarInterval": {"Hour": args.hour, "Minute": args.minute},
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }
    path = _nightly_plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    log.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps(plist))

    domain = f"gui/{os.getuid()}"
    # Unload any version already loaded (bootstrap refuses to replace one).
    # Its exit code is ignored: "not loaded" is the usual case.
    _launchctl("bootout", f"{domain}/{NIGHTLY_LABEL}")
    # The Mac app's "Turn It Off" runs `launchctl disable`, which launchd
    # remembers outside this plist. Without undoing it here, reinstalling
    # either fails to load or loads a job that never runs. Harmless when the
    # job was never disabled.
    _launchctl("enable", f"{domain}/{NIGHTLY_LABEL}")
    if _launchctl("bootstrap", domain, str(path)) != 0:
        print(f"wrote {path}, but launchd wouldn't load it. Try: launchctl bootstrap {domain} '{path}'",
              file=sys.stderr)
        return 1
    print(f"nightly job installed: runs every day at {args.hour:02d}:{args.minute:02d} "
          f"(or when the Mac next wakes)")
    print(f"  backups: {command[command.index('--backup-dir') + 1] if '--backup-dir' in command else 'off (no --backup-dir)'}")
    print(f"  log:     {log}")
    if args.run_now:
        _launchctl("kickstart", f"{domain}/{NIGHTLY_LABEL}")
        print("  started a run now; check the log in a minute")
    return 0


def cmd_uninstall_nightly(args) -> int:
    """Stop and remove the scheduled nightly job. The archive and backups are untouched."""
    if sys.platform != "darwin":
        print("uninstall-nightly is macOS only", file=sys.stderr)
        return 2
    _launchctl("bootout", f"gui/{os.getuid()}/{NIGHTLY_LABEL}")
    path = _nightly_plist_path()
    existed = path.exists()
    path.unlink(missing_ok=True)
    print("nightly job removed" if existed else "no nightly job was installed")
    return 0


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
    from . import activity
    path = None if args.no_activity_log else activity.default_path()
    recorder = activity.Recorder(activity.ActivityLog(path)) if path else None
    serve(reader, refresher=refresher, activity=recorder)
    return 0


def cmd_activity(args) -> int:
    """Show what AI assistants have asked the MCP server for, newest first."""
    from datetime import datetime

    from . import activity
    path = activity.default_path()
    if path is None:
        print(f"the activity log is switched off ({activity.ENV} is empty)")
        return 0
    log = activity.ActivityLog(path)
    if args.clear:
        log.clear()
        print(f"cleared {path}")
        return 0
    entries = log.entries(args.limit)
    if not entries:
        print(f"nothing recorded yet ({path})")
        return 0
    for entry in entries:
        try:
            when = datetime.fromisoformat(entry["at"].replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
        except (ValueError, AttributeError):
            when = str(entry.get("at"))
        result = activity.outcome(entry)
        print(f"{when}  {activity.who(entry):<12}  {activity.what(entry)}" + (f"  ({result})" if result else ""))
    print(f"\n{path}")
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

    s = sub.add_parser("restore", help="replace the archive with a snapshot, keeping a copy of what was there")
    s.add_argument("snapshot", help="a file written by 'backup' (.db.gz or .db)")
    s.set_defaults(func=cmd_restore)

    s = sub.add_parser("status", help="show counts and sync health")
    s.add_argument("--max-age-days", type=float, default=2,
                   help="warn (exit 1) if a watched source hasn't synced in this long")
    s.add_argument("--watch", nargs="*", default=["granola"],
                   help="sources expected to sync regularly (default: granola)")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("nightly", help="sync, back up and check health; notify on failure")
    s.add_argument("--backup-dir", help="folder for dated snapshots (e.g. inside Google Drive); omit for no backup")
    s.add_argument("--no-granola", action="store_true", help="skip the Granola sync (and don't expect one)")
    s.add_argument("--keychain-service", default="granola-api-key",
                   help="macOS Keychain item holding the key, used when GRANOLA_API_KEY is unset")
    s.add_argument("--max-age-days", type=float, default=2,
                   help="fail if Granola hasn't synced in this long (default: %(default)s)")
    s.set_defaults(func=cmd_nightly)

    s = sub.add_parser("install-nightly", help="run 'nightly' every day with launchd (macOS)")
    s.add_argument("--backup-dir", help="existing folder for snapshots, ideally one a cloud drive syncs")
    s.add_argument("--no-granola", action="store_true", help="back up only; don't sync Granola")
    s.add_argument("--keychain-service", default="granola-api-key",
                   help="macOS Keychain item holding the Granola key")
    # 03:17, not 03:00: off the hour, when every other scheduled job on the
    # machine (and on Granola's API) fires.
    s.add_argument("--hour", type=int, default=3, choices=range(24), metavar="0-23",
                   help="hour to run at (default: %(default)s)")
    s.add_argument("--minute", type=int, default=17, choices=range(60), metavar="0-59",
                   help="minute to run at (default: %(default)s)")
    s.add_argument("--run-now", action="store_true", help="also start one run right away, to test it")
    s.set_defaults(func=cmd_install_nightly)

    s = sub.add_parser("uninstall-nightly", help="remove the scheduled nightly job (macOS)")
    s.set_defaults(func=cmd_uninstall_nightly)

    s = sub.add_parser("mcp", help="serve the archive to AI assistants over MCP (stdio)")
    s.add_argument("--refresh", action="append", choices=["granola"], default=[],
                   help="sync-on-read: pull recent changes from this live source before answering")
    s.add_argument("--refresh-interval", type=float, default=300,
                   help="minimum seconds between refreshes (default: %(default)s)")
    s.add_argument("--keychain-service", default="granola-api-key",
                   help="macOS Keychain item holding the Granola key")
    s.add_argument("--no-activity-log", action="store_true",
                   help="don't record what assistants ask for (see 'activity')")
    s.set_defaults(func=cmd_mcp)

    s = sub.add_parser("activity", help="show what AI assistants have asked for")
    s.add_argument("-n", "--limit", type=int, default=30, help="how many entries, newest first (default 30)")
    s.add_argument("--clear", action="store_true", help="delete the record (meetings are not affected)")
    s.set_defaults(func=cmd_activity)
    return p


def main(argv=None) -> int:
    """Entry point for the ``meeting-archive`` command."""
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except NotAnArchive as exc:
        # --db pointed at something that isn't an archive: say so, without a traceback.
        print(f"meeting-archive: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
