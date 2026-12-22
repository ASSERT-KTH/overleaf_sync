#!/bin/sh
# Extend the Overleaf session of the cookie file; when it is dead, tell the
# operator once per cookie, by email or else by any channel this host has (only a browser login can renew it). For a scheduler,
# every few hours. Silent and exit 0 while the session lives, exit 4 once dead.
set -u
dir=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
py="$dir/.venv/bin/python"
[ -x "$py" ] || py=python3
cookie=$(readlink -f "${OVERLEAF_COOKIE_FILE:-$HOME/.config/overleaf/cookie}")
notify=${OVERLEAF_NOTIFY:-$HOME/bin/notify-operator.py}
told="$cookie.reported"   # holds the checksum of the dead cookie already reported
"$py" "$dir/overleaf_remote.py" keepalive
rc=$?
[ "$rc" -eq 4 ] || exit "$rc"
sum=$(cksum < "$cookie" 2>/dev/null)
[ "$(cat "$told" 2>/dev/null)" = "$sum" ] && exit 4
host=$(hostname)
msg="The Overleaf session of $host is dead: its live syncs are stopped until you renew it.
On your desktop, in the overleaf_sync checkout, run
    ./overleaf_login.py --host $host
and log in in the window it opens (it closes by itself).
The sync resumes by itself within a minute."
tell() { "$notify" --project overleaf-sync --priority high "$@" --message "$msg"; }
tell --channel email 2>/dev/null || tell || exit 4   # not told: try again next time
echo "$sum" > "$told"
exit 4
