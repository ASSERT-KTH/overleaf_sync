#!/usr/bin/env python3
"""
overleaf_remote.py — Give a git repository a private backup remote on Overleaf
=============================================================================

USAGE
-----
  overleaf_remote.py create [REPO] [--name NAME] [--remote overleaf] [--no-push] [--json]
  overleaf_remote.py push   [REPO] [--remote overleaf] [--json]
  overleaf_remote.py info   [REPO] [--remote overleaf] [--json]
  overleaf_remote.py keepalive [--json]
  overleaf_remote.py set-cookie [--json]        (the cookie on stdin)

  create  makes a new private Overleaf project (named after the repository
          folder unless --name), adds it as git remote `overleaf`
          (https://git.overleaf.com/<project_id>), sets up git credentials
          for git.overleaf.com on this host, then runs `push`.
          If the remote already exists, no project is made: it only pushes.
  push    backs up every local branch: pushes to Overleaf's only branch
          (main) a commit whose tree is the current HEAD's and whose
          parents are the previous Overleaf tip and every local branch tip.
          Local branches and history are never rewritten. Silent when
          everything is already backed up.
  info    prints the remote's project id, web and git URLs.
  keepalive  makes one request with the cookie file's session, which
          Overleaf then keeps 5 more days, and saves the cookie if Overleaf
          rotated it. Run it from a scheduler more often than every 5 days;
          silent unless the cookie was rotated; exit 4 once it has expired.
          It cannot revive a session that was ended (logout, "clear
          sessions", password change): use overleaf_keepalive.sh to be told.
  set-cookie  checks the overleaf_session2 value read on stdin and, if
          Overleaf accepts it, writes it to the cookie file. Give each host
          a session of its own: a copy of the browser's cookie dies when
          that browser logs out. Log in in a private window, copy the
          cookie, then close the window without logging out.

  A plain `git push overleaf` is refused by Overleaf (it always seeds a
  project with its own root commit and forbids force pushes): use `push`.
  `git clone https://git.overleaf.com/<project_id>` gives the backup back;
  every branch is reachable from main's parents, listed in the commit
  message.

EXIT CODES
----------
  0 ok, 1 error, 2 usage, 3 Overleaf has edits not in the local
  repository (merge `overleaf/main` first), 4 the Overleaf session cookie
  is missing or expired.

AUTH
----
  Overleaf API: the overleaf_session2 cookie, from the first of $OVERLEAF_COOKIE,
  $OVERLEAF_COOKIE_FILE or ~/.config/overleaf/cookie, Firefox cookies.sqlite.
  Git: any credential helper already configured for https://git.overleaf.com;
  else `create` mints an Overleaf git token and stores it with
  `git credential-store --file ~/.config/overleaf/git-credentials`.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
from pathlib import Path

GIT_HOST = "https://git.overleaf.com"
WEB = "https://www.overleaf.com"
CRED_FILE = Path.home() / ".config" / "overleaf" / "git-credentials"
SEED_KEY = "overleafSeed"  # remote.<name>.overleafSeed: Overleaf's root commit

EXIT_ERROR, EXIT_USAGE, EXIT_DIVERGED, EXIT_AUTH = 1, 2, 3, 4


class Fail(Exception):
    def __init__(self, msg: str, code: int = EXIT_ERROR):
        super().__init__(msg)
        self.code = code


# ---------------------------------------------------------------------------
# git
# ---------------------------------------------------------------------------

def run_git(repo: Path, *args: str, input: str | None = None) -> subprocess.CompletedProcess:
    """git in repo, never prompting for credentials."""
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          input=input, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"), check=False)


def git(repo: Path, *args: str, check: bool = True, input: str | None = None) -> str:
    p = run_git(repo, *args, input=input)
    if check and p.returncode:
        raise Fail(f"git {' '.join(args)} failed:\n{p.stderr.strip()}")
    return p.stdout.strip()


def git_ok(repo: Path, *args: str) -> bool:
    return run_git(repo, *args).returncode == 0


def repo_root(path: str) -> Path:
    p = run_git(Path(path), "rev-parse", "--show-toplevel")
    if p.returncode:
        raise Fail(f"{path} is not in a git repository", EXIT_USAGE)
    return Path(p.stdout.strip())


def project_id_of(url: str) -> str | None:
    m = re.fullmatch(r"https://(?:[^@/]*@)?git\.overleaf\.com/([0-9a-f]{24})/?", url)
    return m.group(1) if m else None


def remote_url(repo: Path, remote: str) -> str | None:
    return git(repo, "config", "--get", f"remote.{remote}.url", check=False) or None


def info(repo: Path, remote: str) -> dict:
    url = remote_url(repo, remote)
    if url is None:
        raise Fail(f"no remote '{remote}' in {repo}; run: overleaf_remote.py create {repo}",
                   EXIT_USAGE)
    pid = project_id_of(url)
    return {
        "repo": str(repo),
        "remote": remote,
        "project_id": pid,
        "web_url": f"{WEB}/project/{pid}" if pid else None,
        "git_url": url,
        "backup_command": f"{Path(__file__).resolve()} push {repo}",
    }


# ---------------------------------------------------------------------------
# Overleaf web API (needs the session cookie)
# ---------------------------------------------------------------------------

def cookie_path() -> Path:
    """The cookie file overleaf_sync.read_cookie_file reads, symlinks resolved."""
    from overleaf_sync import COOKIE_FILE

    return Path(os.environ.get("OVERLEAF_COOKIE_FILE") or COOKIE_FILE).expanduser().resolve()


def save_cookie(value: str) -> None:
    """Atomically replace the cookie in its file, keeping an `overleaf_session2=` prefix if any."""
    path = cookie_path()
    old = path.read_text() if path.exists() else ""
    text = (re.sub(r"(overleaf_session2=)[^;\s]+", lambda m: m.group(1) + value, old)
            if "overleaf_session2=" in old else value + "\n")
    tmp = path.with_name(path.name + ".tmp")
    tmp.touch(mode=0o600)
    tmp.chmod(0o600)
    tmp.write_text(text)
    tmp.replace(path)


class Overleaf:
    def __init__(self) -> None:
        import requests

        from overleaf_sync import read_cookie_file

        from_file = False
        cookie = os.environ.get("OVERLEAF_COOKIE")
        if not cookie:
            cookie = read_cookie_file()
            from_file = bool(cookie)
        if not cookie:
            from overleaf_sync import load_overleaf_cookie  # Firefox; exits if none
            try:
                cookie = load_overleaf_cookie()
            except SystemExit:
                raise Fail("no Overleaf session cookie: put overleaf_session2 in "
                           "~/.config/overleaf/cookie", EXIT_AUTH) from None
        self.http = requests.Session()
        self.http.cookies.set("overleaf_session2", cookie, domain="www.overleaf.com")
        self.http.headers.update({"Origin": WEB, "Referer": WEB + "/project",
                                  "Accept": "application/json"})
        try:
            # also extends the session: Overleaf's cookie is rolling (5 days from the last request)
            r = self.http.get(WEB + "/project", allow_redirects=False, timeout=30)
        except requests.RequestException as e:
            raise Fail(f"cannot reach Overleaf: {e}") from None
        m = re.search(r'name="ol-csrfToken"[^>]+content="([^"]*)"', r.text)
        if r.status_code != 200 or not m:
            raise Fail("Overleaf session cookie expired or invalid (GET /project → "
                       f"{r.status_code}); refresh overleaf_session2 in "
                       "~/.config/overleaf/cookie", EXIT_AUTH)
        self.http.headers["X-Csrf-Token"] = html.unescape(m.group(1))
        self.cookie_saved = False
        fresh = r.cookies.get("overleaf_session2")
        if from_file and fresh and fresh != cookie:
            save_cookie(fresh)
            self.cookie_saved = True

    def _post(self, path: str, **kw) -> dict:
        r = self.http.post(WEB + path, timeout=60, **kw)
        if not r.ok:
            raise Fail(f"POST {path} → {r.status_code}: {r.text[:300]}")
        return r.json()

    def new_project(self, name: str) -> str:
        return self._post("/project/new", json={"projectName": name, "template": "none"})["project_id"]

    def new_git_token(self) -> str:
        return self._post("/oauth/personal-access-tokens")["accessToken"]


# ---------------------------------------------------------------------------
# git credentials for git.overleaf.com
# ---------------------------------------------------------------------------

def has_credential_helper(repo: Path) -> bool:
    return bool(git(repo, "config", "--get-urlmatch", "credential.helper", GIT_HOST + "/",
                    check=False))


def ensure_git_auth(repo: Path, project_id: str, api: Overleaf | None) -> None:
    """Make `git ls-remote` on the project work without a prompt, minting a token if needed."""
    url = f"{GIT_HOST}/{project_id}"
    p = run_git(repo, "ls-remote", url)
    if p.returncode == 0:
        return
    if not re.search(r"Authentication failed|could not read Username|terminal prompts disabled"
                     r"|\b40[13]\b", p.stderr):
        raise Fail(f"git ls-remote {url} failed:\n{p.stderr.strip()}")
    if api is None:
        raise Fail(f"git cannot authenticate to {GIT_HOST}; run `create` once on this host "
                   "to store a token")
    if not has_credential_helper(repo):
        CRED_FILE.parent.mkdir(parents=True, exist_ok=True)
        git(repo, "config", "--global", f"credential.{GIT_HOST}.helper",
            f"store --file {CRED_FILE}")
    token = api.new_git_token()
    git(repo, "credential", "approve",
        input=f"protocol=https\nhost=git.overleaf.com\nusername=git\npassword={token}\n\n")
    if CRED_FILE.exists():
        CRED_FILE.chmod(0o600)
    if not git_ok(repo, "ls-remote", url):
        raise Fail(f"git still cannot authenticate to {url} after storing a new token")


# ---------------------------------------------------------------------------
# backup push
# ---------------------------------------------------------------------------

def local_branches(repo: Path) -> list[tuple[str, str]]:
    out = git(repo, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads")
    return [tuple(line.split(" ", 1)) for line in out.splitlines() if line]  # type: ignore[misc]


def is_ancestor(repo: Path, a: str, b: str) -> bool:
    return git_ok(repo, "merge-base", "--is-ancestor", a, b)


def ours(repo: Path, tip: str, seed: str | None) -> bool:
    """True if Overleaf's tip holds nothing the local repository lacks."""
    if tip == seed:
        return True
    parents = git(repo, "rev-list", "--parents", "-n1", tip).split()[1:]
    # a backup commit: its tree is that of its 2nd parent, a local commit
    return (len(parents) >= 2
            and git(repo, "rev-parse", f"{tip}^{{tree}}") == git(repo, "rev-parse", f"{parents[1]}^{{tree}}"))


