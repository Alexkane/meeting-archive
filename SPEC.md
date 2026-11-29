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
- A file the implementation creates (the archive, a snapshot, a safety copy) is created readable by its owner only (mode `0600`). An existing archive's permissions are left as they are.
- **Opening.** `user_version` is read before anything that writes, including the journal-mode pragma. A file with `user_version` 0 that already has tables, none of them `meetings`, is another program's database: it MUST be refused, unchanged. The schema is applied only to a file that needs it (a new one, or one missing a table) and in a single transaction, so an interrupted setup leaves a new file new. It MUST NOT be applied on every open: that takes the write lock each time, and a read-only command then waits on whichever process is mid-sync.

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

`incomplete` is the exception: an update never clears it (`incomplete = max(stored, new)`). It is not part of the raw record, so a provider editing a title must not silently remove a flag the user set. Setting it on a meeting that is already archived is a direct update of that row, since re-importing an unchanged record changes nothing.

Text that is not valid Unicode (a lone UTF-16 surrogate, which JSON can escape on its own) is stored with U+FFFD in place of the offending code unit. It MUST NOT fail the write.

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

Emails are lowercased. A display name that is empty, or identical to the email (case-insensitive), is stored as NULL, in every adapter. Duplicates by email within one meeting are dropped. The first real name wins.

## 5. Syncing

### 5.1 Runs

A run has two parts. First the adapter fetches and translates every record, with no transaction open: the write lock MUST NOT be held across network requests, because other processes share the file. Then everything fetched is written in one transaction (`BEGIN IMMEDIATE`).

- **A failed run keeps nothing.** If the provider as a whole fails (the key is rejected, the plan has no API access, the network is down after retries, the file is not an export), nothing from the run is committed and the run is recorded as `error`.
- **One bad record is skipped, not fatal.** A record that cannot be fetched (the provider lists it but answers 4xx for it), translated (a required field is missing) or stored (its start time is not a timestamp) is left out and named in `detail`; the rest are committed and the run is `ok`. Without this rule one such record fails every run, and because a failed run never advances the incremental window (§5.2), every later run meets it again: nothing is ever archived again. If five or more records are fetched and every one is skipped, the fault is not in the records and the run is an `error`.

Whatever the outcome, one `sync_runs` row is written afterwards:

| Column | Meaning |
|---|---|
| `source` | Source name |
| `started_at`, `finished_at` | ISO-8601 UTC, second precision |
| `status` | `ok` or `error` |
| `seen`, `inserted`, `updated` | Counts (unchanged = seen − inserted − updated) |
| `detail` | Free text: what was synced (file name, API base URL); on error, the error; and when records were skipped, `skipped N: id (why); id (why)` for the first ten |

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
- Retry 429, 5xx **and network failures** (a timeout, a dropped connection) up to six tries, with exponential backoff, honouring a numeric `Retry-After`. No single wait exceeds 120 s, and there is no wait after the last try. Space requests at least 250 ms apart.
- A 4xx for one note's detail (other than 401, 402 and 429) skips that note (§5.1). 401 and 402 are about the account and fail the run.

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

Sharing has a limit set by macOS, not by this project: a Keychain item can be read without a prompt only by the program that created it. An item created with the `security` tool is readable by anything that runs `security` as the user; an item created by an app is readable, unprompted, only by that app, so the CLI's unattended nightly job cannot use it. An implementation's documentation MUST say which of the two a user has.

## 8. MCP server

