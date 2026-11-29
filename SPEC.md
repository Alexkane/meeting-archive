# meeting-archive specification

This document defines the formats and behaviour that any implementation of meeting-archive must share: the Python CLI in this repository, and any future native app (for example a macOS app in Swift). Two implementations that follow it can read and write the same archive file interchangeably.

The Python code is the reference implementation. Where this document and the code disagree, the disagreement is a bug, and this document says what should happen. "MUST", "SHOULD" and "MAY" are used as in RFC 2119.

Spec version: **1**. This matches the database's `PRAGMA user_version = 1`.

---

## 1. Concepts

- **Provider**: a note-taking product (Jamie, Granola, …).
- **Source**: the archive's name for a provider, a short lowercase identifier (`jamie`, `granola`). Once data exists under a source name, the name MUST NOT change.
- **Adapter**: code that reads a provider's data (an export file, an API) and produces normalized meetings (§6).
- **Archive**: one SQLite file holding meetings from every source (§2).
- **Sync**: one run of an adapter into the archive, recorded in `sync_runs` (§5).

Data flows one way: providers → adapters → archive → readers (CLI, MCP server, Markdown export, SQL). The archive never writes back to a provider.

## 2. The archive file

### 2.1 Location and format

- Default path: `~/MeetingArchive/meetings.db`, overridable with `--db PATH` or the `MEETING_ARCHIVE_DB` environment variable. An app MAY store its default elsewhere, but SHOULD offer to use an existing archive at the default path.
- SQLite 3 with the FTS5 extension.
- Journal mode MUST be `DELETE` (rollback journal), not WAL. The archive is meant to be one self-contained file that can be copied, synced and backed up. Writers set `PRAGMA journal_mode = DELETE` on open.
- `PRAGMA foreign_keys = ON` on every connection that writes.
- Text is UTF-8.

### 2.2 Schema (version 1)

The authoritative DDL is [`src/meeting_archive/schema.sql`](src/meeting_archive/schema.sql). An implementation MUST create exactly these tables, indexes, the FTS table and its triggers, and MUST NOT add columns to them. Implementation-private data belongs in separate tables prefixed with the implementation's name (e.g. `macapp_settings`).

**`meetings`**: one row per meeting.

| Column | Type | Meaning |
|---|---|---|
| `id` | TEXT PK | `<source>:<source_id>` (§3) |
| `source` | TEXT NOT NULL | Source name |
| `source_id` | TEXT NOT NULL | The provider's own id, verbatim |
| `title` | TEXT NOT NULL | Meeting title; `Untitled` if the provider has none |
| `start_utc` | TEXT NOT NULL | Start time, canonical timestamp (§4) |
| `end_utc` | TEXT | End time, canonical timestamp, or NULL if unknown |
| `short_summary` | TEXT NOT NULL DEFAULT '' | One-line summary, if the provider has one |
| `summary` | TEXT NOT NULL DEFAULT '' | Provider's AI summary, Markdown |
| `notes` | TEXT NOT NULL DEFAULT '' | Notes the user typed, Markdown or plain text |
| `tasks` | TEXT NOT NULL DEFAULT '' | Action items, as the provider wrote them |
| `transcript` | TEXT NOT NULL DEFAULT '' | Transcript in the archive's format (§4.2) |
| `url` | TEXT | Link back to the meeting in the provider's app, if any |
| `incomplete` | INTEGER NOT NULL DEFAULT 0 | 1 if the provider withheld content (e.g. plan limits) |
| `raw_json` | TEXT NOT NULL | The provider's original record as a JSON object (§3.2) |
| `imported_at` | TEXT NOT NULL | When the row was first written (ISO-8601 UTC) |
| `updated_at` | TEXT NOT NULL | When the row was last changed (ISO-8601 UTC) |

`UNIQUE (source, source_id)`. Index `meetings_start` on `start_utc`.

**`attendees`**: `(meeting_id, email)` primary key; `email` is lowercase, `COLLATE NOCASE`; `name` is the display name or NULL. `ON DELETE CASCADE` from `meetings`.

**`tags`**: `(meeting_id, tag)` primary key. Providers without tags MAY map folders or labels to tags. `ON DELETE CASCADE`.

**`meetings_fts`**: FTS5 external-content table over `meetings` (`content='meetings'`, `content_rowid='rowid'`), columns `title, summary, notes, tasks, transcript`, tokenizer `unicode61`. It is kept in sync by the three triggers in `schema.sql`. Implementations MUST NOT write to it directly.

**`sync_runs`**: one row per sync (§5).

### 2.3 Schema changes

