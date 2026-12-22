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
1. Log in to https://www.overleaf.com/login in a PRIVATE window (a session of its own for $host).
2. Copy the value of the cookie overleaf_session2 (F12, Storage, Cookies).
3. Run: ssh -t $host $dir/overleaf_remote.py set-cookie   and paste it at the prompt.
4. Close the private window WITHOUT logging out.
The sync resumes by itself within a minute."
tell() { "$notify" --project overleaf-sync --priority high "$@" --message "$msg"; }
tell --channel email 2>/dev/null || tell || exit 4   # not told: try again next time
echo "$sum" > "$told"
exit 4