def push(repo: Path, remote: str) -> dict:
    url = remote_url(repo, remote)
    if url is None:
        raise Fail(f"no remote '{remote}' in {repo}; run: overleaf_remote.py create {repo}",
                   EXIT_USAGE)
    if not git_ok(repo, "rev-parse", "--verify", "-q", "HEAD"):
        raise Fail(f"{repo} has no commit to back up", EXIT_USAGE)
    git(repo, "fetch", "-q", remote, "+refs/heads/main:refs/remotes/" + remote + "/main")
    tip = git(repo, "rev-parse", f"refs/remotes/{remote}/main")
    seed = git(repo, "config", "--get", f"remote.{remote}.{SEED_KEY}", check=False) or None
    head = git(repo, "rev-parse", "HEAD")
    branches = local_branches(repo)
    heads = list(dict.fromkeys([head] + [sha for _, sha in branches]))

    if all(is_ancestor(repo, h, tip) for h in heads) and (
            git(repo, "rev-parse", f"{tip}^{{tree}}") == git(repo, "rev-parse", "HEAD^{tree}")):
        return {"pushed": False, "tip": tip}
    if not is_ancestor(repo, tip, head) and not ours(repo, tip, seed):
        raise Fail(f"Overleaf has edits not in {repo}: run `git merge {remote}/main`, "
                   "then push again", EXIT_DIVERGED)

    if is_ancestor(repo, tip, head) and len(heads) == 1:
        commit = head  # plain fast-forward
    else:
        parents = [tip] + [h for h in heads if not is_ancestor(repo, h, tip)]
        if head not in parents:
            parents.insert(1, head)
        msg = "Backup of " + os.path.basename(repo) + "\n\n" + "\n".join(
            f"{sha} {name}" for name, sha in branches) + f"\n{head} HEAD\n"
        args = ["commit-tree", "HEAD^{tree}"]
        for p in parents:
            args += ["-p", p]
        commit = git(repo, *args, "-m", msg)
    p = run_git(repo, "push", "-q", remote, f"{commit}:refs/heads/main")
    if p.returncode:
        raise Fail(f"push to Overleaf rejected:\n{p.stderr.strip()}")
    git(repo, "update-ref", f"refs/remotes/{remote}/main", commit)
    return {"pushed": True, "tip": commit, "branches": [n for n, _ in branches]}


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def cmd_create(a: argparse.Namespace) -> tuple[dict, bool]:
    repo = repo_root(a.repo)
    url = remote_url(repo, a.remote)
    created = False
    if url is None:
        api = Overleaf()
        pid = api.new_project(a.name or repo.name)
        created = True
        ensure_git_auth(repo, pid, api)
        url = f"{GIT_HOST}/{pid}"
        git(repo, "remote", "add", a.remote, url)
        seed = git(repo, "ls-remote", url, "refs/heads/main").split()[0]
        git(repo, "config", f"remote.{a.remote}.{SEED_KEY}", seed)
    elif project_id_of(url) is None:
        raise Fail(f"remote '{a.remote}' exists and is not an Overleaf project: {url}", EXIT_USAGE)
    else:
        pid = project_id_of(url)
        assert pid
        if not git_ok(repo, "ls-remote", url):
            ensure_git_auth(repo, pid, Overleaf())
    out = info(repo, a.remote) | {"created": created}
    if not a.no_push:
        out |= push(repo, a.remote)
    return out, True


