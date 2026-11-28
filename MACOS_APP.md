# Meeting Archive for macOS: build spec

This is the brief for building the native macOS version of meeting-archive. It describes **what to build and how it should feel**. The **data formats and behaviour it must match** are defined in [SPEC.md](SPEC.md), which this document doesn't repeat. When they disagree, SPEC.md wins.

The Python package in this repository is the reference implementation. Read it, run it, and test against it.

---

## 1. What we're making

A menu-bar app that keeps every meeting you've ever had (notes, summaries and full transcripts, from whichever AI note-taker you use) in one SQLite file you own. It makes that file available to Claude, and backs it up off the machine.

**The bar is "spectacular", which here means:**

- **Invisible when it works.** After setup, you never need to open it. It syncs, backs up and serves Claude without a single notification.
- **Honest when it doesn't.** If a sync or backup fails, you find out once, clearly, with what to do about it. Never silently.
- **Five minutes to set up, with no Terminal.** No JSON, no `pipx`, no `launchd`, no Keychain commands.
- **Small.** Every feature on the list below earns its place; nothing else gets built. When in doubt, leave it out.

## 2. Principles

1. **SPEC.md is the contract.** The app and the Python CLI read and write the same `meetings.db`, with the same schema, ids, timestamps, Keychain item and backup naming. Someone can use both, switch between them, or uninstall the app and keep everything.
2. **Same design patterns as the CLI, nothing more:**
   - **Adapter (GoF, object form)** brings providers in. A `MeetingSource` protocol is the Target; provider clients are Adaptees that know nothing about the archive; Adapters wrap them by composition and translate into `Meeting`. Nothing outside `Adapters/` imports a provider type.
   - **Proxy (sync-on-read)** serves meetings out. Claude talks only to our MCP server; before answering, it pulls recent changes from live providers into the archive, then answers from the archive. It never passes requests through to a provider.
   - **One gateway to the database.** All reads and writes go through `ArchiveStore`. No SQL anywhere else.
3. **No third-party dependencies unless they clearly pay for themselves.** Use system SQLite (`import SQLite3`; macOS's build includes FTS5. Check at startup and fail clearly if it ever doesn't), `URLSession`, `Security.framework`, SwiftUI and `ServiceManagement`. A thin SQLite wrapper written for this app is better than a framework.
4. **The database is never at risk.** Writes happen in transactions; backups use `VACUUM INTO`; the app refuses to write a newer schema version (SPEC §2.3); the MCP server's queries are read-only.
5. **Quiet by default.** Show no UI and send no notifications for normal operation.

## 3. Scope

### In v1

- Menu-bar app with health status
- First-run setup: archive location, Granola, backups, Claude, optional Jamie import
- Sources: **Granola** (API key) and **Jamie** (one-off CSV import)
- Background sync (scheduled, on wake, and on demand)
- Nightly verified, compressed, rotated backups to a folder you choose (SPEC §9)
- MCP server as an embedded helper, with sync-on-read, registered in Claude Desktop with one click
- A search window: find any meeting and read its summary and transcript
- Launch at login

### Not in v1

Other providers, editing meetings, cross-provider merging, cloud-hosted archives, `.mcpb` packaging, Windows, App Store distribution, analytics or telemetry of any kind.

## 4. Architecture

Platform: **macOS 14 (Sonoma) or later**, Swift 6, SwiftUI. Use `MenuBarExtra` for the menu, `Settings` for the settings window and `SMAppService` for launch at login.

```
MeetingArchive.xcodeproj
├─ ArchiveCore (Swift package, no UI)
│   ├─ Meeting.swift            normalized meeting (SPEC §2.2 fields)
│   ├─ ArchiveStore.swift        open/migrate, upsert, sync(), search, list, get, stats
│   ├─ Schema.swift             schema.sql verbatim + user_version check
│   ├─ Timestamps.swift         canonical UTC (SPEC §4.1)
│   ├─ Backup.swift             VACUUM INTO → integrity_check → gzip → move → prune (SPEC §9)
│   ├─ Retention.swift          7 daily / 4 weekly / 12 monthly (SPEC §9, step 5)
│   ├─ Credentials.swift        Keychain item "granola-api-key" (SPEC §7)
│   └─ Adapters/
│       ├─ MeetingSource.swift  the Target protocol
│       ├─ JamieExport.swift     Adaptee: reads CSV rows
│       ├─ JamieCSVAdapter.swift Adapter
│       ├─ GranolaClient.swift   Adaptee: REST client (SPEC §6.3)
│       └─ GranolaAPIAdapter.swift Adapter
├─ MCPServer (executable target → Contents/Helpers/meeting-archive-mcp)
│   └─ main.swift               SPEC §8, stdio JSON-RPC, uses ArchiveCore
└─ MeetingArchive (app target)
    ├─ App.swift                MenuBarExtra + Settings scenes
    ├─ Syncer.swift             schedules syncs/backups; publishes status
    ├─ ClaudeConfig.swift       reads/repairs claude_desktop_config.json
    ├─ Onboarding/              first-run flow
    ├─ Search/                  search window
    └─ Settings/                settings tabs
```

