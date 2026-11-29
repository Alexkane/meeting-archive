# meeting-archive

[![CI](https://github.com/Alexkane/meeting-archive/actions/workflows/ci.yml/badge.svg)](https://github.com/Alexkane/meeting-archive/actions/workflows/ci.yml)

Keep your meeting notes and transcripts in a SQLite file **you** own, and give your AI assistant one place to read them from, whichever note-taker you use.

Note-taking apps change plans, move exports and APIs to paid tiers, encrypt their local caches, remove MCP access, or shut down. If your meeting history lives only inside one of them, so does your assistant's access to it. `meeting-archive` sits in between:

```
 Jamie export ─┐                                  ┌─ Claude / any MCP client
 Granola API ──┼─▶ adapters ─▶ meetings.db ─▶ MCP ┤
 (next tool) ──┘    (in)       (you own it)  (out)└─ CLI, SQL, Markdown
```

- **One archive, every provider.** Each provider plugs in through an adapter. Switching note-takers means adding an adapter; your history and your assistant's view of it stay put.
- **An MCP proxy you control.** Your assistant talks to `meeting-archive mcp`, never to a provider. With `--refresh`, each query first pulls the latest meetings from your current provider into the archive (*sync-on-read*), then answers from the archive. Every read extends your backup, and if the provider is down or cuts you off, answers keep coming from what's already archived.
- **One SQLite file.** No server; back it up by copying it. Full-text search over every transcript (FTS5). Each record also keeps the provider's original data, untouched.
- **Transcripts first.** Any model can regenerate a summary; the transcript is the part you can't get back.
- **A record of what was read.** Every request an assistant makes is written down on your machine: what it searched for and which meetings it read, never their content.
- **Notices when syncing breaks.** Every sync is logged; `status` exits non-zero when a source hasn't synced recently, and the nightly job raises a macOS notification.
- **Standard library only.** Python 3.10+, no dependencies.

> **Status: early (v0.6).** The Jamie importer has been run against a real 95-meeting export. The Granola adapter follows Granola's published API and is tested against fixtures, but has not yet seen much live data. Please open an issue if something doesn't match what your provider returns.

## Supported providers

| Provider | How | Notes |
|---|---|---|
| [Jamie](https://www.meetjamie.ai) | CSV export (`import-jamie`) | Settings → Data → Export meetings. Jamie emails a link valid for 24 h. One-off import; Jamie has no API for ongoing sync. |
| [Granola](https://www.granola.ai) | Official API (`sync-granola`, `mcp --refresh granola`) | Needs a Granola API key (`grn_…`), currently a Business/Enterprise feature: Settings → Connectors → API keys. |

Granola encrypted its local cache in 2026, and the key is only readable by the Granola app, so this tool does not read it. On plans without API access, Granola's CSV export is the remaining route; an adapter for it is planned. If you have a sample export, please open an issue.

## Install

```sh
pipx install git+https://github.com/Alexkane/meeting-archive
```

If the shell then says `meeting-archive: command not found`, run `pipx ensurepath` and open a new terminal.

## Quick start

```sh
# 1. Bring in your history from the tool you're leaving (here: Jamie)
meeting-archive import-jamie ~/Downloads/jamie_meetings_2026-11-28.csv

# 2. Store your current provider's key in the macOS Keychain (paste it when prompted)
security add-generic-password -a "$USER" -s granola-api-key -w

# 3. Pull everything from it once
meeting-archive sync-granola

# 4. Check
meeting-archive status
meeting-archive search budget
```

Then connect your assistant (below) and set up the nightly job (one command, further down).

## Connect your AI assistant (MCP)

`meeting-archive mcp` is an [MCP](https://modelcontextprotocol.io) server over the archive with three tools:

| Tool | What it does |
|---|---|
| `search_meetings` | Full-text search across titles, summaries, notes, tasks and transcripts, all providers |
| `list_meetings` | Meetings by date range (days in your own time zone, not UTC) and/or attendee email, newest first |
| `get_meeting` | One meeting: summary, notes, tasks, attendees and transcript (long transcripts in pages) |

In Claude Desktop, open **Settings → Developer → Edit Config** and add an entry to `mcpServers`. Use the full path from `which meeting-archive`, since apps don't see your shell's `PATH`:

```json
{
  "mcpServers": {
    "meeting-archive": {
      "command": "/Users/YOU/.local/bin/meeting-archive",
      "args": ["mcp", "--refresh", "granola"]
    }
  }
}
```

Restart Claude Desktop. Other MCP clients take the same command and arguments.

**How `--refresh` works.** Before answering a tool call, the server runs an incremental sync of the named provider: only notes changed since the last successful sync, so usually one or two API requests. It does this at most every 5 minutes (`--refresh-interval SECONDS`). Failures are never shown as errors. They're recorded in the sync log (see `status`), and the answer comes from the archive, with a note beside the results telling the assistant that the newest meetings may be missing. The same note appears when a provider hasn't synced for two days, so an assistant never presents a stale archive as a complete one. Leave `--refresh` out for a purely offline, archive-only server.

The Granola key is read from `GRANOLA_API_KEY` if set, otherwise from the macOS Keychain item `granola-api-key` (`--keychain-service` to change). The first time, macOS may ask whether `security` can read it; choose **Always Allow**.

Know what that means: a key stored with `security add-generic-password` can afterwards be read, without a prompt, by any program running as you that calls `security`. That is how every command-line tool's Keychain use works, and it is the price of an unattended nightly job. A key saved by the [Mac app](https://github.com/Alexkane/meeting-archive-macos) is the other way round: only the app can read it unprompted, so the CLI's nightly job can't use it. If you run both, add the key with the command above and choose "Use Saved Key" in the app.

Tool queries always use a read-only database connection; only the refresh step writes.

**See what your assistant asked.** The server writes down every request an assistant makes: when, which assistant, what it searched for or read, and how much came back. It never records the content of a meeting.

```sh
meeting-archive activity
```

```
2026-11-29 10:14  Claude        Read “Quarterly planning”  (12,400 characters of transcript)
2026-11-29 10:14  Claude        Searched for “budget”  (4 meetings)
2026-11-29 10:13  Claude        Connected
```

The record is a text file on your machine and goes nowhere else (on macOS, `~/Library/Application Support/Meeting Archive/assistant-activity.jsonl`). `meeting-archive activity --clear` deletes it, and `mcp --no-activity-log` stops it being kept.

## Nightly job (safety net)

Sync-on-read keeps the archive current whenever you use it. The nightly job covers the days you don't, and makes the off-machine backups. One command sets it up on a Mac:

```sh
meeting-archive install-nightly --backup-dir ~/Dropbox/meeting-archive-backups --run-now
```

From then on, every day at 03:17 (or when the Mac next wakes) it syncs Granola, writes a backup and checks sync health, and shows a macOS notification if any of those fails. `--run-now` also starts one run straight away so you can see it work:

```sh
tail ~/Library/Logs/meeting-archive.log
```

- **The backup folder must already exist**, and should be one a cloud service syncs: Dropbox, iCloud Drive, or Google Drive for desktop (`~/Library/CloudStorage/GoogleDrive-<you>/My Drive/…`, in quotes because of the space). You get off-machine copies without giving any service access to the live database. A folder that doesn't exist is refused rather than created, so a mistyped path can't quietly become a local folder that nothing syncs.
- **The Granola key comes from the Keychain** (Quick start, step 2). Not using Granola? Add `--no-granola` and the job only backs up.
- **To change it**, run `install-nightly` again with new options (`--hour`, `--minute`, another folder). **To remove it**, run `meeting-archive uninstall-nightly`; your archive and backups are left alone.
- **Not on a Mac?** Schedule `meeting-archive nightly --backup-dir DIR` with cron or a systemd timer. It is the same job, and exits non-zero when something failed.

Snapshots are compressed and rotated (7 daily, 4 weekly, 12 monthly), so a year of history takes about two dozen small files.

## Command reference

The archive lives at `~/MeetingArchive/meetings.db` unless you pass `--db PATH` (before the command) or set `MEETING_ARCHIVE_DB`.

| Command | Purpose |
|---|---|
| `import-jamie CSV [--incomplete ID…]` | Import a Jamie export. Safe to re-run. Jamie doesn't mark meetings your plan shortened; list their ids to flag them (also works on meetings imported earlier; a later import never clears the flag). |
| `sync-granola [--full]` | Pull new and changed Granola notes (incremental after the first run). Network drops are retried; a note Granola lists but won't hand over is skipped and reported, so one bad note can't stop the rest. |
| `mcp [--refresh granola] [--no-activity-log]` | Serve the archive over MCP, optionally with sync-on-read. Keeps a record of what assistants ask for. |
| `activity [-n N] [--clear]` | Show what assistants have asked for, newest first, or delete the record. |
| `search QUERY` | Full-text search: words, `"exact phrases"`, `OR`, `NOT`, `prefix*`, `title:word`. |
| `export-markdown DIR` | One Markdown file per meeting, with YAML front matter (works with Obsidian). |
| `backup DIR` | Verified, compressed snapshot (`.db.gz`, about 40% of the database size). `VACUUM INTO` is safe while other processes write; each snapshot passes `integrity_check` and is moved into place in one step, so a syncing folder never sees a partial file. Keeps the newest per day for 7 days, per week for 4 weeks and per month for 12 months (`--daily/--weekly/--monthly`); `--no-compress` for a plain `.db`. The newest snapshot is always kept. |
| `restore SNAPSHOT` | Put a backup back. The snapshot is checked first (anything that isn't a sound archive is refused), your current archive is copied beside it as `meetings-before-restore-….db`, and the content is replaced in place, so an MCP server or the Mac app that has the archive open carries on with the restored one. Don't restore with `gunzip -c … > meetings.db`: it pulls the file out from under whatever has it open. |
| `nightly [--backup-dir DIR] [--no-granola]` | Sync Granola, back up and check health in one go; a macOS notification and exit code 1 if any step fails. A failed sync doesn't stop the backup. |
| `install-nightly [--backup-dir DIR] [--hour H] [--minute M] [--run-now]` | Run `nightly` every day with `launchd` (macOS; default 03:17). `uninstall-nightly` removes it. |
| `status [--watch SOURCE…]` | Counts and sync health per source; exits 1 if a watched source (default: granola) hasn't synced in 2 days. |

It's plain SQLite, so any tool works too:

```sql
-- Every meeting with someone, newest first
SELECT m.start_utc, m.title FROM meetings m
JOIN attendees a ON a.meeting_id = m.id
WHERE a.email = 'pat@example.com' ORDER BY m.start_utc DESC;
```

Tables: `meetings` (one row per meeting, including `raw_json`), `attendees`, `tags`, `meetings_fts` (full-text index) and `sync_runs` (one row per import/sync).

## Design

The file formats and behaviour every implementation must share (schema, ids, timestamps, sync, MCP tools, backups) are specified in [SPEC.md](SPEC.md), so the archive can be read and written by other implementations. A native macOS app built to it lives in [meeting-archive-macos](https://github.com/Alexkane/meeting-archive-macos) (GPL-3.0); [MACOS_APP.md](MACOS_APP.md) is its original brief, and the app has since moved on from parts of it.


**In: adapters.** Providers plug in through the [Adapter pattern](https://en.wikipedia.org/wiki/Adapter_pattern) (GoF, object-adapter form):

- **Target**: `MeetingSource` (`adapters/base.py`) is the only interface the archive talks to. It has a `name` and a `meetings(since=None)` method that yields `Meeting` objects.
- **Adaptee**: the provider's own interface, kept free of archive concepts. Examples are `JamieExport` (reads rows of Jamie's CSV) and `GranolaClient` (talks to Granola's REST API).
- **Adapter**: implements `MeetingSource`, holds the adaptee by composition, and translates its records. Examples are `JamieCsvAdapter` and `GranolaApiAdapter`.
- **Client**: `Store.sync_from(source)`, the CLI and the MCP refresher. None of them depends on a particular provider.

**Out: one MCP proxy.** The assistant only ever talks to `meeting-archive mcp`. Live providers are reached through the same adapters, via sync-on-read (`sync.Refresher`). Requests are never passed through to the provider, so there is one store, one id per meeting and one ranking, and a provider outage degrades freshness, not availability.

To add a provider, write an adaptee and an adapter in `src/meeting_archive/adapters/`, add tests using synthetic data, and register it in `sync.make_source` (live sources) and/or the CLI. Keep `name` stable once people have archived data with it. Ids are stored as `<name>:<provider id>`.

## Development

```sh
pip install -e '.[dev]'
pytest
```

Never commit real meeting data; the test fixtures are synthetic.

## License

MIT. Not affiliated with Jamie, Granola or any other provider.
