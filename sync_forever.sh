#!/bin/sh
# Keep a live sync of one Overleaf project running: restart overleaf_sync.py
# 30 s after it exits, forever. Output is appended to <project_id>.log.
# When the Overleaf session is dead (exit 4), wait for the cookie file to change
# instead: every retry would be refused, and Overleaf rate-limits the host.
# Usage: sync_forever.sh PROJECT_ID   (run from the folder holding overleaf_sync.py)
set -u
[ $# -eq 1 ] || { echo "usage: $0 PROJECT_ID" >&2; exit 2; }
dir=$(cd "$(dirname "$0")" && pwd)
py="$dir/.venv/bin/python"
[ -x "$py" ] || py=python3
cookie=${OVERLEAF_COOKIE_FILE:-$HOME/.config/overleaf/cookie}
pause=${SYNC_FOREVER_PAUSE:-30}
cd "$dir" || exit 1
say() { echo "$(date -Is) [sync_forever] $*" >> "$log"; }
log="$1.log"
while :; do
    before=$(cksum < "$cookie" 2>/dev/null)
    "$py" -u overleaf_sync.py "$1" >> "$log" 2>&1
    rc=$?
    if [ "$rc" -eq 4 ] && [ -n "$before" ]; then
        say "Overleaf session dead, waiting for a new cookie in $cookie"
        while [ "$(cksum < "$cookie" 2>/dev/null)" = "$before" ]; do sleep "$pause"; done
        say "cookie changed, restarting"
    else
        say "overleaf_sync.py exited $rc, restarting in ${pause}s"
        sleep "$pause"
    fi
done