A change to the schema MUST bump `PRAGMA user_version` and this document's spec version together, and MUST come with a migration that upgrades older files in place. An implementation MUST refuse to write to a file whose `user_version` is newer than it understands, and SHOULD still open it read-only.

## 3. Identity and change detection

### 3.1 Meeting ids

`id = source + ":" + source_id`. Ids are stable across re-imports and across implementations. The same meeting arriving again from the same source updates its row; it never creates a second row.

The same real-world meeting recorded by two providers has two ids. Merging across providers is out of scope for version 1.

### 3.2 Raw records and change detection

`raw_json` holds the provider's record exactly as received: a CSV row as an object of column name to string, or an API response object. The Python implementation serializes it with sorted keys, no ASCII escaping, and default separators.

On each upsert, if the new `raw_json` is byte-identical to the stored one, the row is left untouched ("unchanged"). Otherwise every field is rewritten and the meeting's attendees and tags are replaced. Byte-identical serialization across implementations is NOT required: a difference only causes a harmless rewrite.

### 3.3 Deletions

Meetings are never deleted because a provider deleted or stopped returning them. The archive is a record of what existed. Deleting rows is a user action only.

## 4. Field formats

### 4.1 Timestamps

`start_utc` and `end_utc` MUST be stored in the canonical form `YYYY-MM-DDTHH:MM:SS.fffZ`: always UTC, always millisecond precision, always 24 characters. Writers MUST convert whatever the provider sends: offsets to UTC, `Z` or no fraction to `.000`, date-only to midnight UTC. Because the form is fixed width, string comparison equals time comparison, and SQL range filters (`start_utc >= '2026-09-01'`) work.

`imported_at`, `updated_at` and the `sync_runs` timestamps are ISO-8601 UTC at second precision with a `+00:00` offset (e.g. `2026-11-28T06:55:59+00:00`).

### 4.2 Transcripts

One utterance per line:

```
[HH:MM:SS - HH:MM:SS] Speaker Name: text
```

Times are offsets from the first utterance (`00:00:00`), zero-padded, hours allowed past 24. Lines are separated by `\n`, with no trailing newline. The speaker is the best available name. For Granola's speaker fields, prefer in this order: the resolved name; the note owner's name (or `Me`) when the utterance is attributed to the owner; the diarization label; then `Them` for other people's audio and `Me` for the microphone. Text is trimmed.

Providers that already deliver this format (Jamie) are stored as delivered.

### 4.3 Attendees

Emails are lowercased. A display name identical to the email (case-insensitive) is stored as NULL. Duplicates by email within one meeting are dropped. The first non-empty name wins.

## 5. Syncing

### 5.1 Runs

Every adapter run happens in one transaction: either every meeting from the run is committed, or none is. Whatever the outcome, one `sync_runs` row is written afterwards:

| Column | Meaning |
|---|---|
| `source` | Source name |
| `started_at`, `finished_at` | ISO-8601 UTC, second precision |
| `status` | `ok` or `error` |
| `seen`, `inserted`, `updated` | Counts (unchanged = seen − inserted − updated) |
| `detail` | Free text: what was synced (file name, API base URL) and, on error, the error |

### 5.2 Incremental sync

A source that can filter by modification time is asked for meetings changed since **the `started_at` of its last `ok` run minus 1 day**. The overlap ensures edits made during a previous run are never missed; unchanged meetings are skipped cheaply (§3.2). A source that can't filter (an export file) ignores the time and yields everything. A full resync (`--full`) asks for everything.

### 5.3 Health (`status`)

A source is **watched** if it is expected to sync regularly (default: `granola`). The archive is unhealthy if any watched source has no `ok` run within the last 2 days, or has never run. The `status` command exits with code 1 when unhealthy, and 0 otherwise. Sources appear in the report as soon as they have a sync run, even with zero meetings.

## 6. Adapters

### 6.1 Contract

An adapter has a stable source `name` and one operation, `meetings(since)`, which yields normalized meetings changed after `since` (canonical timestamp or none). It MUST NOT write to the archive itself; the store does that. Adapters are structured as the GoF Adapter pattern: a provider-specific *adaptee* (file reader, API client) that knows nothing of the archive, wrapped by an *adapter* that translates. The archive depends only on the adapter interface.

### 6.2 Jamie (`jamie`): CSV export

Input: the CSV emailed by Jamie's Settings → Data → Export meetings. UTF-8, with or without BOM, one row per meeting. Transcript fields can exceed 1 MB, so CSV field-size limits MUST be raised. Required columns: `meeting_id, title, start_time, transcript`. A file without them is rejected.

