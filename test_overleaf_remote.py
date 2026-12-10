"""overleaf_remote.py push against a local bare repo standing in for Overleaf's git bridge."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import overleaf_remote as orr


def sh(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def commit(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text)
    sh(repo, "add", name)
    sh(repo, "commit", "-qm", f"edit {name}")
    return sh(repo, "rev-parse", "HEAD")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig")}.items():
        monkeypatch.setenv(k, v)
    # Overleaf: seeded with its own root commit, force pushes refused
    seed_wc = tmp_path / "seed"
    sh(tmp_path, "init", "-q", "-b", "main", str(seed_wc))
    commit(seed_wc, "main.tex", "\\documentclass{article}\n")
    bare = tmp_path / "overleaf.git"
    sh(tmp_path, "clone", "-q", "--bare", str(seed_wc), str(bare))
    sh(bare, "config", "receive.denyNonFastForwards", "true")
    repo = tmp_path / "repo"
    sh(tmp_path, "init", "-q", "-b", "main", str(repo))
    commit(repo, "a.txt", "1\n")
    sh(repo, "remote", "add", "overleaf", str(bare))
    sh(repo, "config", f"remote.overleaf.{orr.SEED_KEY}", sh(bare, "rev-parse", "main"))
    return repo, bare, tmp_path


def clone_files(bare: Path, dest: Path) -> dict[str, str]:
    subprocess.run(["git", "clone", "-q", str(bare), str(dest)], check=True)
    return {p.name: p.read_text() for p in dest.iterdir() if p.is_file()}


def test_first_push_keeps_history_and_local_branch(setup):
    repo, bare, tmp = setup
    head = sh(repo, "rev-parse", "HEAD")
    out = orr.push(repo, "overleaf")
    assert out["pushed"]
    assert sh(repo, "rev-parse", "HEAD") == head  # local branch untouched
    assert sh(bare, "merge-base", "--is-ancestor", head, "main") == ""
    assert clone_files(bare, tmp / "c") == {"a.txt": "1\n"}  # seed main.tex replaced


def test_noop_is_silent(setup, capsys):
    repo, _, _ = setup
    orr.push(repo, "overleaf")
    assert orr.push(repo, "overleaf")["pushed"] is False
    assert orr.main(["push", str(repo)]) == 0
    assert capsys.readouterr().out == ""


def test_second_push_and_all_branches(setup):
    repo, bare, tmp = setup
    orr.push(repo, "overleaf")
    sh(repo, "checkout", "-qb", "feature")
    feat = commit(repo, "f.txt", "feature\n")
    sh(repo, "checkout", "-q", "main")
    head = commit(repo, "a.txt", "2\n")
    assert orr.push(repo, "overleaf")["pushed"]
    for sha in (feat, head):
        assert subprocess.run(["git", "-C", str(bare), "merge-base", "--is-ancestor", sha, "main"]).returncode == 0
    assert clone_files(bare, tmp / "c") == {"a.txt": "2\n"}  # tree is HEAD's
    msg = sh(bare, "log", "-1", "--format=%B", "main")
    assert f"{feat} feature" in msg


def test_overleaf_side_edit_is_never_overwritten(setup):
    repo, bare, tmp = setup
    orr.push(repo, "overleaf")
    wc = tmp / "coauthor"
    subprocess.run(["git", "clone", "-q", str(bare), str(wc)], check=True)
    commit(wc, "a.txt", "coauthor\n")
    sh(wc, "push", "-q", "origin", "main")
    commit(repo, "b.txt", "local\n")
    with pytest.raises(orr.Fail) as e:
        orr.push(repo, "overleaf")
    assert e.value.code == orr.EXIT_DIVERGED
    sh(repo, "merge", "-q", "--no-edit", "overleaf/main")  # what the error tells to do
    assert orr.push(repo, "overleaf")["pushed"]
    assert clone_files(bare, tmp / "c2") == {"a.txt": "coauthor\n", "b.txt": "local\n"}


def test_unseeded_foreign_tip_is_refused(setup):
    repo, _, _ = setup
    sh(repo, "config", "--unset", f"remote.overleaf.{orr.SEED_KEY}")
    with pytest.raises(orr.Fail) as e:
        orr.push(repo, "overleaf")
    assert e.value.code == orr.EXIT_DIVERGED


def test_project_id_parsing():
    pid = "6b1aa47faaf45c91e463deb4"
    assert orr.project_id_of(f"https://git.overleaf.com/{pid}") == pid
    assert orr.project_id_of(f"https://git:tok@git.overleaf.com/{pid}") == pid
    assert orr.project_id_of("git@github.com:x/y.git") is None


@pytest.mark.parametrize("old, expected", [
    ("OLD\n", "NEW\n"),
    ("overleaf_session2=OLD; other=1\n", "overleaf_session2=NEW; other=1\n"),
])
def test_save_cookie_through_symlink(tmp_path, monkeypatch, old, expected):
    real = tmp_path / "real-cookie"
    real.write_text(old)
    real.chmod(0o600)
    link = tmp_path / "cookie"
    link.symlink_to(real)
    monkeypatch.setenv("OVERLEAF_COOKIE_FILE", str(link))
    orr.save_cookie("NEW")
    assert link.is_symlink() and real.read_text() == expected
    assert real.stat().st_mode & 0o777 == 0o600
    from overleaf_sync import read_cookie_file
    assert read_cookie_file() == "NEW"


def test_keepalive_without_cookie_file(tmp_path, monkeypatch):
    monkeypatch.setenv("OVERLEAF_COOKIE_FILE", str(tmp_path / "missing"))
    assert orr.main(["keepalive"]) == orr.EXIT_AUTH