def cmd_push(a: argparse.Namespace) -> tuple[dict, bool]:
    out = push(repo_root(a.repo), a.remote)
    return out, out["pushed"]


def cmd_keepalive(a: argparse.Namespace) -> tuple[dict, bool]:
    from overleaf_sync import read_cookie_file

    if not read_cookie_file():
        raise Fail(f"no cookie file {cookie_path()}", EXIT_AUTH)
    os.environ.pop("OVERLEAF_COOKIE", None)  # keep alive the file's session, not another
    api = Overleaf()
    return {"cookie_file": str(cookie_path()), "rotated": True}, api.cookie_saved


def cmd_set_cookie(a: argparse.Namespace) -> tuple[dict, bool]:
    if sys.stdin.isatty():
        import getpass
        text = getpass.getpass("overleaf_session2: ")
    else:
        text = sys.stdin.read()
    value = re.sub(r"^overleaf_session2=", "", text.strip()).split(";")[0].strip()
    if not value or re.search(r"\s", value):
        raise Fail("expected the value of the overleaf_session2 cookie on stdin", EXIT_USAGE)
    os.environ["OVERLEAF_COOKIE"] = value
    try:
        Overleaf()  # exits 4 if refused: the current cookie file is then left alone
    finally:
        del os.environ["OVERLEAF_COOKIE"]
    cookie_path().parent.mkdir(parents=True, exist_ok=True)
    save_cookie(value)
    return {"cookie_file": str(cookie_path())}, True


