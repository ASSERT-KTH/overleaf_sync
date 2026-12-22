# overleaf-sync

Bidirectional live sync between Overleaf and an AI coding agent — without going through Git.

## The problem

Overleaf's Git integration is painful when two beings are editing simultaneously (human-human, human-agent): every push risks a conflict, and pushing while someone is typing in the browser fails outright. The Git bridge was not designed for high-frequency, automated writes.

## The solution

This project uses the Overleaf real-time collaboration protocol and speaks it directly. Changes flow both ways in real time — the same way a second browser tab would — so there are no commits, no pushes, and no conflicts.

## Status

Early MVP. The core sync loop is fully working:

- reads the current document state from Overleaf
- creates remote folders and documents for new local text files, including nested `\input` files,
  whether created while it runs (scanned every 2 s) or while it was stopped
- applies agent edits via `applyOtUpdate` (insert / delete ops)
- polls for remote changes and merges them locally
- triggers LaTeX compile on demand

### Starting on an existing folder

The last synced content of each doc is kept in `<output-dir>/.overleaf-sync/` (never synced,
ignored by git), so a restart does the same three-way merge as a reconnect:

- 💤 Local file unchanged since the last sync: updated from Overleaf, nothing pushed.
- ✏️ Edited offline: merged with the coauthors' edits, then pushed.
- 🗑️ Doc deleted or renamed on Overleaf: not created again; the local file stays, with a warning, but is no longer synced.
- 🌱 File created offline: created on Overleaf.

Without that record (first sync of a folder, or last synced by a version that kept none), a stale
file and an edited one look the same, so **Overleaf wins and nothing is pushed**:

- A differing local file is saved as `.overleaf-sync/saved/<time>/<path>`, then replaced. To push
  that version, copy it back while the sync runs.
- A local file missing on Overleaf is reported and left alone.

`--create-missing` creates every local text file that is missing on Overleaf, e.g. to
fill a new project from a local folder.

`python3 probe_startup.py` checks this live on a throwaway project.

A local text file created while the sync runs is created on Overleaf once two
scans in a row find it, so an editor's short-lived temporary file never gets there.
Editor backups and swap files (`x~`, `#x#`, `.x.swp`), LaTeX build outputs, `.git`
and git-ignored files are skipped. A failed creation is retried after 60 s; Overleaf
answers `400 file already exists` when a coauthor created the same path meanwhile,
and the doc is then joined at the next reconnect or restart.
`python3 probe_new_files.py` checks all of this live on a throwaway project.

Not yet covered: documents created on Overleaf after startup, binary asset
updates, renaming, moving, or deleting files.

## Usage

```bash
pip install requests websocket-client

python3 overleaf_sync.py <project_id>
```

Use `python3 overleaf_sync.py <project_id> --tex-only` to sync only `.tex`
files in both directions, including nested folders. Other files are left alone.
The option also works with `--listen`; without it, all text documents are synced.

`./sync_forever.sh <project_id>` keeps one sync running: it restarts
`overleaf_sync.py` 30 s after any exit and appends its output to `<project_id>.log`.
When the Overleaf session is dead (exit 4) it makes no request until the cookie file changes, then resumes.
Run it detached, e.g. `systemd-run --user --unit=overleaf-sync-<project_id> ./sync_forever.sh <project_id>`.