| Jamie column | Archive field |
|---|---|
| `meeting_id` | `source_id` |
| `title` | `title` |
| `start_time`, `end_time` | `start_utc`, `end_utc` |
| `attendees` | `attendees`: `;`-separated, each `email` or `Name <email>` (§4.3) |
| `tags` | `tags`: `;`-separated |
| `short_summary`, `summary`, `notes`, `tasks`, `transcript` | same-named fields |

Jamie does not mark meetings that its plan limits shortened. The user MAY pass their ids, which sets `incomplete = 1`.

### 6.3 Granola (`granola`): public API

Base URL `https://public-api.granola.ai`, bearer API key (`grn_…`, Business/Enterprise plans).

- List: `GET /v1/notes?page_size=30[&updated_after=T][&cursor=C]`, paged by `hasMore`/`cursor`. `updated_after` MUST be sent as `YYYY-MM-DDTHH:MM:SSZ`; Granola rejects `+00:00` offsets with HTTP 400. Notes with `deleted_at` set are skipped (§3.3).
- Detail: `GET /v1/notes/{id}?include=transcript`. On HTTP 413 (transcript too large), fetch the note without `include` and page the transcript from `GET /v1/notes/{id}/transcript?page_size=100[&cursor=C]`.
- Retry 429 and 5xx with exponential backoff, honouring `Retry-After`. Space requests at least 250 ms apart.

| Granola field | Archive field |
|---|---|
| `id` | `source_id` |
| `title`, else `calendar_event.event_title`, else `Untitled` | `title` |
| `calendar_event.scheduled_start_time`, else `created_at` | `start_utc` |
| `calendar_event.scheduled_end_time`, else the last transcript item's `end_time` | `end_utc` |
| `summary_markdown`, else `summary_text` | `summary` |
| `private_notes_markdown`, else `private_notes_text` | `notes` |
| `transcript[]` | `transcript` (§4.2) |
| `web_url` | `url` |
| `attendees[]` + `calendar_event.invitees[]` | `attendees`, merged by email |
| `folder_membership[].name` | `tags` |

`short_summary` and `tasks` are empty for Granola.

## 7. Credentials

Secrets are never stored in the archive, in config files or in logs. The Granola key is looked up in this order: the `GRANOLA_API_KEY` environment variable, then (macOS) the Keychain generic-password item with service `granola-api-key`. An app SHOULD use the same Keychain service name, so the CLI and the app share one key.

## 8. MCP server