def cmd_info(a: argparse.Namespace) -> tuple[dict, bool]:
    return info(repo_root(a.repo), a.remote), True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn, hlp in [("create", cmd_create, "new Overleaf project as backup remote, then push"),
                          ("push", cmd_push, "back up every local branch to the Overleaf remote"),
                          ("info", cmd_info, "print the Overleaf remote's ids and URLs"),
                          ("keepalive", cmd_keepalive, "extend the cookie file's Overleaf session"),
                          ("set-cookie", cmd_set_cookie, "check the cookie on stdin and store it")]:
        p = sub.add_parser(name, help=hlp)
        p.set_defaults(fn=fn)
        if name not in ("keepalive", "set-cookie"):
            p.add_argument("repo", nargs="?", default=".", help="repository (default: .)")
            p.add_argument("--remote", default="overleaf", help="git remote name (default: overleaf)")
        p.add_argument("--json", action="store_true", help="JSON output")
        if name == "create":
            p.add_argument("--name", help="Overleaf project name (default: repository folder name)")
            p.add_argument("--no-push", action="store_true", help="only create and configure")
    a = ap.parse_args(argv)
    try:
        out, say = a.fn(a)
    except Fail as e:
        if a.json:
            print(json.dumps({"error": str(e), "exit": e.code}))
        else:
            print(f"error: {e}", file=sys.stderr)
        return e.code
    if say:
        if a.json:
            print(json.dumps(out, indent=2))
        else:
            for k, v in out.items():
                if v is not None:
                    print(f"{k}: {', '.join(v) if isinstance(v, list) else v}")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.exit(main())