**The Target protocol:**

```swift
protocol MeetingSource {
    /// Stable source name; becomes Meeting.source. Never changes once data exists.
    var name: String { get }
    /// Meetings changed after `since` (canonical UTC), or all when nil.
    /// Sources that can't filter (files) ignore `since`.
    func meetings(since: String?) async throws -> [Meeting]
}
```

**State:** `Syncer` is the one `@Observable` object the UI watches: per-source status (last run, last success, meeting count, last error), backup status and overall health. The UI never touches `ArchiveStore` directly except through the search view model.

**Concurrency:** one `ArchiveStore` actor per process. The app and the MCP helper are separate processes on one file. Rely on SQLite locking with `sqlite3_busy_timeout(db, 5000)`, keep write transactions short, and use a rollback journal (SPEC §2.1). Expect the CLI to be running too.

## 5. The experience

### 5.1 First run

One window, five short steps. Each step is skippable except the first, and everything can be changed later in Settings.

1. **Your archive.** "Meeting Archive keeps all your meetings in one file on your Mac." If `~/MeetingArchive/meetings.db` already exists (from the CLI), say so and use it: "Found 95 meetings from Jamie." Otherwise, create it there. Let the user choose a different folder, but don't push it.
2. **Connect Granola.** A field to paste the API key, with a link explaining where to create one (Granola → Settings → Connectors → API keys; Business plan or higher). Validate it immediately with one `GET /v1/notes?page_size=1`. Show ✓ "Connected: 0 meetings so far" or a plain-English error ("Granola didn't accept this key", or "Your Granola plan doesn't include API access"). On success, save it to the Keychain item `granola-api-key` and run the first full sync in the background.
3. **Bring in old meetings (optional).** "Switching from Jamie?" Choose a CSV file, which runs the import with a progress count. Explain how to get the export from Jamie in one sentence.
4. **Backups.** Detect `~/Library/CloudStorage/*/` and offer the first match, e.g. "Back up to Google Drive → My Drive/Meeting Archive Backups". Otherwise offer a folder picker. Run the first backup right away and show its size.
5. **Connect Claude.** "Let Claude search your meetings." One button adds the server to Claude Desktop (§6.3), then: "Restart Claude to finish." Detect whether Claude Desktop is installed; if not, explain that this step can be done later.

Finish: "You're set. Meeting Archive lives in your menu bar." Turn on launch at login by default, mentioned in the finish text.

### 5.2 Menu bar

The icon is a simple monochrome template glyph with three states: **normal**, **syncing** (subtle animation) and **attention** (a small badge). Nothing else.

The menu, top to bottom:

```
● All good · 137 meetings                (or ▲ "Granola hasn't synced since Tue" in attention state)
  Granola — synced 4 min ago · 42
  Jamie — imported · 95
─────────────
Search Meetings…                    ⌥⌘M
Sync Now
Back Up Now
─────────────
Settings…                            ⌘,
Quit Meeting Archive
```

Status lines are plain text and never more than one line. In the attention state, the top line opens Settings on the relevant tab.

### 5.3 Search window

Opened from the menu, or with the global shortcut ⌥⌘M. A single window:

- **Left:** a search field, then results: title, date, source badge, one-line excerpt with the match highlighted. Empty search shows recent meetings. Search is full text (FTS5) over everything, plus attendee filtering by typing an email.
- **Right:** the selected meeting: title, date and duration, attendees, then Summary / Notes / Tasks / Transcript. The transcript is monospaced, timestamped and searchable with ⌘F. Incomplete meetings show SPEC's note.
- **Actions:** "Open in Granola" (when `url` exists), "Copy transcript", "Export as Markdown…" (SPEC §10).

It's read-only, with no editing.

### 5.4 Settings

Four tabs.

- **Sources:** each source as a row with its status and actions. Granola: change key, sync now, full resync, disconnect (the key is removed; archived meetings stay). Jamie: import another CSV, and mark incomplete meetings by pasting ids (SPEC §6.2).
- **Backups:** folder, last backup time and size, Back Up Now, Reveal in Finder, and retention (7/4/12, editable). Show "Restore…" with a plain explanation and a confirmation; it replaces the current archive after making a safety copy of it.
- **Claude:** connection status (registered / path out of date / not registered / Claude not installed), Connect or Repair, and a toggle for "Fetch new meetings when Claude asks" (sync-on-read, on by default).
- **General:** archive location (with "Reveal in Finder"), launch at login, sync frequency (hourly, the default, or every 4 hours), and "Notify me about problems" (on).

## 6. Behaviour

### 6.1 Sync

- **When:** at launch, every hour while running, on wake from sleep, after network recovery, and on Sync Now. Coalesce triggers so that at most one sync per source runs at a time.
- **How:** exactly SPEC §5. Incremental from the last good run minus one day; one transaction per run; a `sync_runs` row whatever the outcome.
- **Errors:** retry transient failures (network, 429, 5xx) on the next trigger. Treat authentication failures (401) as needing the user: switch to the attention state and say "Granola key no longer works. Update it in Settings."

### 6.2 Backups

