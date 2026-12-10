#!/bin/sh
# Keep a live sync of one Overleaf project running: restart overleaf_sync.py
# 30 s after it exits, forever. Output is appended to <project_id>.log.
# Usage: sync_forever.sh PROJECT_ID   (run from the folder holding overleaf_sync.py)
set -u
[ $# -eq 1 ] || { echo "usage: $0 PROJECT_ID" >&2; exit 2; }
dir=$(cd "$(dirname "$0")" && pwd)
py="$dir/.venv/bin/python"
[ -x "$py" ] || py=python3
cd "$dir" || exit 1
while :; do
    "$py" -u overleaf_sync.py "$1" >> "$1.log" 2>&1
    echo "$(date -Is) [sync_forever] overleaf_sync.py exited $?, restarting in 30s" >> "$1.log"
    sleep 30
done
