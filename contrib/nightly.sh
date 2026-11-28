#!/bin/bash
# Superseded by `meeting-archive install-nightly` (v0.5), which needs neither this
# script nor the plist beside it. Both are kept so that a job installed from a
# clone before then keeps running; delete them once nobody's LaunchAgent points here.
#
# Nightly meeting-archive job: sync, back up, check health.
# Shows a macOS notification if anything fails, so a broken sync can't go unnoticed.
#
# Configure with environment variables (set them in the launchd plist):
#   MEETING_ARCHIVE_BACKUP_DIR  folder for dated snapshots (e.g. inside Google Drive)
#   GRANOLA_KEYCHAIN_SERVICE    Keychain item holding the Granola API key
#                               (default: granola-api-key; unset to skip Granola)
set -u
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

notify() {
    # Best-effort desktop notification; also lands in the log via stderr.
    echo "meeting-archive: $1" >&2
    osascript -e "display notification \"$1\" with title \"meeting-archive\"" 2>/dev/null || true
}

failed=0
service="${GRANOLA_KEYCHAIN_SERVICE-granola-api-key}"
if [ -n "$service" ]; then
    if key="$(security find-generic-password -s "$service" -w 2>/dev/null)"; then
        GRANOLA_API_KEY="$key" meeting-archive sync-granola || { notify "Granola sync failed"; failed=1; }
    else
        notify "Granola API key not found in Keychain ($service)"; failed=1
    fi
fi

if [ -n "${MEETING_ARCHIVE_BACKUP_DIR:-}" ]; then
    meeting-archive backup "$MEETING_ARCHIVE_BACKUP_DIR" || { notify "backup failed"; failed=1; }
fi

meeting-archive status || { notify "a source hasn't synced recently; run: meeting-archive status"; failed=1; }
exit $failed
