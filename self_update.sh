#!/bin/sh
# Bring this checkout to origin/main and restart the syncs it runs. For a
# scheduler, on a host whose syncs are overleaf-sync@<project_id> user units.
#
# The new version is tested in a temporary worktree first: until its tests pass,
# nothing here changes. Silent when there is nothing to do or all went well.
# Tells the operator (once per version) when an update is refused or a sync does
# not come back. Exit 0 up to date or updated, 1 not updated or not healthy.
set -u

fail() {  # $1: version, $2: message
    echo "self_update: $2" >&2
    [ "$(cat "$told" 2>/dev/null)" = "$1" ] && exit 1
    msg="overleaf-sync update to $(echo "$1" | cut -c1-10) on $(hostname): $2"
    if "$notify" --project overleaf-sync --priority high --channel email --message "$msg" 2>/dev/null ||
       "$notify" --project overleaf-sync --priority high --message "$msg"; then
        echo "$1" > "$told"
    fi
    exit 1
}

main() {
    cd "$(dirname "$(readlink -f "$0")")" || exit 1
    dir=$(pwd)
    notify=${OVERLEAF_NOTIFY:-$HOME/bin/notify-operator.py}
    secs=${SELF_UPDATE_WAIT:-90}
    told="$dir/.git/self-update-reported"
    exec 9> "$dir/.git/self-update.lock"
    flock -n 9 || exit 0

    git fetch -q origin main || { echo "self_update: cannot fetch, next run retries" >&2; exit 1; }
    new=$(git rev-parse FETCH_HEAD)
    [ "$(git rev-parse HEAD)" = "$new" ] && exit 0

    [ -z "$(git status --porcelain --untracked-files=no)" ] ||
        fail "$new" "refused, tracked files were changed locally in $dir"
    git merge-base --is-ancestor HEAD "$new" ||
        fail "$new" "refused, $dir has commits that are not on origin/main"

    tmp=$(mktemp -d)
    trap 'git worktree remove --force "$tmp/new" 2>/dev/null; rmdir "$tmp" 2>/dev/null' EXIT
    git worktree add -q --detach "$tmp/new" "$new" || fail "$new" "cannot check out the new version"
    if ! out=$(cd "$tmp/new" && "$dir/.venv/bin/python" -m pytest -q -p no:cacheprovider 2>&1 9>&-); then
        fail "$new" "refused, its tests fail; the syncs keep the current version.
$(echo "$out" | tail -n 15)"
    fi
    git merge -q --ff-only "$new" || fail "$new" "git merge failed in $dir"

    down=""
    for unit in $(systemctl --user list-units --plain --no-legend --state=active 'overleaf-sync@*.service' | cut -d' ' -f1); do
        id=${unit#overleaf-sync@}
        log="$dir/${id%.service}.log"
        size=$(wc -c < "$log" 2>/dev/null || echo 0)
        systemctl --user restart "$unit" || { down="$down $unit"; continue; }
        end=$(($(date +%s) + secs))
        # A dead Overleaf session is reported by overleaf_keepalive.sh, not here.
        until tail -c "+$((size + 1))" "$log" 2>/dev/null | grep -qE "Bidirectional sync active|session dead"; do
            [ "$(date +%s)" -lt "$end" ] || { down="$down $unit"; break; }
            sleep 1
        done
    done
    [ -z "$down" ] || fail "$new" "installed, but not syncing after ${secs}s:$down (see its .log in $dir)"
}

# In a function, so that the shell has read all of it before the merge replaces this file.
main "$@"
exit 0
