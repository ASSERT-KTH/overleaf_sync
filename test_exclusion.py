"""Uploads never include .git, LaTeX build outputs or git-ignored files."""
import subprocess

from overleaf_sync import OverleafSync


def _write(root, names):
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('text')


def _uploads(root):
    return {p.relative_to(root).as_posix() for p in OverleafSync('p', 'c', str(root))._local_text_paths()}


def test_without_git_repo(tmp_path):
    _write(tmp_path, ['main.tex', '.git', 'sub/.git/HEAD', 'main.log', 'main.aux', 'main.out',
                      'main.synctex.gz', 'notes.md', 'memory/x.md'])
    (tmp_path / '.gitignore').write_text('/memory/\n')
    assert _uploads(tmp_path) == {'main.tex', 'notes.md', 'memory/x.md', '.gitignore'}


def test_gitignore_honoured(tmp_path):
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    _write(tmp_path, ['main.tex', 'main.log', 'memory/x.md', 'secret.txt', 'nested/part.tex'])
    (tmp_path / '.gitignore').write_text('/memory/\nsecret.txt\n')
    assert _uploads(tmp_path) == {'main.tex', 'nested/part.tex', '.gitignore'}


def test_parent_repo_ignoring_sync_folder(tmp_path):
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    (tmp_path / '.gitignore').write_text('proj/\n')
    proj = tmp_path / 'proj'
    _write(proj, ['main.tex', 'main.log'])
    assert _uploads(proj) == {'main.tex'}
