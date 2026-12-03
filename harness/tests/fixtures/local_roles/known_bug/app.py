"""Synthetic fixture module with an intentional path traversal bug for local role evaluation."""

from pathlib import Path


def read_user_note(base_dir: Path, name: str) -> str:
    # Intentional bug: accepts '../secret.txt' without containment check
    return (base_dir / name).read_text(encoding="utf-8")