Get `overleaf_session2` from your browser cookies while logged in to overleaf.com
and pass it as `--cookie`, `$OVERLEAF_COOKIE`, or put it in `~/.config/overleaf/cookie`
(Firefox's cookie jar is read last). Get `project_id` from the URL (`/project/<id>`).

### Keeping a sync host up to date

`self_update.sh`, run daily by a scheduler in a checkout of this repository, brings it to
`origin/main`: **pushing to `main` deploys**. The new version is tested in a temporary worktree
(with the checkout's `.venv`, which needs `pytest`) before anything changes, then the
`overleaf-sync@<project_id>` user units are restarted and checked. Local changes are never
overwritten. The operator is told, once per version, when an update is refused or a sync does
not come back.

## Overleaf as a private backup remote

`overleaf_remote.py` gives any git repository a private remote on Overleaf, for agents
that must not leave work without a remote copy:

```bash
overleaf_remote.py create [REPO] [--name NAME] [--json]  # new project + remote `overleaf` + first backup
overleaf_remote.py push [REPO]                           # back up again; silent when nothing changed
overleaf_remote.py info [REPO] --json                    # project id, web URL, git URL
overleaf_remote.py keepalive                             # extend the cookie file's session
overleaf_remote.py set-cookie                            # check the cookie on stdin, store it
```

- 🍪 Overleaf's session cookie is rolling: each request moves its expiry 5 days
  ahead, same value. `keepalive`, run from a scheduler more often than that, keeps the
  session in `~/.config/overleaf/cookie` alive without a browser, saving the cookie if
  Overleaf rotates it. Once expired or ended (exit 4) only a fresh browser login helps:
  password login is behind reCAPTCHA. `overleaf_keepalive.sh` runs `keepalive` and tells
  the operator once per dead cookie (by email, else by any channel the host has).
- 👯 Give each host its own session. A cookie copied from a browser *is* that browser's session:
  logging out there kills it everywhere, however often `keepalive` ran. `./overleaf_login.py --host HOST`
  opens a throwaway Firefox that has your saved Overleaf login (and no other), waits for you to log in, and stores that session on HOST.

- 🌱 Overleaf seeds every new project with its own root commit, accepts only the
  branch `main` and refuses force pushes, so a plain `git push overleaf` fails.
  `push` instead sends a commit whose tree is the local HEAD's and whose parents are
  Overleaf's tip and every local branch tip: all history is kept, nothing local is rewritten.
- 🛑 If someone edited the project on Overleaf, `push` exits 3 and asks to
  `git merge overleaf/main` first; Overleaf edits are never overwritten.
- 🔑 `create` mints an Overleaf git token (`POST /oauth/personal-access-tokens`) when
  no credential for `git.overleaf.com` works on the host, and stores it with
  `git credential-store --file ~/.config/overleaf/git-credentials`.
- Exit codes: 1 error, 2 usage, 3 Overleaf has edits not in the repository,
  4 session cookie missing or expired.

## Live concurrent editing

While a coauthor types, their ops are merged into the local file, never written over it (`test_concurrent_edits.py`):

- 🧾 State per doc: `content` = server doc + our in-flight op; the file = `content` + edits not pushed yet.
- 📥 A coauthor's op is transformed (ShareJS text OT, `transform_x`) past our in-flight op and past the unpushed local edits, then applied to the file.
- 📤 A local change is sent as one `applyOtUpdate`; it is acknowledged by its stripped `{v, doc}` echo, not by the callback (which only means "queued"). One in flight per doc.
- 🔁 If the push is rejected or never echoed: re-join the doc and 3-way merge the local file onto the server content.
- 🤝 An identical edit on both sides (e.g. the folder was also updated by `git pull`) is applied once.

## Reconnecting

- ⏳ The wait doubles from 2 s to 5 min, or follows the server's `Retry-After`; a connection
  that lasted 60 s resets it.
- 🔑 A dead session is told from a lost project access by asking for the project list. The
  cookie is then read again; if it has not changed, the sync stops with exit code 4.

## Reconnect invariants (data-loss prevention)

These invariants are enforced by the test suite in `test_sync_reconnect.py` (103 tests covering every combination of edits during a network outage).

### Scenario A — No edits during disconnection (idle outage)
Both sides unchanged. **No-op.** Local file stays as-is.

### Scenario B — Only server edits (stale local)
Local file is **identical to the last-synced state** (the user did not edit locally during the outage).  
✅ **Invariant:** the local file is **overwritten** with the latest server content. The poll loop does **NOT** push anything to Overleaf.  
💣 This was the critical data-loss bug: the old code treated a stale file as a pending local edit and pushed old content back to the server, reverting all changes made during the outage.

### Scenario C — Only local edits (genuine pending edits)
Local file has **new content** relative to the pre-disconnect state; server is unchanged.  
✅ **Invariant:** local edits are preserved as-is. The poll loop computes OT ops from server content → local content and pushes them to Overleaf.

### Scenario D — Both sides edited different, non-overlapping regions
Both local and server have new content in distinct parts of the document.  
✅ **Invariant:** a 3-way merge is performed: local changes are computed as OT ops against the old state, then applied on top of the server state. Both sides' changes survive. The poll loop then pushes the merged result to Overleaf.

### Scenario E — Both sides edited overlapping regions
Both local and server modified the same span of text.  
✅ **Invariant:** OT merge is applied deterministically. No crash, no corrupted output, no data loss. Insertions from both sides survive where OT semantics allow.

### Poll-loop correctness (always)
For every reconnect, the in-memory state is set to the server content. The poll loop then diffs (in-memory state → local file) and pushes the result.  
✅ **Invariant:** `apply_sharejs_ops(new_memory, ops_to_push) == new_local` — the poll loop always faithfully reproduces the merged local content.