`meeting-archive mcp` speaks the Model Context Protocol over stdio: JSON-RPC 2.0, one message per line. stdout carries only protocol messages; diagnostics go to stderr. It answers `initialize` (echoing the client's `protocolVersion`, with capability `tools`), `ping`, `tools/list` and `tools/call`. Notifications get no reply. Unknown methods return error `-32601`, and unparseable lines return error `-32700`.

Server name: `meeting-archive`. Tools:

| Tool | Arguments | Returns (JSON text) |
|---|---|---|
| `search_meetings` | `query` (required), `limit` 1–50, default 10 | `[{id, source, title, start_utc, excerpt}]`, best match first. FTS5 syntax is accepted; if the query isn't valid FTS5, its words are retried as quoted literals joined by `OR` |
| `list_meetings` | `from_date`, `to_date` (inclusive dates), `attendee` (substring of email), `limit` 1–200, default 50 | `[{id, source, title, start_utc, short_summary}]`, newest first |
| `get_meeting` | `id` (required), `transcript_offset` ≥ 0, default 0 | Meeting fields, `attendees` (`Name <email>` or `email`), `tags`, `note` if incomplete, `transcript` (a page of at most 40,000 characters from the offset), `transcript_total_chars`, `next_offset` (NULL on the last page) |

Tool failures (unknown id, bad arguments) are returned as results with `isError: true`, not as protocol errors.

Queries MUST use a read-only connection. With **sync-on-read** enabled (`--refresh SOURCE`), each `tools/call`, but not `tools/list`, first runs an incremental sync (§5.2) of the named live sources, at most once per refresh interval (default 300 s). A refresh failure MUST NOT fail the tool call: it is recorded in `sync_runs`, and the call is answered from the archive.

### 8.1 Activity log

The server keeps a record of what each assistant asked for, so the archive's owner can see who has been reading it. It is a file of its own, never a table in the archive: queries use a read-only connection (above), and that guarantee is worth more than keeping everything in one file.

**Location.** One file per user:

| Platform | Path |
|---|---|
| macOS | `~/Library/Application Support/Meeting Archive/assistant-activity.jsonl` |
| elsewhere | `$XDG_STATE_HOME/meeting-archive/assistant-activity.jsonl`, with `~/.local/state` when `XDG_STATE_HOME` is unset |

The environment variable `MEETING_ARCHIVE_ACTIVITY_LOG` names another file; set to an empty string it turns the log off, as does `mcp --no-activity-log`. The file is created readable and writable by its owner only (mode `0600`), since it holds search terms and meeting titles.

**Format.** JSON Lines: one JSON object per line, UTF-8, appended in a single write so that two servers running at once never interleave. Keys appear in this order, and a key whose value is absent is omitted:

| Key | Value |
|---|---|
| `at` | When, in the canonical timestamp form (§4.1) |
| `client` | The client's `clientInfo.name` from its `initialize` request, if it gave one |
| `event` | `connected` for an `initialize`, otherwise the tool's name |
| `query` | `search_meetings`: the query |
| `from_date`, `to_date`, `attendee` | `list_meetings`: each filter that was given and not empty |
| `meeting_id` | `get_meeting`: the id asked for |
| `title` | `get_meeting`: the meeting's title, when it was found |
| `results` | `search_meetings`, `list_meetings`: how many meetings were returned |
| `characters` | `get_meeting`: the length of the transcript page returned (the unit of `transcript_offset`) |
| `error` | The text of a tool failure. A failed call has no `results` or `characters` |

A non-string argument is recorded as its JSON text. `tools/list`, `ping` and a call to an unknown tool are not recorded: they touch no meeting.

**Rules.**

- The log MUST NOT contain meeting content: no transcript, summary, notes or search excerpt. What was said is in the archive; the log says only that it was asked for.
- Writing the log MUST NOT fail or delay a tool call. If the entry can't be written, the call is answered and the failure reported on stderr.
- When the file exceeds 1,000,000 bytes, the oldest half of its lines is dropped. The rewrite MUST be atomic, so a reader sees the old file or the new one.
- A reader MUST skip a line it can't parse and carry on.

`meeting-archive activity` prints the log newest first, in words; `activity --clear` deletes it.

## 9. Backups

A backup is a snapshot of the archive written into a destination folder, typically one a cloud service syncs.

1. Build the snapshot with `VACUUM INTO` into a staging file next to the live database, named `.<stem>-<stamp>.db.partial`. Never copy the live file directly.
2. Check the staging file with `PRAGMA integrity_check`. Anything other than `ok` fails the backup.
3. Compress it with gzip (default; `--no-compress` keeps a plain `.db`).
4. Move it into the destination in one step as `<stem>-YYYYMMDD-HHMMSS.db.gz`, where the stamp is UTC. The destination never sees partial files.
5. Prune. Only files matching `^<stem>-\d{8}-\d{6}\.db(\.gz)?$` are considered; anything else in the folder is never touched. Keep the newest snapshot overall, plus the newest snapshot in each of the 7 most recent days, 4 most recent ISO weeks and 12 most recent months that have snapshots (counts configurable). Periods without snapshots don't use up a slot. Delete the rest.

Restore: `gunzip -c SNAPSHOT.db.gz > meetings.db`.

## 10. Markdown export

One file per meeting, named `YYYY-MM-DD HHMM <title>.md` in local time. The title is made filesystem-safe and truncated to 80 characters, with ` (2)`, ` (3)`, … added on collisions. Each file has YAML front matter (`title`, `id`, `source`, `start`, `end`, `url`, `attendees`, `tags`, `incomplete`), followed by `# title`, a **When**/**Attendees** line and the sections Overview, Summary, Notes, Tasks and Transcript; empty sections are omitted. The summary's own headings are demoted one level.

## 11. Scheduling (informative)

The CLI has a `nightly` command (sync, backup, status, and a macOS notification on any failure) and `install-nightly`, which installs a `launchd` agent labelled `com.meeting-archive.nightly` that runs it daily at 03:17. A native app would replace both with its own scheduler and a login item (`SMAppService`), and MUST apply the same backup (§9) and health (§5.3) rules.

## 12. Notes for a native macOS app (informative)

- Share the archive with the CLI: same default path, same schema, same Keychain item. Either can run at any time.
- Distribute outside the Mac App Store. The sandbox would block writing Claude Desktop's config and arbitrary backup folders. Sign with a Developer ID and notarize.
- Ship the MCP server as a helper executable inside the app bundle, and register it in Claude Desktop's `claude_desktop_config.json` (`mcpServers.meeting-archive`). The app SHOULD re-check that entry on launch, since moving the app changes the helper's path.
- Keep the activity log (§8.1) in the same file as the CLI, so the app can show what any assistant asked whichever of the two served it. An app MAY decline to log sessions it did not set up (a helper started with an explicit archive path by a script or a test).
- Test against this repository's fixtures. The same inputs must produce the same rows (apart from `imported_at`/`updated_at` and `raw_json` serialization).
