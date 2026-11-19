"""The optional TeX filter applies to uploads and remote document selection."""
from overleaf_sync import OverleafSync, OverleafListener


def test_tex_only(tmp_path):
    for name in ('main.tex', 'notes.txt', '.git/HEAD', 'nested/part.tex'):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('text')
    sync = OverleafSync('p', 'c', str(tmp_path), tex_only=True)
    assert {p.relative_to(tmp_path).as_posix() for p in sync._local_text_paths()} == {'main.tex', 'nested/part.tex'}
    for cls in (OverleafSync, OverleafListener):
        filtered = cls('p', 'c', str(tmp_path), tex_only=True)
        assert filtered._accept_path('nested/part.tex')
        assert not filtered._accept_path('main.tex.bak')
        assert cls('p', 'c', str(tmp_path))._accept_path('notes.txt')
