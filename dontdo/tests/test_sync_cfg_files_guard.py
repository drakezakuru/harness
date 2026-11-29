"""Cfg-specific sync boundary composes with the caller's existing policy."""
from dontdo.guards.files import sync_path_allowed


def test_lexical_cfg_boundary(tmp_path):
    root = tmp_path / "root"
    kwargs = dict(session_dir=root / "scratch", key_files=(root / "auth.dat",),
                  exclusions=(".*", "logs"))
    for path in ("scratch", "scratch/new/file.txt", "auth.dat", "logs/a", ".env", "../escape", "/absolute"):
        assert not sync_path_allowed(root, path, **kwargs)
    for path in ("new/missing.txt", "scratchpad/notes.txt", "sub/auth.dat"):
        assert sync_path_allowed(root, path, **kwargs)
