#!/usr/bin/env python3
"""
overleaf_sync.py — Live sync between an Overleaf project and a local folder
===========================================================================

Uses Overleaf's real-time protocol (Socket.io over WebSocket), the one the
browser editor uses, instead of the Git bridge, so local edits (e.g. by an
agent) and coauthors typing in the browser merge live, with no push
conflicts.

USAGE
-----
  python3 overleaf_sync.py [project_id] [--listen] [--output-dir DIR]

  project_id   from the Overleaf URL; if omitted, read from a
               `git remote` pointing at git.overleaf.com/<project_id>
  --output-dir default ./<project_id>
  --listen     read-only mirror: Overleaf → local folder

MODES
-----
  Sync (default), Overleaf ↔ local:
    - joins every doc of the project and writes it to the output folder
    - creates Overleaf folders/documents for new local text files (including
      nested \\input and bibliography files)
    - never syncs anything under .git, LaTeX build outputs (.aux, .log,
      .out, ...) or paths ignored by git (.gitignore, global excludes)
    - remote ops (otUpdateApplied) are applied in memory and merged into
      the local file, keeping not-yet-pushed local edits
    - local files are polled every 0.5 s by path (survives editors that
      replace the file on save); a change is diffed against the last
      synced content by line, then by word, and pushed as one
      applyOtUpdate, so unchanged text is never deleted and re-inserted
    - on a rejected op or a reconnect, the doc is re-joined and the local
      file 3-way merged onto the server content
    - the last synced content of each doc is kept in .overleaf-sync/ inside
      the output folder, so a restart merges like a reconnect: a stale file
      is updated, offline edits are merged and pushed
    - without that record (first sync of the folder), Overleaf wins: a local
      file that differs is saved under .overleaf-sync/saved/ and replaced,
      and local files missing on Overleaf are reported, not created
    - a doc deleted or renamed on Overleaf is not created again from the
      local file, which is kept but no longer synced
    - --create-missing creates all local files that are missing on Overleaf
    - stops if the output folder is moved or replaced

  Listen (--listen): Overleaf → local only, no pushes.

AUTH
----
  The overleaf_session2 cookie, from the first of:
    --cookie, $OVERLEAF_COOKIE, the file $OVERLEAF_COOKIE_FILE or
    ~/.config/overleaf/cookie, Firefox cookies.sqlite (default profile,
    or --firefox-profile / --cookie-db)

EXIT CODES
----------
  0 stopped by Ctrl-C, 1 error, 2 usage, 4 the Overleaf session is expired or
  was ended (log in again; retrying cannot help).

Dependencies: pip install requests websocket-client
"""

import argparse
import configparser
import datetime
import difflib
import gzip
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import zlib
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse


# ---------------------------------------------------------------------------
# DNS fallback via getent (handles filtered /etc/resolv.conf)
# ---------------------------------------------------------------------------