- **When:** once a day. Run at 03:17 local time if the Mac is awake, otherwise at the first wake after that. Also run on Back Up Now.
- **How:** exactly SPEC §9: staged `VACUUM INTO`, `integrity_check`, gzip, one-step move, rotation.
- **If the destination is missing** (Drive not running, folder deleted): treat it as a failure with a clear message. Never write somewhere else instead.

### 6.3 Claude Desktop integration

- **Config file:** `~/Library/Application Support/Claude/claude_desktop_config.json`.
- **Connect:**
  - Read the file and parse the JSON, treating a missing file as empty.
  - Set `mcpServers["meeting-archive"] = {"command": "<app>/Contents/Helpers/meeting-archive-mcp", "args": ["--refresh", "granola"]}`.
  - Write it back atomically, preserving every other key and server untouched.
  - Before the first change, save a backup as `claude_desktop_config.json.meeting-archive-backup`.
  - If the existing file isn't valid JSON, don't touch it; show the error.
- **On every launch,** check that the entry exists and that its command path still points to this app's helper (apps get moved). If not, show "path out of date" in Settings → Claude and repair it with one click. Do this automatically only if the user has connected before.
- **If the CLI's entry is already there** (command `…/meeting-archive`, args `["mcp", …]`), offer to switch it to the app's helper. Both serve the same archive.

### 6.4 MCP helper

A standalone executable implementing SPEC §8 exactly: the same tool names, arguments, result shapes, paging and error handling as the Python server, so Claude can't tell them apart. It shares `ArchiveCore` with the app. It reads the archive location from the app's settings (shared `UserDefaults` suite) and falls back to the default path. It reads the Granola key from the Keychain. It writes logs to stderr only.

The **MCP conformance suite** (§8) runs the same JSON-RPC sessions against the Python server and the helper and compares the outputs.

### 6.5 Notifications

Only for:
- a source unhealthy per SPEC §5.3 (at most once a day per source)
- a failed backup
- a key that stopped working

And one "back to normal" notification after a problem clears. Never for successes.

### 6.6 Coexisting with the CLI

- If `~/Library/LaunchAgents/com.meeting-archive.nightly.plist` exists, Settings → General says "The command-line nightly job is also installed" and offers to turn it off. Running both is harmless (syncs are idempotent and retention handles duplicate backups), just redundant.
- Never modify the CLI's installation.

## 7. Privacy and security

- **Network:** the app talks only to the providers the user connected. No analytics, crash reporting or update checks to our servers in v1.
- **Secrets:** stored only in the Keychain. Use the same item as the CLI (`granola-api-key`, generic password), so a key added by either works for both. If the item was created by the `security` CLI, macOS may ask once for access; the app explains this before it happens.
- **Database:** the MCP helper opens it read-only for queries. Only the sync step writes.
- **Restores:** never delete user data without confirmation. Restoring backs up the current archive first.

## 8. Testing

1. **Golden fixtures.** Run `tests/fixtures/jamie_export.csv` and the Granola fixtures from `tests/test_granola.py` through both implementations. They must produce identical rows in `meetings`, `attendees` and `tags`, apart from `imported_at`, `updated_at` and `raw_json` key order.
2. **Cross-implementation round trip.** Python writes → the app reads, searches and backs up → Python reads the backup → and the same in reverse.
3. **MCP conformance.** A set of recorded JSON-RPC sessions (initialize, tools/list, each tool including errors, paging and malformed input) runs against both servers; responses must match.
4. **Unit tests** for everything in ArchiveCore: timestamps, retention, the transcript format, attendee parsing (including `addr <addr>`), backup staging and integrity failure, refusing newer schemas, and the 413 transcript fallback.
5. **Failure drills, tested by hand before each release:**
   - Wi-Fi off during sync
   - an invalid key
   - the Drive folder removed
   - Claude's config file missing or malformed
   - the app moved to a different folder
   - the CLI writing at the same moment as the app

Never commit real meeting data.

## 9. Distribution

- Developer ID signing (Kane Technology Group), hardened runtime, notarized, not sandboxed (the sandbox would block Claude's config and arbitrary backup folders).
- Ship as a DMG on GitHub Releases. In-app updates are a v1.1 decision; if added, use Sparkle.
- Bundle id `com.kanetechgroup.MeetingArchive`. App name **Meeting Archive**.

## 10. Done means

- [ ] A new user with a Granola Business key goes from download to Claude answering a question about their meetings in under five minutes, without opening Terminal.
- [ ] An existing CLI user's archive, Keychain key and backups are picked up with no migration.
- [ ] A week of normal use produces zero notifications and seven verified backups.
- [ ] Pulling the network, revoking the key or removing the backup folder each produces exactly one clear message, and things recover on their own once fixed.
- [ ] All four test layers in §8 pass, including MCP conformance against the Python server.
- [ ] SPEC.md needed no changes, or any changes were made to both implementations.

## 11. Suggested order

1. ArchiveCore + golden-fixture tests against Python
2. MCP helper + conformance suite (immediately useful: register it by hand and use it)
3. Syncer + menu bar
4. Backups
5. Onboarding + Claude config
6. Search window
7. Settings, notifications, failure drills, notarization