`meeting-archive mcp` speaks the Model Context Protocol over stdio: JSON-RPC 2.0, one message per line. stdout carries only protocol messages; diagnostics go to stderr. It answers `initialize` (echoing the client's `protocolVersion`, with capability `tools`), `ping`, `tools/list` and `tools/call`. Notifications get no reply. Unknown methods return error `-32601`, and unparseable lines return error `-32700`.

Server name: `meeting-archive`. Tools:

| Tool | Arguments | Returns (JSON text) |
|---|---|---|
| `search_meetings` | `query` (required), `limit` 1–50, default 10 | `[{id, source, title, start_utc, excerpt}]`, best match first. FTS5 syntax is accepted; if the query isn't valid FTS5, its words are retried as quoted literals joined by `OR` |
| `list_meetings` | `from_date`, `to_date` (inclusive, see below), `attendee` (substring of email), `limit` 1–200, default 50 | `[{id, source, title, start_utc, short_summary}]`, newest first |
| `get_meeting` | `id` (required), `transcript_offset` ≥ 0, default 0 (a negative offset is a tool error) | Meeting fields, `attendees` (`Name <email>` or `email`), `tags`, `note` if incomplete, `transcript` (a page of at most 40,000 characters from the offset), `transcript_total_chars`, `next_offset` (NULL on the last page) |

Tool failures (unknown id, bad arguments) are returned as results with `isError: true`, not as protocol errors.

**Date ranges.** `from_date` and `to_date` are each either `YYYY-MM-DD` or an ISO-8601 timestamp.

- A date is a calendar day **in the local time zone of the machine the server runs on** (the user's), not a UTC day: `from_date` starts at that day's local midnight, and `to_date` runs up to, but not including, the next local midnight. Read as UTC days, "yesterday" asked from Sydney omits every meeting before 11:00 and includes this morning's.
- A timestamp is an instant, inclusive at either end. Without an offset it is local time (unlike a stored timestamp, §4.1: this one came from the person at the machine).
- Anything else (`last week`, `2026-3-5`, a number) is a tool error: `from_date must be a date like 2026-09-01 or an ISO-8601 timestamp, not '<value>'`. It MUST NOT be passed to the query, where it would match nothing and read as "no meetings".

Both bounds are converted to the archive's canonical form (§4.1) and compared with `start_utc` as strings.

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

### 8.2 Telling the assistant the archive is behind

Results from a stale archive look exactly like results from a current one, and an assistant asked "did I meet Sam this week?" will answer "no" from an archive that stopped syncing three weeks ago. So a successful `search_meetings` or `list_meetings` result MAY carry a second `content` item of type `text` after the JSON one; the JSON item's shape never changes. `get_meeting` never carries one.

For each live source (`granola`) with at least one row in `sync_runs`, at most one sentence, the first that applies:

| Condition | Sentence |
|---|---|
| No `ok` run | `Note: granola has never synced successfully, so its meetings may be missing from these results.` |
| Newest `ok` run started more than 2 days ago | `Note: granola has not synced since YYYY-MM-DD, so meetings after that may be missing from these results.` (the UTC date of that run) |
| The newest run is an `error` | `Note: the last check of granola for new meetings failed, so the newest may be missing from these results.` |

Sentences are joined with a newline. A source that has never run is not mentioned: nothing of its is expected. The two-day threshold is §5.3's.

## 9. Backups

A backup is a snapshot of the archive written into a destination folder, typically one a cloud service syncs.

1. Build the snapshot with `VACUUM INTO` into a file inside a hidden working folder next to the live database, `.<stem>-<stamp>-<random>.partial/`, created mode `0700` and unique to the run. Never copy the live file directly. (Private, because SQLite creates the copy world-readable; unique, because two backups started in the same second must not delete each other's work.)
2. Check the copy: `PRAGMA integrity_check` must answer `ok`, and it must be an archive (below). Anything else fails the backup.
3. Compress it with gzip (default; `--no-compress` keeps a plain `.db`), then **read the compressed file back to its checksum**. The check in step 2 was on the uncompressed copy; a compressor that failed quietly must not leave a broken file as the newest snapshot.
4. Flush it to disk and move it into the destination in one step as `<stem>-YYYYMMDD-HHMMSS.db.gz`, where the stamp is UTC. The destination never sees a partial file under a snapshot's name: across volumes, copy to `.<name>.partial` in the destination, compare sizes, then rename.
5. Prune. Only files matching `^<stem>-\d{8}-\d{6}\.db(\.gz)?$` whose stamp is a real date are considered; anything else in the folder is never touched. Keep the newest snapshot overall, plus the newest snapshot in each of the 7 most recent days, 4 most recent ISO weeks and 12 most recent months that have snapshots (counts configurable), **and always the snapshot just written** (with the clock set back, its stamp is older than every other). Periods without snapshots don't use up a slot. Delete the rest.
6. Working folders older than a day belong to a run that died and are removed at the start of the next backup.

**A file is an archive** if it passes `integrity_check`, its `user_version` equals the spec version, and it has every table of §2.2.

### 9.1 Restore

`meeting-archive restore SNAPSHOT`. Restoring replaces the archive's content with a snapshot's.

1. Unpack the snapshot (gzip or plain) into a private working folder and check that it is an archive. Any other file, an empty database included, is refused and nothing is changed.
2. A snapshot with no meetings MUST NOT replace an archive that has some.
3. Copy the current archive, byte for byte, to `<stem>-before-restore-<stamp>.db` beside it, while holding the archive's exclusive lock. A plain copy, not `VACUUM INTO`, which refuses a damaged archive: a damaged archive is the commonest reason to restore. The name never matches step 5's pattern, so pruning leaves it alone.
4. Replace the content **in place**, through SQLite's online backup API with the open archive as the destination. The safety copy SHOULD be taken under the same lock as the replacement.

The archive file itself MUST NOT be replaced (renamed over, or overwritten with `gunzip -c SNAPSHOT > meetings.db`, which earlier versions of this document recommended). Other processes hold it open for hours: after a rename they keep reading and writing a file that no longer has a name, and whatever they archive is lost without an error; an overwrite under an open connection can corrupt it.

## 10. Markdown export

One file per meeting, named `YYYY-MM-DD HHMM <title>.md` in local time. The title is made filesystem-safe (reserved characters and runs of whitespace become one space), cut to 80 characters and then to 200 UTF-8 bytes on a character boundary (file names are limited to 255 bytes, and 80 characters of Japanese are 240), and stripped of trailing dots and spaces last. ` (2)`, ` (3)`, … are added on collisions. Each file has YAML front matter (`title`, `id`, `source`, `start`, `end`, `url`, `attendees`, `tags`, `incomplete`), followed by `# title`, a **When**/**Attendees** line and the sections Overview, Summary, Notes, Tasks and Transcript; empty sections are omitted. The summary's own headings are demoted one level.

## 11. Scheduling (informative)

The CLI has a `nightly` command (sync, backup, status, and a macOS notification on any failure) and `install-nightly`, which installs a `launchd` agent labelled `com.meeting-archive.nightly` that runs it daily at 03:17. A native app would replace both with its own scheduler and a login item (`SMAppService`), and MUST apply the same backup (§9) and health (§5.3) rules.

## 12. Notes for a native macOS app (informative)

- Share the archive with the CLI: same default path, same schema, same Keychain item. Either can run at any time.
- Distribute outside the Mac App Store. The sandbox would block writing Claude Desktop's config and arbitrary backup folders. Sign with a Developer ID and notarize.
- Ship the MCP server as a helper executable inside the app bundle, and register it in Claude Desktop's `claude_desktop_config.json` (`mcpServers.meeting-archive`). The app SHOULD re-check that entry on launch, since moving the app changes the helper's path.
- Keep the activity log (§8.1) in the same file as the CLI, so the app can show what any assistant asked whichever of the two served it. An app MAY decline to log sessions it did not set up (a helper started with an explicit archive path by a script or a test).
- Test against this repository's fixtures. The same inputs must produce the same rows (apart from `imported_at`/`updated_at` and `raw_json` serialization).