@contextmanager
def dns_override_if_needed(url: str):
    """
    If Python's resolver can't resolve the host in url (e.g. because
    /etc/resolv.conf points to filtered public DNS), fall back to
    `getent hosts` which uses the full nsswitch chain (systemd-resolved,
    NSCD, /etc/hosts).  Monkey-patches socket.getaddrinfo for the duration.
    """
    hostname = urlparse(url).hostname
    if not hostname:
        yield
        return

    try:
        socket.getaddrinfo(hostname, 443)
        yield
        return
    except socket.gaierror:
        pass

    try:
        result = subprocess.run(
            ["getent", "hosts", hostname],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0 or not result.stdout.strip():
            yield
            return
        ip = result.stdout.split()[0]
    except (FileNotFoundError, subprocess.TimeoutExpired):
        yield
        return

    print(f"  [dns] {hostname} → {ip} (via getent fallback)")
    original_getaddrinfo = socket.getaddrinfo

    def patched(host, port, *args, **kwargs):
        if host == hostname:
            return original_getaddrinfo(ip, port, *args, **kwargs)
        return original_getaddrinfo(host, port, *args, **kwargs)

    socket.getaddrinfo = patched
    try:
        yield
    finally:
        socket.getaddrinfo = original_getaddrinfo


# ---------------------------------------------------------------------------
# Firefox cookie lookup
# ---------------------------------------------------------------------------

def _default_firefox_profile_dir() -> Path | None:
    root = Path.home() / ".mozilla" / "firefox"
    profiles_ini = root / "profiles.ini"
    if not profiles_ini.exists():
        return None

    cfg = configparser.ConfigParser()
    cfg.read(profiles_ini)

    for section in cfg.sections():
        if section.startswith("Install") and cfg.has_option(section, "Default"):
            candidate = root / cfg.get(section, "Default")
            if candidate.exists():
                return candidate

    for section in cfg.sections():
        if not section.startswith("Profile"):
            continue
        if cfg.get(section, "Default", fallback="0") != "1":
            continue
        rel = cfg.get(section, "IsRelative", fallback="1") == "1"
        path = Path(cfg.get(section, "Path", fallback=""))
        candidate = root / path if rel else path
        if candidate.exists():
            return candidate

    dbs = sorted(root.glob("*/cookies.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
    return dbs[0].parent if dbs else None


EXIT_AUTH = 4  # same code as overleaf_remote.py


class SessionExpired(Exception):
    """Overleaf no longer accepts the session cookie: only a new login helps."""


def session_is_dead(http) -> bool:
    """
    Whether Overleaf refuses the session of `http` (a requests session).  A
    project page answers 403 both to a dead session and to a user without
    access; the project list redirects to the login page only in the first case.
    """
    r = http.get("https://www.overleaf.com/project", allow_redirects=False, timeout=30)
    return r.status_code == 401 or (
        r.status_code in (301, 302, 303) and "/login" in r.headers.get("Location", ""))


COOKIE_FILE = Path.home() / ".config" / "overleaf" / "cookie"


def read_cookie_file() -> str | None:
    """overleaf_session2 from $OVERLEAF_COOKIE_FILE or ~/.config/overleaf/cookie, if set."""
    path = Path(os.environ.get("OVERLEAF_COOKIE_FILE") or COOKIE_FILE).expanduser()
    try:
        text = path.read_text().strip()
    except OSError:
        return None
    m = re.search(r"overleaf_session2=([^;\s]+)", text)
    return m.group(1) if m else (text or None)


def load_overleaf_cookie(
    explicit_cookie: str | None = None,
    firefox_profile: str | None = None,
    cookie_db: str | None = None,
) -> str:
    """
    Resolve overleaf_session2, preferring:
      1. explicit_cookie argument
      2. OVERLEAF_COOKIE env var
      3. the file $OVERLEAF_COOKIE_FILE, else ~/.config/overleaf/cookie
         (the bare value, or overleaf_session2=<value>)
      4. Firefox cookies.sqlite
    """
    if explicit_cookie:
        return explicit_cookie

    env_cookie = os.environ.get("OVERLEAF_COOKIE")
    if env_cookie:
        return env_cookie

    file_cookie = read_cookie_file()
    if file_cookie:
        return file_cookie

    candidates: list[Path] = []
    if cookie_db:
        candidates.append(Path(cookie_db).expanduser())
    else:
        profile_dir = Path(firefox_profile).expanduser() if firefox_profile else _default_firefox_profile_dir()
        if profile_dir is not None:
            candidates.append(profile_dir / "cookies.sqlite")
        root = Path.home() / ".mozilla" / "firefox"
        candidates.extend(
            p for p in sorted(root.glob("*/cookies.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
            if p not in candidates
        )

    candidates = [p for p in candidates if p.exists()]
    if not candidates:
        print(
            "Error: could not resolve overleaf_session2.\n"
            "Tried:\n"
            "  --cookie\n"
            "  $OVERLEAF_COOKIE\n"
            f"  $OVERLEAF_COOKIE_FILE or {COOKIE_FILE}\n"
            "  Firefox cookies.sqlite\n"
            "Pass --cookie explicitly or use --firefox-profile / --cookie-db."
        )
        sys.exit(1)

    best_row = None
    best_db = None
    for db_path in candidates:
        tmp_dir = Path(tempfile.mkdtemp(prefix="overleaf-cookie-"))
        tmp_db = tmp_dir / "cookies.sqlite"
        try:
            shutil.copy2(db_path, tmp_db)
            with sqlite3.connect(tmp_db) as conn:
                row = conn.execute(
                    """
                    SELECT value, lastAccessed
                    FROM moz_cookies
                    WHERE name = 'overleaf_session2'
                      AND (host = '.overleaf.com' OR host = 'www.overleaf.com')
                    ORDER BY lastAccessed DESC
                    LIMIT 1
                    """
                ).fetchone()
            if row and (best_row is None or row[1] > best_row[1]):
                best_row = row
                best_db = db_path
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    if best_row and best_row[0]:
        return best_row[0]

    print(
        "Error: overleaf_session2 not found in Firefox cookie jars.\n"
        f"Checked: {', '.join(str(p) for p in candidates)}\n"
        "Pass --cookie explicitly if your active browser session is elsewhere."
    )
    sys.exit(1)


# ---------------------------------------------------------------------------
# OT helpers
# ---------------------------------------------------------------------------

def _trimmed_replace(old: str, new: str, offset: int) -> list[dict]:
    """
    Ops (ascending, delete before insert) turning old into new, where both
    are one changed region located at `offset` in the document.  Common
    leading/trailing chars are kept, so only the changed span is touched.
    """
    prefix = 0
    max_prefix = min(len(old), len(new))
    while prefix < max_prefix and old[prefix] == new[prefix]:
        prefix += 1
    o_end, n_end = len(old), len(new)
    while o_end > prefix and n_end > prefix and old[o_end - 1] == new[n_end - 1]:
        o_end -= 1
        n_end -= 1
    ops = []
    # Delete before insert at the same position: each op sees the document
    # left by the previous one, so an insert first would make the delete
    # remove the inserted text instead of the old text.
    if o_end > prefix:
        ops.append({"p": offset + prefix, "d": old[prefix:o_end]})
    if n_end > prefix:
        ops.append({"p": offset + prefix, "i": new[prefix:n_end]})
    return ops


def compute_ot_ops(old: str, new: str) -> list[dict]:
    """
    Diff old → new and return ShareJS ops in descending position order, so
    they can be applied sequentially without shifting offsets.

    Unchanged lines are never part of an op: edits are found with a
    line-level diff (fast even on large near-identical texts, unlike a
    char-level SequenceMatcher), then each changed line block is split into
    word-level spans (see _word_blocks), each trimmed to its changed chars.
    Two small edits far apart thus give two small ops,
    never one replace of everything in between: such a replace would revert
    a coauthor's concurrent edits in that span and move their insertions
    to its edge.
    """
    if old == new:
        return []
    old_lines = old.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    old_off = [0]
    for line in old_lines:
        old_off.append(old_off[-1] + len(line))
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    blocks = [
        block
        for tag, i1, i2, j1, j2 in matcher.get_opcodes()
        if tag != "equal"
        for block in _word_blocks("".join(old_lines[i1:i2]), "".join(new_lines[j1:j2]), old_off[i1])
    ]
    # Last block first (positions of earlier blocks stay valid); within a
    # block keep [delete, insert].
    return [op for block in reversed(blocks) for op in block]


_TOKEN = re.compile(r"\w+|\s+|[^\w\s]")
_WORD_DIFF_MAX_TOKENS = 20000  # beyond this, token SequenceMatcher gets slow
_WORD_DIFF_MIN_SIMILARITY = 0.5  # below this, the block is a real rewrite


def _word_blocks(old: str, new: str, offset: int) -> list[list[dict]]:
    """
    Split one changed line block (e.g. a reflowed or lightly edited
    paragraph) into word-level replaces, so unchanged words are not
    deleted and re-inserted.  A block that is mostly new text stays one
    replace: matching stray "the"/"\\cite" tokens would only scatter it.
    Returns ascending lists of ops, one per changed span.
    """
    old_t, new_t = _TOKEN.findall(old), _TOKEN.findall(new)
    if not old_t or not new_t or len(old_t) + len(new_t) > _WORD_DIFF_MAX_TOKENS:
        return [_trimmed_replace(old, new, offset)]
    matcher = difflib.SequenceMatcher(None, old_t, new_t, autojunk=False)
    opcodes = matcher.get_opcodes()
    same = sum(len("".join(old_t[i1:i2])) for tag, i1, i2, _, _ in opcodes if tag == "equal")
    if 2 * same < _WORD_DIFF_MIN_SIMILARITY * (len(old) + len(new)):
        return [_trimmed_replace(old, new, offset)]
    old_off = [0]
    for tok in old_t:
        old_off.append(old_off[-1] + len(tok))
    spans = [
        _trimmed_replace("".join(old_t[i1:i2]), "".join(new_t[j1:j2]), old_off[i1])
        for tag, i1, i2, j1, j2 in opcodes
        if tag != "equal"
    ]
    # Slide each pure insert/delete as far right as it goes without changing
    # the result (e.g. insert " B" before "W" in "A W" → "B " after "A ").
    # This matches a char-level diff with a maximal common prefix, and keeps
    # an insert out of a concurrent delete that ends where the insert starts.
    for k, span in enumerate(spans):
        if len(span) != 1:
            continue
        op = span[0]
        limit = spans[k + 1][0]["p"] if k + 1 < len(spans) else len(old)
        p = op["p"]
        if "i" in op:
            text = op["i"]
            while p < limit and old[p] == text[0]:
                text = text[1:] + old[p]
                p += 1
            span[0] = {"p": p, "i": text}
        else:
            n = len(op["d"])
            while p + n < limit and old[p] == old[p + n]:
                p += 1
            span[0] = {"p": p, "d": old[p:p + n]}
    return [[{**op, "p": op["p"] + offset} for op in span] for span in spans]


def decode_doc_line(line: str) -> str:
    """
    Undo the line encoding applied by Overleaf's joinDoc response.

    The real-time server sends each doc line as `unescape(encodeURIComponent(line))`,
    i.e. its UTF-8 bytes packed one per char (the browser reverses it with
    `decodeURIComponent(escape(line))`).  Without this, "’" arrives as "â\\x80\\x99".
    otUpdateApplied ops are NOT encoded this way, only joinDoc lines.
    """
    try:
        return line.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        # Already a proper unicode string (char > U+00FF, or not valid UTF-8 bytes).
        return line


def apply_sharejs_ops(content: str, ops: list[dict]) -> str:
    """
    Apply a list of ShareJS ops received from the server to a local string.
    Op format: {"p": position, "i": inserted_text} or {"p": position, "d": deleted_text}
    """
    for op in ops:
        p = op["p"]
        if "i" in op:
            content = content[:p] + op["i"] + content[p:]
        elif "d" in op:
            content = content[:p] + content[p + len(op["d"]):]
    return content


# Overleaf (ShareJS in JS) counts positions in UTF-16 code units; Python str
# indexes code points.  They differ after any char outside the BMP (emoji,
# some math symbols).  compute_ot_ops / apply_sharejs_ops work in code points;
# the two helpers below convert at the wire boundary.

def _cp_to_utf16(content: str, p: int) -> int:
    if content.isascii():
        return p
    return len(content[:p].encode("utf-16-le", "surrogatepass")) // 2


def _utf16_to_cp(content: str, p16: int) -> int:
    if content.isascii():
        return p16
    units = content.encode("utf-16-le", "surrogatepass")[: 2 * p16]
    return len(units.decode("utf-16-le", "surrogatepass"))


def ops_to_wire(old_content: str, ops: list[dict]) -> list[dict]:
    """
    Convert ops from compute_ot_ops(old_content, ...) to UTF-16 positions.
    Valid because ops are in descending position order: when each op runs on
    the server, the text before its position is still old_content[:p].
    """
    return [{**op, "p": _cp_to_utf16(old_content, op["p"])} for op in ops]


_NON_BMP = re.compile("[\U00010000-\U0010FFFF]")


def sanitize_non_bmp(content: str) -> str:
    """
    Replace each non-BMP char with two U+FFFD, which is what Overleaf stores
    for it (verified live: emoji sent as JSON escapes or raw UTF-8 both come
    back as U+FFFD U+FFFD).  Same UTF-16 length, so positions are unaffected.
    """
    return _NON_BMP.sub("��", content)


def apply_wire_ops(content: str, ops: list[dict]) -> str:
    """Apply server ops (UTF-16 positions) sequentially to a local string."""
    return apply_sharejs_ops(content, wire_to_cp(content, ops))


def wire_to_cp(content: str, ops: list[dict]) -> list[dict]:
    """Convert server ops (UTF-16 positions, applied sequentially) to code points."""
    out = []
    for op in ops:
        cp_op = {**op, "p": _utf16_to_cp(content, op["p"])}
        out.append(cp_op)
        content = apply_sharejs_ops(content, [cp_op])
    return out


# OT transform for ShareJS text ops (port of share/lib/types/text.js).  An op
# is a list of {p,i}/{p,d} components applied sequentially.  Our ops are the
# "left" side, as on the Overleaf server: concurrent inserts at the same
# position put ours first.

def _transform_pos(pos: int, c: dict, insert_after: bool = False) -> int:
    if "i" in c:
        if c["p"] < pos or (c["p"] == pos and insert_after):
            return pos + len(c["i"])
        return pos
    if pos <= c["p"]:
        return pos
    if pos <= c["p"] + len(c["d"]):
        return c["p"]
    return pos - len(c["d"])


def _transform_component(dest: list[dict], c: dict, other: dict, side: str) -> None:
    if "i" in c:
        if c["i"]:
            dest.append({"p": _transform_pos(c["p"], other, side == "right"), "i": c["i"]})
        return
    if "i" in other:
        s = c["d"]
        if c["p"] < other["p"]:
            dest.append({"p": c["p"], "d": s[: other["p"] - c["p"]]})
            s = s[other["p"] - c["p"]:]
        if s:
            dest.append({"p": c["p"] + len(other["i"]), "d": s})
        return
    # delete vs delete
    if c["p"] >= other["p"] + len(other["d"]):
        dest.append({"p": c["p"] - len(other["d"]), "d": c["d"]})
    elif c["p"] + len(c["d"]) <= other["p"]:
        dest.append(c)
    else:
        d = ""
        if c["p"] < other["p"]:
            d = c["d"][: other["p"] - c["p"]]
        if c["p"] + len(c["d"]) > other["p"] + len(other["d"]):
            d += c["d"][other["p"] + len(other["d"]) - c["p"]:]
        if d:
            dest.append({"p": _transform_pos(c["p"], other), "d": d})


def transform_x(left: list[dict], right: list[dict]) -> tuple[list[dict], list[dict]]:
    """
    Given ops `left` and `right` both applicable to the same document, return
    (left', right') such that apply(apply(doc, left), right') ==
    apply(apply(doc, right), left').
    """
    new_right: list[dict] = []
    for rc in right:
        new_left: list[dict] = []
        k = 0
        cur: dict | None = rc
        while k < len(left):
            next_c: list[dict] = []
            _transform_component(new_left, left[k], cur, "left")
            _transform_component(next_c, cur, left[k], "right")
            k += 1
            if len(next_c) == 1:
                cur = next_c[0]
            elif not next_c:
                new_left.extend(left[k:])
                cur = None
                break
            else:
                l2, r2 = transform_x(left[k:], next_c)
                new_left.extend(l2)
                new_right.extend(r2)
                cur = None
                break
        if cur is not None:
            new_right.append(cur)
        left = new_left
    return left, new_right


def merge3(base: str, mine: str, theirs: str) -> str:
    """3-way merge: apply both base→mine and base→theirs edits, an edit made by both once."""
    mine_ops = compute_ot_ops(base, mine)
    # Ops are in descending order, so every position refers to `base`: equal
    # ops are the same edit, and dropping one leaves the others valid.
    theirs_ops = [op for op in compute_ot_ops(base, theirs) if op not in mine_ops]
    _, theirs_t = transform_x(mine_ops, theirs_ops)
    return apply_sharejs_ops(mine, theirs_t)


# ---------------------------------------------------------------------------
# Socket.io client with event handler support
# ---------------------------------------------------------------------------

class TrackingSocketIOClient:
    """
    Thin wrapper around SocketIOClient that adds named event handler
    registration and suppresses the default noisy logging.
    """

    def __init__(self, session, project_id: str):
        sys.path.insert(0, str(Path(__file__).parent))
        from overleaf_cli import SocketIOClient as _Base
        self._base = _Base(session, project_id)
        self._handlers: dict[str, callable] = {}
        self._orig_on_close = self._base._on_close
        # Override the base _handle_event to route through our handlers
        self._base._handle_event = self._handle_event
        self._base._on_close = self._on_close

    def on(self, event_name: str, handler: callable):
        self._handlers[event_name] = handler

    def _handle_event(self, name: str, args: list):
        if name in self._handlers:
            try:
                self._handlers[name](args)
            except Exception as e:
                print(f"  [ws] handler error for {name}: {e}")

    def _on_close(self, ws, code, msg):
        self._base._connected.clear()
        self._orig_on_close(ws, code, msg)

    # Delegate everything else to the base client
    def connect(self): return self._base.connect()
    def run_forever(self): return self._base.run_forever()

    def join_project(self) -> dict:
        """
        Send joinProject and collect the response.
        Overleaf may respond via an ack (type 6) OR a joinProjectResponse
        event (type 5); handle whichever arrives first.
        """
        result = {}
        done = threading.Event()

        def on_event(args):
            # event path: args[0] = {"publicId": ..., "project": {rootFolder, ...}}
            if args and isinstance(args[0], dict):
                if "publicId" in args[0]:
                    result["_public_id"] = args[0]["publicId"]
                result.update(args[0].get("project", args[0]))
            done.set()

        def on_ack(data):
            # ack path: data = [null, {rootFolder, ...}]
            if data and len(data) > 1 and data[1]:
                result.update(data[1])
            done.set()

        self._handlers["joinProjectResponse"] = on_event
        self._base._connected.wait(timeout=10)
        self._base.send_event(
            "joinProject", [{"project_id": self._base.project_id}], callback=on_ack
        )
        done.wait(timeout=10)
        self._handlers.pop("joinProjectResponse", None)
        return result

    def create_folder(self, parent_folder_id: str, name: str) -> dict:
        """Create a project folder via the same REST endpoint as the browser."""
        response = self._base.session.session.post(
            f"https://www.overleaf.com/project/{self._base.project_id}/folder",
            json={"name": name, "parent_folder_id": parent_folder_id},
            headers=self._base.session._json_headers(),
        )
        response.raise_for_status()
        return response.json()

    def create_doc(self, parent_folder_id: str, name: str) -> dict:
        """Create an empty editable document in a project folder."""
        response = self._base.session.session.post(
            f"https://www.overleaf.com/project/{self._base.project_id}/doc",
            json={"name": name, "parent_folder_id": parent_folder_id},
            headers=self._base.session._json_headers(),
        )
        response.raise_for_status()
        return response.json()

    def join_doc(self, doc_id):
        lines, version = self._base.join_doc(doc_id)
        return [decode_doc_line(line) for line in lines], version

    def leave_doc(self, doc_id): return self._base.leave_doc(doc_id)
    def send_event(self, *a, **kw): return self._base.send_event(*a, **kw)
    def disconnect(self): return self._base.disconnect()
    def is_connected(self): return self._base._running and self._base._connected.is_set()


# ---------------------------------------------------------------------------
# Local exclusion: never sync git internals, build outputs or ignored files
# ---------------------------------------------------------------------------

STATE_DIR = ".overleaf-sync"  # our own records, inside the output folder

LATEX_BUILD_SUFFIXES = {
    ".aux", ".log", ".out", ".toc", ".lof", ".lot", ".bbl", ".blg", ".fls",
    ".fdb_latexmk", ".synctex", ".nav", ".snm", ".vrb", ".xdv", ".dvi",
    ".bcf", ".run.xml", ".idx", ".ilg", ".ind",
}


def excluded_paths(root: Path, pathnames: list[str]) -> set[str]:
    """
    The subset of `pathnames` (posix, relative to `root`) that must never be
    synced: anything with a `.git` or `.overleaf-sync` component, LaTeX build
    outputs, and paths git ignores (when `root` is inside a git work tree).
    """
    excluded = {
        p for p in pathnames
        if not {".git", STATE_DIR}.isdisjoint(p.split("/"))
        or any(p.endswith(s) for s in LATEX_BUILD_SUFFIXES)
        or p.endswith(".synctex.gz")
    }
    rest = [p for p in pathnames if p not in excluded]
    if not rest:
        return excluded
    git = ["git", "-C", str(root)]
    try:
        top = subprocess.run(git + ["rev-parse", "--show-toplevel"], capture_output=True, text=True)
        if top.returncode != 0:  # not a git work tree
            return excluded
        # A parent repo that ignores the whole sync folder says nothing about
        # the files inside it.
        if Path(top.stdout.strip()).resolve() != root.resolve() and subprocess.run(
            git + ["check-ignore", "-q", "."], capture_output=True
        ).returncode == 0:
            return excluded
        res = subprocess.run(
            git + ["check-ignore", "-z", "--stdin"],
            input="\0".join(rest) + "\0", capture_output=True, text=True,
        )
    except FileNotFoundError:  # git not installed
        return excluded
    # 0: some ignored, 1: none ignored
    if res.returncode == 0:
        excluded.update(p for p in res.stdout.split("\0") if p)
    return excluded


# ---------------------------------------------------------------------------
# Last synced content, kept across restarts
# ---------------------------------------------------------------------------

class BaseStore:
    """
    The last content of each doc that both Overleaf and the local file had,
    i.e. the base of the 3-way merge done at the next start.

    It lives inside the synced folder so that it always describes the files
    next to it: a folder restored from a backup or copied from elsewhere comes
    with its own, equally old, base.  Records are gzipped: a version of this
    tool that does not know the folder skips them as binary files.

    A path recorded with content None was held back: it exists locally, not on
    Overleaf, and was never synced.
    """

    def __init__(self, output_dir: Path, project_id: str):
        self._root = output_dir / STATE_DIR
        self._dir = self._root / project_id
        self._marker = self._dir / "initialized"
        self._bases: dict[str, str | None] = {}
        for f in self._dir.glob("*.gz"):
            try:
                record = json.loads(gzip.decompress(f.read_bytes()))
                self._bases[record["path"]] = record["content"]
            except (OSError, EOFError, ValueError, KeyError, zlib.error) as e:
                print(f"  [sync] ignoring unreadable {f}: {e}", flush=True)
        # Whether a sync of this folder with this project ever got started.
        self.initialized = self._marker.exists()

    def _file(self, pathname: str) -> Path:
        return self._dir / (hashlib.sha1(pathname.encode()).hexdigest() + ".gz")

    def _mkdir(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        ignore = self._root / ".gitignore"
        if not ignore.exists():
            ignore.write_text("*\n", encoding="utf-8")

    def __contains__(self, pathname: str) -> bool:
        return pathname in self._bases

    def paths(self) -> set[str]:
        return set(self._bases)

    def get(self, pathname: str) -> str | None:
        return self._bases.get(pathname)

    def save(self, pathname: str, content: str | None) -> None:
        """
        Record `content` as synced.  Call it after writing the local file: if
        we die in between, the next start merges an edit twice-seen (merge3
        applies it once), whereas a base newer than the file would make the
        stale file look like an edit that reverts Overleaf.
        """
        if pathname in self._bases and self._bases[pathname] == content:
            return
        self._mkdir()
        data = json.dumps({"path": pathname, "content": content}).encode()
        target = self._file(pathname)
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(gzip.compress(data, compresslevel=1))
        os.replace(tmp, target)
        self._bases[pathname] = content

    def forget(self, pathname: str) -> None:
        self._bases.pop(pathname, None)
        self._file(pathname).unlink(missing_ok=True)

    def mark_initialized(self) -> None:
        if not self.initialized:
            self._mkdir()
            self._marker.touch()
            self.initialized = True

    def set_aside(self, pathname: str, content: str) -> Path:
        """Keep a copy of a local file about to be replaced; return its path."""
        self._mkdir()
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        copy = self._root / "saved" / stamp / pathname
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_text(content, encoding="utf-8")
        return copy


# ---------------------------------------------------------------------------
# Project doc-tree helpers
# ---------------------------------------------------------------------------

def collect_docs_from_project(project_data: dict) -> dict[str, str]:
    """Extract {doc_id: pathname} from the project's folder tree."""
    return {file["id"]: pathname for pathname, file in collect_project_files(project_data).items()}


def collect_project_files(project_data: dict) -> dict[str, dict[str, str]]:
    """Extract {pathname: {"id": doc_id, "parent": folder_id}} from the tree."""
    out: dict[str, dict[str, str]] = {}

    def _recurse(folder: dict, prefix: str) -> None:
        for doc in folder.get("docs", []):
            out[prefix + doc["name"]] = {"id": doc["_id"], "parent": folder["_id"]}
        for sub in folder.get("folders", []):
            _recurse(sub, prefix + sub["name"] + "/")

    for root in project_data.get("rootFolder", []):
        _recurse(root, "")
    return out


def collect_folders_from_project(project_data: dict) -> dict[str, str]:
    """Extract {pathname: folder_id}; the empty pathname is the root folder."""
    out: dict[str, str] = {}

    def _recurse(folder: dict, prefix: str) -> None:
        out[prefix.rstrip("/")] = folder["_id"]
        for sub in folder.get("folders", []):
            _recurse(sub, prefix + sub["name"] + "/")

    for root in project_data.get("rootFolder", []):
        _recurse(root, "")
    return out


# ---------------------------------------------------------------------------
# Logging helpers
# ---------------------------------------------------------------------------

import time as _time


def _ts() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ops_summary(ops: list[dict]) -> str:
    inserted = sum(len(op["i"]) for op in ops if "i" in op)
    deleted  = sum(len(op["d"]) for op in ops if "d" in op)
    parts = []
    if inserted:
        parts.append(f"+{inserted}ch")
    if deleted:
        parts.append(f"-{deleted}ch")
    return ", ".join(parts) if parts else "no-op"


# ---------------------------------------------------------------------------
# Listen mode
# ---------------------------------------------------------------------------

class OverleafListener:
    """
    Passive sync: joins every live document in a project, writes initial
    content to disk, then applies incoming OT updates in real time.

    No model, no editing — purely Overleaf → local filesystem.
    """

    def _accept_path(self, pathname: str) -> bool:
        return not self.tex_only or Path(pathname).suffix == ".tex"

    def __init__(self, project_id: str, session_cookie: str, output_dir: str, tex_only: bool = False):
        self.tex_only = tex_only
        self.project_id = project_id
        self.session_cookie = session_cookie
        self.output_dir = Path(output_dir)

        self._lock = threading.Lock()
        self._docs: dict[str, dict] = {}  # doc_id → {content, version, path}
        self._ws: TrackingSocketIOClient | None = None
        self._bases = BaseStore(self.output_dir, project_id)  # for a later two-way sync

    def _on_ot_update(self, args: list):
        payload = args[0] if args else {}
        doc_id = payload.get("doc")
        v = payload.get("v")
        ops = payload.get("op", [])

        with self._lock:
            if doc_id not in self._docs:
                return
            state = self._docs[doc_id]
            if ops:
                state["content"] = apply_wire_ops(state["content"], ops)
            if v is not None:
                state["version"] = v + 1
            out_path = self.output_dir / state["path"]
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(state["content"], encoding="utf-8")
            self._bases.save(state["path"], state["content"])
            label = (state["path"], state["version"], _ops_summary(ops))

        print(f"  {_ts()} overleaf→local  {label[0]}  v{label[1]}  ({label[2]})")

    def run(self):
        sys.path.insert(0, str(Path(__file__).parent))
        from overleaf_cli import OverleafSession

        s = OverleafSession(self.session_cookie)
        s.get_project_bootstrap(self.project_id)

        # Connect WebSocket — joinProject returns the full doc tree
        self._ws = TrackingSocketIOClient(s, self.project_id)
        self._ws.on("otUpdateApplied", self._on_ot_update)
        self._ws.connect()
        self._ws.run_forever()
        project_data = self._ws.join_project()
        docs = collect_docs_from_project(project_data)

        if not docs:
            print("Error: no documents found in project.")
            sys.exit(1)

        # Join each doc and write initial content to disk
        self.output_dir.mkdir(parents=True, exist_ok=True)
        print(f"\nSyncing {len(docs)} document(s) → {self.output_dir}/\n")
        for doc_id, pathname in sorted(docs.items(), key=lambda x: x[1]):
            if not self._accept_path(pathname):
                continue
            lines, version = self._ws.join_doc(doc_id)
            content = "\n".join(lines)
            with self._lock:
                self._docs[doc_id] = {"content": content, "version": version, "path": pathname}
            out_path = self.output_dir / pathname
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(content, encoding="utf-8")
            self._bases.save(pathname, content)
            print(f"  {pathname:<45} v{version}  ({len(content)} chars)")

        print(f"\nListening for changes... (Ctrl-C to stop)\n")

        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            print("\nStopping...")
        finally:
            for doc_id in list(self._docs.keys()):
                self._ws.leave_doc(doc_id)
            self._ws.disconnect()
            print("Done.")


# ---------------------------------------------------------------------------
# Bidirectional sync mode
# ---------------------------------------------------------------------------


class OverleafSync:
    """
    Bidirectional sync: Overleaf ↔ local folder.

    - Incoming OT updates from Overleaf → applied to memory + written to disk.
    - Local file changes (detected by polling every 0.5 s) → diffed against
      the last-known Overleaf state → pushed as OT ops via applyOtUpdate.

    Concurrent edits: incoming ops are transformed past our in-flight op and
    unpushed local edits, then merged into the local file.  If an
    applyOtUpdate is rejected, we re-join the doc and 3-way merge the local
    file onto the server content.
    """

    POLL_INTERVAL = 0.5  # seconds between local file checks
    DISCOVERY_INTERVAL = 2.0  # seconds between scans for new local documents
    CREATE_RETRY_SECS = 60.0  # wait before retrying a failed document creation
    RETRY_MIN_SECS = 2.0      # first wait before a reconnect, doubled each time...
    RETRY_MAX_SECS = 300.0    # ...up to this
    STABLE_SECS = 60.0        # a connection that lasted this long resets the wait

    def _accept_path(self, pathname: str) -> bool:
        return not self.tex_only or Path(pathname).suffix == ".tex"

    def __init__(self, project_id: str, session_cookie: str, output_dir: str, tex_only: bool = False,
                 create_missing: bool = False, reload_cookie: Callable[[], str] | None = None):
        self.tex_only = tex_only
        self._reload_cookie = reload_cookie  # reads the cookie again once the session is dead
        self.create_missing = create_missing
        self.project_id = project_id
        self.session_cookie = session_cookie
        self.output_dir = Path(output_dir)
        self._bases = BaseStore(self.output_dir, project_id)

        self._lock = threading.Lock()
        # doc_id → {content, version, path}
        self._docs: dict[str, dict] = {}
        self._ws: TrackingSocketIOClient | None = None
        self._running = False
        self._ws_ready = threading.Event()
        self._ws_ready_at: float = 0.0   # monotonic time when last _ws_ready.set()
        self._watch_thread = None
        # Our socket.io publicId — used to distinguish our own op echoes from
        # genuine external ops that happen to share the same version number.
        self._public_id: str = ""
        # Set by the watch thread on an unrecoverable condition; run() exits 1.
        self._fatal: str | None = None
        # Held while the Overleaf project tree is read or changed: (re)connect
        # and new-document discovery both create docs and must not interleave.
        self._tree_lock = threading.Lock()
        self._folders: dict[str, str] = {}        # folder pathname → folder id
        self._remote_paths: set[str] = set()      # every doc pathname on Overleaf
        self._seen_new: set[str] = set()          # new local paths seen by the last scan
        self._retry_at: dict[str, float] = {}     # pathname → when to retry its creation
        self._warned: set[str] = set()            # paths already reported as unsyncable
        self._next_discovery = 0.0

    # -- incoming from Overleaf -----------------------------------------------

    def _on_ot_update(self, args: list):
        payload = args[0] if args else {}
        doc_id = payload.get("doc")
        v = payload.get("v")
        ops = payload.get("op", [])
        source = payload.get("meta", {}).get("source", "")

        with self._lock:
            if doc_id not in self._docs:
                return
            state = self._docs[doc_id]

            # Echo suppression: the server broadcasts our own ops back to us
            # (because we send dupIfSource:[]).  Detect them by the source field
            # in meta, which the server always sets to our publicId.
            #
            # The old version-number-based approach (pending_versions / v <
            # state["version"]) incorrectly suppressed *concurrent external ops*
            # that arrived with the same version number as our in-flight op.
            # That caused local state to diverge → wrong positions in the next
            # push → otUpdateError in the browser → out-of-sync modal.
            # In practice (verified live) the server strips our own echo down
            # to {"v", "doc"}: no op, no meta.  Other clients' updates always
            # carry an op, so a missing op also identifies our echo.
            #
            # This echo is also the real ack of our in-flight op (as in
            # Overleaf's own client): the applyOtUpdate callback only means
            # "queued", and other clients' ops the server applied before ours
            # can still arrive after it.
            if "op" not in payload or (self._public_id and source == self._public_id):
                inflight = state.get("inflight")
                if inflight and (v is None or v >= state["version"]):
                    del state["inflight"]
                    inflight["done"].set()
                if v is not None and v + 1 > state["version"]:
                    state["version"] = v + 1
                if not state.get("inflight"):
                    self._bases.save(state["path"], state["content"])
                return

            # state["content"] is the server doc at state["version"] with our
            # in-flight op (if any) applied; the file on disk is that plus the
            # user's not-yet-pushed edits.  Remote ops are relative to the
            # server doc, so transform them past both before applying, rather
            # than overwriting the file with the server content.
            inflight = state.get("inflight")
            base = inflight["base"] if inflight else state["content"]
            remote = wire_to_cp(base, ops)
            if inflight:
                inflight["base"] = apply_sharejs_ops(base, remote)
                inflight["ops"], remote = transform_x(inflight["ops"], remote)
            old_content = state["content"]
            state["content"] = apply_sharejs_ops(old_content, remote)
            if v is not None:
                state["version"] = v + 1

            out_path = self.output_dir / state["path"]
            out_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                local = out_path.read_text(encoding="utf-8")
            except FileNotFoundError:
                local = old_content
            if local == old_content:
                merged, note = state["content"], ""
            else:
                local_ops = compute_ot_ops(old_content, local)
                _, remote_t = transform_x(local_ops, remote)
                merged, note = apply_sharejs_ops(local, remote_t), ", merged with local edits"
            out_path.write_text(merged, encoding="utf-8")
            # An op of ours still in flight may never reach the server.
            self._bases.save(state["path"], inflight["base"] if inflight else state["content"])
            label = (state["path"], state["version"], _ops_summary(ops) + note)

        print(f"  {_ts()} overleaf→local  {label[0]}  v{label[1]}  ({label[2]})")

    # -- outgoing to Overleaf -------------------------------------------------

    def _watch_files(self):
        # We deliberately use path-based polling rather than inotify here.
        # inotify watches inodes: tools like Claude Code (and many editors)
        # delete the file and create a new one on every save, so an inode-level
        # watch silently breaks after the first write.  Polling reads each
        # tracked file by its path on every tick, which is always correct
        # regardless of how the file was written.
        #
        # Path-based polling has one blind spot: if output_dir itself is
        # renamed (e.g. `mv dir dir.bak` then a fresh checkout at `dir`),
        # editors whose cwd was inside it keep writing to the renamed copy,
        # which we never read again.  Stop the sync when that happens: going
        # on would silently drop those edits, or push the new dir's content.
        dir_ino = self._dir_inode()
        while self._running:
            if self._dir_inode() != dir_ino:
                self._fatal = (
                    f"{self.output_dir} was moved, deleted or replaced while syncing.\n"
                    f"Edits made in the old directory (e.g. by an editor whose cwd was "
                    f"inside it) were NOT pushed to Overleaf.\n"
                    f"Restart the sync, and restart editors/shells that were inside it."
                )
                self._running = False
                return
            # While the WebSocket is down, skip pushing entirely.  The
            # reconnect path in _connect_and_sync_state already detects any
            # local edits accumulated during the outage and replays them once
            # the connection is restored — no need to spam the log or block
            # here waiting for the socket to come back.
            if not self._ws_ready.is_set():
                _time.sleep(self.POLL_INTERVAL)
                continue
            # Give the connection a few seconds to settle after (re)connect
            # before sending ops.  Pushing immediately can cause the server to
            # drop the socket if it hasn't finished its own setup, which
            # triggers another reconnect and creates an infinite loop.
            SETTLE_SECS = 3.0
            age = _time.monotonic() - self._ws_ready_at
            if age < SETTLE_SECS:
                _time.sleep(SETTLE_SECS - age)
                continue
            try:
                if _time.monotonic() >= self._next_discovery:
                    self._next_discovery = _time.monotonic() + self.DISCOVERY_INTERVAL
                    self._discover_new_docs()
                for doc_id, old, new in self._collect_local_changes():
                    self._push_change(doc_id, old, new)
            except Exception as e:
                print(f"  {_ts()} [sync] poll error: {e}", flush=True)
            _time.sleep(self.POLL_INTERVAL)

    def _dir_inode(self) -> int | None:
        try:
            return self.output_dir.stat().st_ino
        except FileNotFoundError:
            return None

    def _collect_local_changes(self) -> list[tuple[str, str, str]]:
        """
        Return (doc_id, last_synced, local) for every file that differs from
        the last-known Overleaf state.  Non-BMP chars are rewritten on disk
        to what Overleaf will store (see sanitize_non_bmp) so the local file
        keeps matching Overleaf.
        """
        changed: list[tuple[str, str, str]] = []
        with self._lock:
            for doc_id, state in list(self._docs.items()):
                if state.get("inflight"):
                    continue  # push already running for this doc
                out_path = self.output_dir / state["path"]
                try:
                    fc = out_path.read_text(encoding="utf-8")
                except FileNotFoundError:
                    continue
                if fc == state["content"]:
                    continue
                sanitized = sanitize_non_bmp(fc)
                if sanitized != fc:
                    out_path.write_text(sanitized, encoding="utf-8")
                    print(
                        f"  {_ts()} [sync] {state['path']}: Overleaf cannot store chars outside "
                        f"the BMP (e.g. emoji); replaced them with U+FFFD U+FFFD locally",
                        flush=True,
                    )
                    fc = sanitized
                if fc != state["content"]:
                    changed.append((doc_id, state["content"], fc))
        return changed

    def _push_change(self, doc_id: str, old_content: str, new_content: str) -> bool:
        """
        Send old → new as ONE applyOtUpdate and wait for its echo.  Remote ops
        arriving meanwhile are transformed against it by _on_ot_update.
        """
        cp_ops = compute_ot_ops(old_content, new_content)
        if not cp_ops:
            return True
        done = threading.Event()
        err: list = [None]
        with self._lock:
            state = self._docs[doc_id]
            # Bail if a remote update already changed the baseline.
            if state["content"] != old_content or state.get("inflight"):
                return False
            ws = self._ws
            if not self._ws_ready.is_set() or ws is None or not ws.is_connected():
                self._ws_ready.clear()
                return False
            pathname = state["path"]
            v = state["version"]
            state["inflight"] = {"ops": cp_ops, "base": old_content, "done": done}
            state["content"] = new_content

        ops = ops_to_wire(old_content, cp_ops)
        print(f"  {_ts()} local→overleaf  {pathname}  ({_ops_summary(ops)})", flush=True)

        def on_ack(data):
            if data and data[0] is not None:
                err[0] = data[0]
                done.set()

        update = {"doc": doc_id, "op": ops, "v": v, "dupIfSource": []}
        try:
            ws.send_event("applyOtUpdate", [doc_id, update], callback=on_ack)
        except Exception as e:
            print(f"  [sync] send failed for {pathname}: {e}", flush=True)
            self._ws_ready.clear()
            return False

        if done.wait(timeout=10) and err[0] is None:
            return True
        if not ws.is_connected():
            # Reconnect re-joins every doc and merges the local file.
            print(f"  {_ts()} [sync] connection lost mid-push for {pathname}, will retry on reconnect", flush=True)
            self._ws_ready.clear()
            return False
        print(f"  [sync] push of {pathname} failed ({err[0] or 'no echo'}), re-syncing from Overleaf...", flush=True)
        self._resync_doc(doc_id, ws)
        return False

    def _resync_doc(self, doc_id: str, ws) -> None:
        """Re-join doc_id and merge the local file onto the server content."""
        try:
            lines, new_v = ws.join_doc(doc_id)
        except Exception as e:
            # E.g. the doc was deleted on Overleaf: a reconnect reads the
            # project tree again and merges from before the failed op.
            print(f"  {_ts()} [sync] {e}, reconnecting", flush=True)
            self._ws_ready.clear()
            ws.disconnect()
            return
        server_content = "\n".join(lines)
        with self._lock:
            state = self._docs[doc_id]
            inflight = state.pop("inflight", None)
            # Merge from before the failed op, so it is re-pushed if the
            # server lacks it.
            base = inflight["base"] if inflight else state["content"]
            out_path = self.output_dir / state["path"]
            try:
                local = out_path.read_text(encoding="utf-8")
            except FileNotFoundError:
                local = state["content"]
            state["content"] = server_content
            state["version"] = new_v
            out_path.write_text(merge3(base, local, server_content), encoding="utf-8")
            self._bases.save(state["path"], server_content)
        print(f"  [sync] re-synced to server v{new_v}, local edits kept", flush=True)

    @staticmethod
    def _is_editor_scratch(name: str) -> bool:
        """Editor backups, autosaves, locks and swap files: never documents."""
        return (
            name.endswith("~")
            or (name.startswith("#") and name.endswith("#"))
            or name.startswith(".#")
            or Path(name).suffix in {".swp", ".swo", ".swx"}
        )

    def _local_text_paths(self, skip: set[str] = frozenset(), any_type: bool = False) -> list[Path]:
        """
        Local UTF-8 documents, except the pathnames in `skip`, `.git`, our own
        records, editor scratch files, build outputs and git-ignored files.
        `any_type` includes those --tex-only leaves out.  Binary assets have a
        separate upload API.
        """
        rel: dict[str, Path] = {}
        for dirpath, dirnames, filenames in os.walk(self.output_dir):
            dirnames[:] = [d for d in dirnames if d not in (".git", STATE_DIR)]
            for name in filenames:
                path = Path(dirpath) / name
                pathname = path.relative_to(self.output_dir).as_posix()
                if (pathname in skip or self._is_editor_scratch(name)
                        or not (any_type or self._accept_path(name)) or not path.is_file()):
                    continue
                try:
                    path.read_text(encoding="utf-8")
                except (UnicodeDecodeError, OSError):
                    continue
                rel[pathname] = path
        excluded = excluded_paths(self.output_dir, list(rel))
        return [p for r, p in rel.items() if r not in excluded]

    def _pathname(self, path: Path) -> str:
        """The Overleaf pathname of a local file, following symlinks."""
        try:
            return path.resolve().relative_to(self.output_dir.resolve()).as_posix()
        except ValueError:
            raise ValueError(f"local file is outside the output directory: {path}") from None

    def _warn_once(self, key: str, message: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            print(f"  {_ts()} [sync] {message}", flush=True)

    def _create_remote_doc(self, ws, pathname: str) -> str:
        """Create pathname's missing folders and its empty doc on Overleaf; return the doc id."""
        parts = pathname.split("/")
        for depth in range(1, len(parts)):
            folder_path = "/".join(parts[:depth])
            if folder_path not in self._folders:
                parent = self._folders["/".join(parts[:depth - 1])]
                self._folders[folder_path] = ws.create_folder(parent, parts[depth - 1])["_id"]
        doc = ws.create_doc(self._folders["/".join(parts[:-1])], parts[-1])
        self._remote_paths.add(pathname)
        # The empty doc is the base: if the connection drops before the first
        # push, the local content is an edit to push, not an unknown file.
        self._bases.save(pathname, "")
        print(f"  {_ts()} created overleaf doc  {pathname}", flush=True)
        return doc["_id"]

    def _ensure_remote_docs(self, ws, project_data: dict, strict: bool) -> dict[str, str]:
        """
        Create new local text files in Overleaf before joining docs and
        return {doc_id: pathname} for the whole project.  With `strict`
        (startup), a file that cannot be created stops the sync; otherwise
        (reconnect) it is reported and left out.

        Unless create_missing is set, a file is not new, and is left alone, if
        it was synced before (deleted or renamed on Overleaf since) or if the
        folder has no sync record at all (it may be a leftover of an old copy).
        """
        self._folders = collect_folders_from_project(project_data)
        docs = collect_docs_from_project(project_data)
        self._remote_paths = set(docs.values())
        for pathname in self._bases.paths() - self._remote_paths:
            if not (self.output_dir / pathname).exists():
                self._bases.forget(pathname)
        if not self._bases.initialized and not self.create_missing:
            for path in self._local_text_paths(skip=self._remote_paths, any_type=True):
                try:
                    self._bases.save(self._pathname(path), None)
                except ValueError:
                    pass  # escapes the output folder: reported below
        for path in sorted(self._local_text_paths()):
            try:
                pathname = self._pathname(path)
                if pathname in self._remote_paths:
                    continue
                if pathname in self._bases and not self.create_missing:
                    why = ("is not on Overleaf and this folder has no record of an earlier sync"
                           if self._bases.get(pathname) is None else
                           "was deleted or renamed on Overleaf")
                    self._warn_once(f"held {pathname}", f"⚠ {pathname} {why}: kept locally, NOT synced "
                                    f"(restart with --create-missing to create such files on Overleaf)")
                else:
                    docs[self._create_remote_doc(ws, pathname)] = pathname
            except Exception as e:
                if strict:
                    raise
                self._warn_once(str(path), f"{path} is not synced: {e}")
        return docs

    def _discover_new_docs(self) -> list[str]:
        """
        Create on Overleaf, join and start syncing the local text files that
        appeared since connecting; return their pathnames.  A file is created
        only once a second scan still finds it, so an editor's short-lived
        temporary file never reaches Overleaf.  The doc starts empty: the
        poll loop then pushes the file's content like any local edit.
        """
        created: list[str] = []
        with self._tree_lock:
            ws = self._ws
            if ws is None or not self._ws_ready.is_set():
                return created
            with self._lock:
                known = self._remote_paths | {s["path"] for s in self._docs.values()}
            if not self.create_missing:
                known |= self._bases.paths()  # held back by _ensure_remote_docs
            now = _time.monotonic()
            seen: set[str] = set()
            for path in sorted(self._local_text_paths(skip=known)):
                try:
                    pathname = self._pathname(path)
                except ValueError as e:
                    self._warn_once(str(path), f"{e}: not synced")
                    continue
                if pathname in known:
                    continue
                seen.add(pathname)
                if pathname not in self._seen_new or self._retry_at.get(pathname, 0.0) > now:
                    continue
                try:
                    doc_id = self._create_remote_doc(ws, pathname)
                except Exception as e:
                    self._retry_at[pathname] = now + self.CREATE_RETRY_SECS
                    print(f"  {_ts()} [sync] could not create {pathname} on Overleaf ({e}), "
                          f"retrying in {self.CREATE_RETRY_SECS:.0f}s", flush=True)
                    continue
                self._retry_at.pop(pathname, None)
                known.add(pathname)
                try:
                    lines, version = ws.join_doc(doc_id)
                except Exception as e:
                    print(f"  {_ts()} [sync] {e}, reconnecting", flush=True)
                    ws.disconnect()
                if not ws.is_connected():
                    break  # the reconnect joins it from the refreshed project tree
                with self._lock:
                    self._docs[doc_id] = {"content": "\n".join(lines), "version": version, "path": pathname}
                created.append(pathname)
            self._seen_new = seen
        return created

    def _disconnect_ws(self):
        self._ws_ready.clear()
        ws = self._ws
        self._ws = None
        if ws is None:
            return
        try:
            for doc_id in list(self._docs.keys()):
                ws.leave_doc(doc_id)
        except Exception:
            pass
        try:
            ws.disconnect()
        except Exception:
            pass

    def _connect_and_sync_state(self, initial: bool):
        with self._tree_lock:
            self._connect_and_sync_state_locked(initial)

    def _connect_and_sync_state_locked(self, initial: bool):
        sys.path.insert(0, str(Path(__file__).parent))
        from overleaf_cli import OverleafSession

        session = OverleafSession(self.session_cookie)
        try:
            session.get_project_bootstrap(self.project_id)
        except Exception as e:
            if getattr(getattr(e, "response", None), "status_code", None) not in (401, 403):
                raise
            if not session_is_dead(session.session):
                raise  # e.g. no longer a member of the project
            raise SessionExpired("the Overleaf session is expired or was ended") from e

        ws = TrackingSocketIOClient(session, self.project_id)
        ws.on("otUpdateApplied", self._on_ot_update)
        ws.connect()
        ws.run_forever()
        project_data = ws.join_project()
        self._public_id = project_data.pop("_public_id", None) or ""
        docs = collect_docs_from_project(project_data)
        if not docs:
            raise RuntimeError("no documents found in project")

        self.output_dir.mkdir(parents=True, exist_ok=True)
        docs = self._ensure_remote_docs(ws, project_data, strict=initial)
        excluded = excluded_paths(self.output_dir, list(docs.values()))

        with self._lock:
            for doc_id in self._docs.keys() - docs.keys():
                del self._docs[doc_id]  # deleted on Overleaf

        for doc_id, pathname in sorted(docs.items(), key=lambda x: x[1]):
            if not self._accept_path(pathname) or pathname in excluded:
                continue
            lines, version = ws.join_doc(doc_id)
            server_content = "\n".join(lines)
            out_path = self.output_dir / pathname
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock:
                # The last content both sides had: in memory on a reconnect,
                # on disk when the process just started, None if unknown.
                old_state = self._docs.get(doc_id)
                if old_state is None or old_state["path"] != pathname:
                    base = self._bases.get(pathname)
                elif old_state.get("inflight"):
                    # An unacked op may not have reached the server: merge from
                    # before it so it is re-pushed rather than silently dropped.
                    base = old_state["inflight"]["base"]
                else:
                    base = old_state["content"]
                # In-memory state = server content, so the poll loop diffs
                # (server → merged local file) and pushes only local edits.
                self._docs[doc_id] = {
                    "content": server_content,
                    "version": version,
                    "path": pathname,
                }
                # Same lock as the state above: a coauthor's op must not land between
                # the two, or the file would miss it and the next push revert it.
                local = out_path.read_text(encoding="utf-8") if out_path.exists() else None
                if local is None or local == server_content:
                    merged, note = server_content, ""
                elif base is None:
                    # Stale file or offline edits?  Nothing tells: pushing could
                    # revert coauthors' work, so Overleaf wins and nothing is lost.
                    copy = self._bases.set_aside(pathname, local)
                    merged = server_content
                    note = (f"⚠ {pathname} differed from Overleaf, with no record of an earlier sync: "
                            f"replaced by Overleaf's v{version}, local version saved as {copy} "
                            f"(to push it, copy it back while the sync runs)")
                elif local == base:
                    merged, note = server_content, f"stale local {pathname} → updated to v{version}"
                else:
                    merged = merge3(base, local, server_content)
                    note = f"local edits of {pathname} kept, merged with v{version}"
                if merged != local:
                    out_path.write_text(merged, encoding="utf-8")
                self._bases.save(pathname, server_content)
            if note:
                print(f"  {_ts()} [sync] {note}", flush=True)
            elif initial:
                print(f"  {pathname:<45} v{version}  ({len(server_content)} chars)")

        self._bases.mark_initialized()
        self._ws = ws
        self._ws_ready_at = _time.monotonic()
        self._ws_ready.set()

    # -- startup --------------------------------------------------------------

    def _connect_with_fresh_cookie(self, initial: bool) -> None:
        """Connect; if the session is dead, once more with the cookie read again, if it changed."""
        try:
            self._connect_and_sync_state(initial)
        except SessionExpired:
            try:
                cookie = self._reload_cookie() if self._reload_cookie else self.session_cookie
            except SystemExit:  # load_overleaf_cookie found none
                cookie = self.session_cookie
            if cookie == self.session_cookie:
                raise
            print(f"  {_ts()} [sync] session ended, using the new cookie", flush=True)
            self.session_cookie = cookie
            self._connect_and_sync_state(initial)

    def _retry_wait(self, error: Exception | None, backoff: float) -> float:
        """Seconds before the next attempt: `backoff`, or longer if the server says so."""
        headers = getattr(getattr(error, "response", None), "headers", None) or {}
        try:
            return max(backoff, min(float(headers.get("Retry-After", 0)), 3600.0))
        except ValueError:  # an HTTP date
            return backoff

    def _reconnect(self, backoff: float) -> float:
        """Reconnect, waiting longer after each failure; return the wait to start from next time."""
        print(f"  {_ts()} [sync] disconnected, reconnecting in {backoff:.0f}s...", flush=True)
        wait = backoff
        while self._running:
            _time.sleep(wait)
            backoff = min(backoff * 2, self.RETRY_MAX_SECS)
            self._disconnect_ws()
            try:
                self._connect_with_fresh_cookie(initial=False)
                print(f"  {_ts()} [sync] reconnected", flush=True)
                break
            except SessionExpired:
                raise
            except Exception as e:
                wait = self._retry_wait(e, backoff)
                print(f"  {_ts()} [sync] reconnect failed: {e} — retrying in {wait:.0f}s", flush=True)
        return backoff

    def run(self):
        self._running = True
        try:
            self._connect_with_fresh_cookie(initial=True)
        except SessionExpired as e:
            print(f"Error: {e}; log in to overleaf.com again and renew the cookie", file=sys.stderr, flush=True)
            sys.exit(EXIT_AUTH)
        except Exception as e:
            print(f"Error: initial sync failed: {e}")
            sys.exit(1)

        print(f"\nBidirectional sync active... (Ctrl-C to stop)\n")
        self._watch_thread = threading.Thread(target=self._watch_files, daemon=True)
        self._watch_thread.start()

        expired: SessionExpired | None = None
        try:
            backoff = self.RETRY_MIN_SECS
            while self._running:
                _time.sleep(1)
                ws = self._ws
                if ws is not None and ws.is_connected():
                    if _time.monotonic() - self._ws_ready_at >= self.STABLE_SECS:
                        backoff = self.RETRY_MIN_SECS
                    continue
                backoff = self._reconnect(backoff)
        except SessionExpired as e:
            expired = e
        except KeyboardInterrupt:
            print("\nStopping...")
        finally:
            self._running = False
            self._disconnect_ws()
            print("Done.")
        if expired:
            print(f"\nError: {expired}; local edits are kept and pushed at the next start.\n"
                  f"Log in to overleaf.com again and renew the cookie.", file=sys.stderr, flush=True)
            sys.exit(EXIT_AUTH)
        if self._fatal:
            print(f"\nError: {self._fatal}", file=sys.stderr, flush=True)
            sys.exit(1)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Live sync between an Overleaf project and a local folder",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            examples:
              # bidirectional sync, project id from the Overleaf git remote
              python3 overleaf_sync.py

              # bidirectional sync into ./paper
              python3 overleaf_sync.py 69a0589216d96e98bc76b8c6 --output-dir paper

              # read-only mirror: Overleaf → local
              python3 overleaf_sync.py 69a0589216d96e98bc76b8c6 --listen
        """),
    )
    parser.add_argument("project_id", nargs="?", default=None,
                        help="Overleaf project ID (from the URL); auto-detected from git remote if omitted)")
    parser.add_argument("--cookie", default=None,
                        help="overleaf_session2 cookie value (overrides Firefox/default lookup)")
    parser.add_argument("--firefox-profile", default=None,
                        help="Firefox profile directory to read cookies.sqlite from")
    parser.add_argument("--cookie-db", default=None,
                        help="Path to a specific Firefox cookies.sqlite database")
    parser.add_argument("--tex-only", action="store_true",
                        help="Sync only files with the .tex extension (both directions)")
    parser.add_argument("--create-missing", action="store_true",
                        help="Create on Overleaf every local text file missing there, including files "
                             "deleted there and files of a folder synced for the first time")
    parser.add_argument("--listen", action="store_true",
                        help="Passive mode: Overleaf → local folder, read-only")
    parser.add_argument("--output-dir", default=None,
                        help="Local folder (default: ./<project_id>)")

    args = parser.parse_args()

    if args.project_id is None:
        import re as _re
        import subprocess as _sp
        try:
            remotes_out = _sp.check_output(
                ["git", "remote", "-v"], stderr=_sp.PIPE, text=True
            )
        except Exception as exc:
            parser.error(f"No project_id given and 'git remote -v' failed: {exc}")
        m = _re.search(r"overleaf\.com/([a-f0-9]{24})", remotes_out)
        if not m:
            parser.error(
                f"No project_id given and no Overleaf remote found.\n"
                f"git remotes:\n{remotes_out.strip() or '  (none)'}\n"
                f"Add one with: git remote add origin https://git.overleaf.com/<project_id>"
            )
        args.project_id = m.group(1)
        remote_url = _re.search(r"\S+overleaf\S+", remotes_out).group(0)  # type: ignore[union-attr]
        print(f"[auto] project_id={args.project_id} (from git remote {remote_url})", flush=True)

    if args.output_dir is None:
        args.output_dir = os.path.join(os.getcwd(), args.project_id)

    def load_cookie() -> str:
        return load_overleaf_cookie(
            explicit_cookie=args.cookie,
            firefox_profile=args.firefox_profile,
            cookie_db=args.cookie_db,
        )

    session_cookie = load_cookie()

    if args.listen:
        OverleafListener(
            project_id=args.project_id,
            session_cookie=session_cookie,
            output_dir=args.output_dir,
            tex_only=args.tex_only,
        ).run()
    else:
        OverleafSync(
            project_id=args.project_id,
            session_cookie=session_cookie,
            output_dir=args.output_dir,
            tex_only=args.tex_only,
            create_missing=args.create_missing,
            reload_cookie=load_cookie,
        ).run()


if __name__ == "__main__":
    main()
