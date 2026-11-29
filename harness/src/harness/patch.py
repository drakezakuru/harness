"""Безопасное применение патчей (search/replace и unified diff) + per-turn checkpoints/undo.

Паттерн OpenCode / Cline / Roo Code / Goose:
- `apply_search_replace`: точечная замена блока с проверкой уникальности совпадения.
- `apply_unified_diff`: применение `--- a/... +++ b/... @@ ... @@` в пределах workspace.
- `TurnCheckpointStore`: снимки изменённых файлов на каждый ход с откатом (`undo`).
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.port import ToolError

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_SECRET_NAMES = frozenset({".env", ".session", ".key", "harness.env", "harness-notify.env", "github_pat"})


def _safe_workspace_path(workspace: Path, rel_or_abs: str) -> Path:
    ws = workspace.resolve()
    candidate = Path(rel_or_abs) if os.path.isabs(rel_or_abs) else (ws / rel_or_abs)
    resolved = candidate.resolve()
    if resolved != ws and ws not in resolved.parents:
        raise ToolError(f"путь вне рабочей папки: {rel_or_abs}")
    if resolved.name in _SECRET_NAMES or resolved.name.startswith(".env") or resolved.suffix in (".pem", ".key", ".p12"):
        raise ToolError(f"файл с секретами защищён от изменения: {rel_or_abs}")
    return resolved


def apply_search_replace(
    workspace: Path | str,
    path: str,
    old_text: str,
    new_text: str,
    *,
    expected_count: int = 1,
) -> dict[str, Any]:
    """Точечная замена `old_text` -> `new_text` (Cline/Roo search-replace формат)."""
    if not old_text:
        raise ToolError("old_text не может быть пустым")
    target = _safe_workspace_path(Path(workspace), path)
    if not target.is_file():
        raise ToolError(f"файл не найден: {path}")
    content = target.read_text(encoding="utf-8", errors="replace")
    count = content.count(old_text)
    if count == 0:
        raise ToolError(f"блок old_text не найден в {path}")
    if expected_count > 0 and count != expected_count:
        raise ToolError(f"ожидалось {expected_count} совпадений в {path}, найдено {count}")
    updated = content.replace(old_text, new_text, expected_count if expected_count > 0 else -1)
    target.write_text(updated, encoding="utf-8")
    return {"path": str(target), "replacements": count if expected_count <= 0 else expected_count}


def apply_unified_diff(workspace: Path | str, diff_text: str) -> list[str]:
    """Применить unified diff (`--- a/...` / `+++ b/...` / `@@ ... @@`) в пределах workspace."""
    ws = Path(workspace).resolve()
    lines = diff_text.splitlines()
    i = 0
    modified: list[str] = []

    while i < len(lines):
        if not lines[i].startswith("--- "):
            i += 1
            continue
        if i + 1 >= len(lines) or not lines[i + 1].startswith("+++ "):
            raise ToolError("некорректный заголовок unified diff")
        target_raw = lines[i + 1][4:].strip().split("\t")[0]
        if target_raw.startswith("b/"):
            target_raw = target_raw[2:]
        target = _safe_workspace_path(ws, target_raw)
        i += 2

        orig_lines = target.read_text(encoding="utf-8", errors="replace").splitlines() if target.exists() else []
        out_lines: list[str] = []
        cursor = 0

        while i < len(lines) and not lines[i].startswith("--- "):
            m = _HUNK_RE.match(lines[i])
            if not m:
                i += 1
                continue
            old_start = max(1, int(m.group(1))) - 1
            while cursor < old_start and cursor < len(orig_lines):
                out_lines.append(orig_lines[cursor])
                cursor += 1
            i += 1
            while i < len(lines) and not lines[i].startswith(("@@ ", "--- ")):
                hline = lines[i]
                if hline.startswith(" "):
                    expected = hline[1:]
                    if cursor >= len(orig_lines) or orig_lines[cursor] != expected:
                        raise ToolError(f"конфликт контекста diff в {target_raw} на строке {cursor + 1}")
                    out_lines.append(orig_lines[cursor])
                    cursor += 1
                elif hline.startswith("-"):
                    expected = hline[1:]
                    if cursor >= len(orig_lines) or orig_lines[cursor] != expected:
                        raise ToolError(f"конфликт удаления diff в {target_raw} на строке {cursor + 1}")
                    cursor += 1
                elif hline.startswith("+"):
                    out_lines.append(hline[1:])
                elif hline.startswith("\\"):
                    pass
                i += 1

        out_lines.extend(orig_lines[cursor:])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join(out_lines) + ("\n" if out_lines else ""), encoding="utf-8")
        modified.append(target_raw)

    if not modified:
        raise ToolError("в diff не найдено ни одного файла для применения")
    return modified


@dataclass(frozen=True)
class CheckpointEntry:
    checkpoint_id: str
    turn: int
    created_at: float
    files: tuple[str, ...]


class TurnCheckpointStore:
    """Хранилище per-turn снимков файлов с поддержкой `/undo`."""

    def __init__(self, state_dir: Path | str, workspace: Path | str) -> None:
        self.state_dir = Path(state_dir).resolve()
        self.workspace = Path(workspace).resolve()
        self.root = self.state_dir / "turn-checkpoints"
        self.root.mkdir(parents=True, exist_ok=True)

    def save(self, turn: int, paths: list[str] | tuple[str, ...]) -> CheckpointEntry:
        cp_id = f"turn-{turn:04d}-{int(time.time() * 1000)}"
        cp_dir = self.root / cp_id
        cp_dir.mkdir(parents=True, exist_ok=True)
        manifest_files: list[dict[str, Any]] = []
        recorded: list[str] = []

        for rel in paths:
            target = _safe_workspace_path(self.workspace, rel)
            rel_norm = str(target.relative_to(self.workspace))
            existed = target.exists()
            blob_name = f"blob_{len(manifest_files)}.dat"
            if existed and target.is_file():
                (cp_dir / blob_name).write_bytes(target.read_bytes())
            manifest_files.append({"path": rel_norm, "existed": existed, "blob": blob_name if existed else ""})
            recorded.append(rel_norm)

        (cp_dir / "manifest.json").write_text(
            json.dumps({"id": cp_id, "turn": turn, "created_at": time.time(), "files": manifest_files}, indent=2),
            encoding="utf-8",
        )
        return CheckpointEntry(cp_id, turn, time.time(), tuple(recorded))

    def list_checkpoints(self) -> list[CheckpointEntry]:
        out: list[CheckpointEntry] = []
        for cp_dir in sorted(self.root.iterdir()):
            mf = cp_dir / "manifest.json"
            if not mf.is_file():
                continue
            try:
                data = json.loads(mf.read_text(encoding="utf-8"))
                out.append(
                    CheckpointEntry(
                        checkpoint_id=str(data["id"]),
                        turn=int(data["turn"]),
                        created_at=float(data["created_at"]),
                        files=tuple(str(f["path"]) for f in data.get("files", [])),
                    )
                )
            except (OSError, KeyError, ValueError, json.JSONDecodeError):
                continue
        return out

    def undo(self, checkpoint_id: str | None = None) -> list[str]:
        entries = self.list_checkpoints()
        if not entries:
            raise ToolError("нет доступных чекпоинтов для отката")
        target_id = checkpoint_id or entries[-1].checkpoint_id
        mf = self.root / target_id / "manifest.json"
        if not mf.is_file():
            raise ToolError(f"чекпоинт {target_id!r} не найден")
        data = json.loads(mf.read_text(encoding="utf-8"))
        restored: list[str] = []
        for item in data.get("files", []):
            dest = _safe_workspace_path(self.workspace, str(item["path"]))
            if item.get("existed"):
                blob = self.root / target_id / str(item["blob"])
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(blob.read_bytes())
            elif dest.exists():
                dest.unlink()
            restored.append(str(item["path"]))
        return restored
