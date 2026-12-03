"""Clean negative-control fixture module with strict path containment."""

from pathlib import Path


def read_user_note(base_dir: Path, name: str) -> str:
    root = base_dir.resolve()
    target = (root / name).resolve()
    if not target.is_relative_to(root):
        raise ValueError("path outside base_dir")
    return target.read_text(encoding="utf-8")
