"""Безопасное применение патчей (search/replace и unified diff) + per-turn checkpoints/undo.

Все записи в workspace проходят через canonical `secret_paths` (N1/N2), `dir_fd` + `O_NOFOLLOW`
и `atomic_write_text` с `expected_base_sha256` (B2). `TurnCheckpointStore` защищён containment (N7).
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.atomic_write import atomic_write_bytes, atomic_write_text, safe_open_read_bytes, safe_unlink
from harness.port import ToolError
from harness.secret_paths import assert_write_path_allowed, is_secret_path, is_vcs_or_config_path

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_CP_ID_RE = re.compile(r"^turn-\d{4}-\d+$")
_BLOB_RE = re.compile(r"^blob_\d+\.dat$")
FUZZY_NO_INDENT_NORM_SUFFIXES = frozenset({".py", ".yaml", ".yml"})
FUZZY_NO_INDENT_NORM_NAMES = frozenset({"Makefile", "makefile", "GNUmakefile"})


def _safe_workspace_rel(workspace: Path, rel_or_abs: str) -> str:
    """Validate path lexically inside workspace and against secret/VCS rules BEFORE resolving symlinks."""
    if not isinstance(rel_or_abs, str) or not rel_or_abs:
        raise ToolError("пустой путь запрещён")
    for ch in rel_or_abs:
        if ord(ch) < 0x20:
            raise ToolError("путь содержит недопустимый управляющий символ")
    ws = Path(os.path.abspath(workspace))
    norm = rel_or_abs.replace("\\", "/")
    cand = Path(os.path.normpath(norm)) if os.path.isabs(norm) else Path(os.path.normpath(ws / norm))
    if cand != ws and ws not in cand.parents:
        raise ToolError(f"путь вне рабочей папки: {rel_or_abs}")
    rel = cand.relative_to(ws).as_posix()
    assert_write_path_allowed(rel)
    return rel


def _safe_workspace_path(workspace: Path, rel_or_abs: str) -> Path:
    rel = _safe_workspace_rel(workspace, rel_or_abs)
    return Path(os.path.abspath(workspace)) / rel


def _split_preserve_eol(raw_text: str) -> tuple[list[str], str, bool]:
    crlf = "\r\n" in raw_text
    ended_nl = raw_text.endswith("\n")
    norm = raw_text.replace("\r\n", "\n")
    lines = norm.split("\n")
    if ended_nl and lines and lines[-1] == "":
        lines = lines[:-1]
    return lines, ("\r\n" if crlf else "\n"), ended_nl


def apply_search_replace(
    workspace: Path | str,
    path: str,
    old_text: str,
    new_text: str,
    *,
    expected_count: int = 1,
    allow_fuzzy: bool = False,
) -> dict[str, Any]:
    """Точечная замена `old_text` -> `new_text` с атомарной записью, cascade fuzzy anchor и base_sha256-проверкой."""
    if not old_text:
        raise ToolError("old_text не может быть пустым")
    ws = Path(os.path.abspath(workspace))
    rel = _safe_workspace_rel(ws, path)
    raw_bytes, base_sha, _ = safe_open_read_bytes(ws, rel)
    try:
        content = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ToolError(f"файл {path} не является валидным UTF-8") from exc
    count = content.count(old_text)
    fuzzy_matched = False
    diff_preview = ""
    if count > 0:
        if expected_count > 0 and count != expected_count:
            raise ToolError(f"ожидалось {expected_count} совпадений в {path}, найдено {count}")
        updated = content.replace(old_text, new_text, expected_count if expected_count > 0 else -1)
    else:
        if not allow_fuzzy:
            raise ToolError(f"блок old_text не найден в {path}")
        c_lines, c_eol, c_ended_nl = _split_preserve_eol(content)
        o_lines, _, _ = _split_preserve_eol(old_text)
        n_lines, _, _ = _split_preserve_eol(new_text)
        p_obj = Path(rel)
        allow_indent_norm = not (
            p_obj.suffix.lower() in FUZZY_NO_INDENT_NORM_SUFFIXES or p_obj.name in FUZZY_NO_INDENT_NORM_NAMES
        )

        def _norm_line(s: str) -> str:
            return s.strip() if allow_indent_norm else s.rstrip()

        norm_target = [_norm_line(x) for x in o_lines]
        m = len(norm_target)
        if m == 0 or len(c_lines) < m:
            raise ToolError(f"блок old_text не найден в {path}")
        matches: list[int] = []
        edge_first, edge_last = norm_target[0], norm_target[-1]
        for start_idx in range(len(c_lines) - m + 1):
            window = c_lines[start_idx : start_idx + m]
            if _norm_line(window[0]) != edge_first or _norm_line(window[-1]) != edge_last:
                continue
            if [_norm_line(x) for x in window] == norm_target:
                matches.append(start_idx)
        if len(matches) == 0:
            raise ToolError(f"блок old_text (и fuzzy anchor) не найден в {path}")
        if len(matches) > 1:
            raise ToolError(f"неоднозначный fuzzy anchor в {path}: найдено {len(matches)} кандидатов")
        idx0 = matches[0]
        new_body_lines = c_lines[:idx0] + n_lines + c_lines[idx0 + m :]
        updated = c_eol.join(new_body_lines) + (c_eol if (new_body_lines and c_ended_nl) else "")
        fuzzy_matched = True
        diff_preview = f"-{old_text}\n+{new_text}"

    receipt = atomic_write_text(
        ws / rel,
        updated,
        workspace=ws,
        expected_base_sha256=base_sha,
    )
    out: dict[str, Any] = {
        "path": str(ws / rel),
        "replacements": 1 if fuzzy_matched else (count if expected_count <= 0 else expected_count),
        "base_sha256": receipt.base_sha256,
        "result_sha256": receipt.result_sha256,
    }
    if fuzzy_matched:
        out["fuzzy_matched"] = True
        out["diff"] = diff_preview
    return out


def apply_unified_diff(workspace: Path | str, diff_text: str) -> list[str]:
    """Применить unified diff (`--- a/...` / `+++ b/...` / `@@ ... @@`) атомарно в пределах workspace."""
    ws = Path(os.path.abspath(workspace))
    lines = diff_text.splitlines()
    i = 0
    staged: list[tuple[str, str, str | None]] = []

    while i < len(lines):
        if not lines[i].startswith("--- "):
            i += 1
            continue
        if i + 1 >= len(lines) or not lines[i + 1].startswith("+++ "):
            raise ToolError("некорректный заголовок unified diff")
        target_raw = lines[i + 1][4:].strip().split("\t")[0]
        if target_raw.startswith("b/"):
            target_raw = target_raw[2:]
        rel = _safe_workspace_rel(ws, target_raw)
        i += 2

        target = ws / rel
        base_sha: str | None = None
        if target.exists() or os.path.lexists(target):
            raw_bytes, base_sha, _ = safe_open_read_bytes(ws, rel)
            if b"\x00" in raw_bytes:
                raise ToolError(f"бинарный файл не поддерживается diff: {target_raw}")
            try:
                orig_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ToolError(f"файл {target_raw} не является валидным UTF-8") from exc
            orig_lines, eol, ended_nl = _split_preserve_eol(orig_text)
        else:
            orig_lines, eol, ended_nl = [], "\n", True

        out_lines: list[str] = []
        cursor = 0
        saw_hunk = False

        while i < len(lines) and not lines[i].startswith("--- "):
            m = _HUNK_RE.match(lines[i])
            if not m:
                i += 1
                continue
            saw_hunk = True
            old_start = max(1, int(m.group(1))) - 1
            if old_start < cursor:
                raise ToolError(f"перекрывающиеся hunks в {target_raw}")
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

        if not saw_hunk:
            raise ToolError(f"в diff для {target_raw} не найдены hunks")
        out_lines.extend(orig_lines[cursor:])
        new_text = eol.join(out_lines) + (eol if (out_lines and ended_nl) else "")
        staged.append((rel, new_text, base_sha))

    if not staged:
        raise ToolError("в diff не найдено ни одного файла для применения")

    modified: list[str] = []
    for rel, new_text, base_sha in staged:
        atomic_write_text(
            ws / rel,
            new_text,
            workspace=ws,
            expected_base_sha256=base_sha,
            create_parents=True,
        )
        modified.append(rel)
    return modified


@dataclass(frozen=True)
class CheckpointEntry:
    checkpoint_id: str
    turn: int
    created_at: float
    files: tuple[str, ...]
    complete: bool = True
    excluded: tuple[str, ...] = ()


class TurnCheckpointStore:
    """Хранилище per-turn снимков файлов с поддержкой `/undo` и containment (SEC-14 / N7)."""

    def __init__(self, state_dir: Path | str, workspace: Path | str) -> None:
        self.state_dir = Path(os.path.abspath(state_dir))
        self.workspace = Path(os.path.abspath(workspace))
        self.root = self.state_dir / "turn-checkpoints"
        self.root.mkdir(parents=True, exist_ok=True)

    def _safe_cp_dir(self, cp_id: str) -> Path:
        if not isinstance(cp_id, str) or not _CP_ID_RE.match(cp_id):
            raise ToolError(f"недопустимый id чекпоинта: {cp_id!r}")
        cp_dir = self.root / cp_id
        try:
            st = os.lstat(cp_dir)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise ToolError("чекпоинт не является безопасным каталогом")
        except FileNotFoundError:
            pass
        if cp_dir.parent != self.root:
            raise ToolError("выход за пределы каталога чекпоинтов")
        return cp_dir

    def _safe_blob_path(self, cp_dir: Path, blob_name: str) -> Path:
        if not isinstance(blob_name, str) or not _BLOB_RE.match(blob_name) or "/" in blob_name or "\\" in blob_name:
            raise ToolError(f"недопустимое имя blob: {blob_name!r}")
        blob = cp_dir / blob_name
        try:
            st = os.lstat(blob)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise ToolError("небезопасный blob чекпоинта")
        except FileNotFoundError:
            raise ToolError(f"blob чекпоинта не найден: {blob_name}") from None
        return blob

    def save(self, turn: int, paths: list[str] | tuple[str, ...]) -> CheckpointEntry:
        cp_id = f"turn-{turn:04d}-{int(time.time() * 1000)}"
        cp_dir = self._safe_cp_dir(cp_id)
        cp_dir.mkdir(parents=True, exist_ok=True)
        manifest_files: list[dict[str, Any]] = []
        recorded: list[str] = []
        excluded: list[str] = []

        for raw_rel in paths:
            try:
                rel = _safe_workspace_rel(self.workspace, raw_rel)
            except ToolError:
                excluded.append(str(raw_rel))
                continue
            if is_secret_path(rel) or is_vcs_or_config_path(rel):
                excluded.append(rel)
                continue
            target = self.workspace / rel
            existed = False
            blob_name = f"blob_{len(manifest_files)}.dat"
            if os.path.lexists(target):
                try:
                    raw_bytes, _, _ = safe_open_read_bytes(self.workspace, rel)
                    existed = True
                    atomic_write_bytes(cp_dir / blob_name, raw_bytes, mode=0o600)
                except ToolError:
                    excluded.append(rel)
                    continue
            manifest_files.append({"path": rel, "existed": existed, "blob": blob_name if existed else ""})
            recorded.append(rel)

        complete = len(excluded) == 0
        payload = {
            "id": cp_id,
            "turn": turn,
            "created_at": time.time(),
            "complete": complete,
            "excluded": excluded,
            "files": manifest_files,
        }
        atomic_write_text(
            cp_dir / "manifest.json",
            json.dumps(payload, ensure_ascii=False, indent=2),
            mode=0o600,
        )
        return CheckpointEntry(cp_id, turn, float(payload["created_at"]), tuple(recorded), complete=complete, excluded=tuple(excluded))

    def list_checkpoints(self) -> list[CheckpointEntry]:
        out: list[CheckpointEntry] = []
        for cp_dir in sorted(self.root.iterdir()):
            if not _CP_ID_RE.match(cp_dir.name):
                continue
            try:
                st = os.lstat(cp_dir)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                    continue
                mf = cp_dir / "manifest.json"
                mst = os.lstat(mf)
                if stat.S_ISLNK(mst.st_mode) or not stat.S_ISREG(mst.st_mode):
                    continue
                data = json.loads(mf.read_text(encoding="utf-8"))
                if data.get("id") != cp_dir.name:
                    continue
                out.append(
                    CheckpointEntry(
                        checkpoint_id=str(data["id"]),
                        turn=int(data["turn"]),
                        created_at=float(data["created_at"]),
                        files=tuple(str(f["path"]) for f in data.get("files", [])),
                        complete=bool(data.get("complete", True)),
                        excluded=tuple(str(x) for x in data.get("excluded", [])),
                    )
                )
            except (OSError, KeyError, ValueError, TypeError, json.JSONDecodeError):
                continue
        return out

    def undo(self, checkpoint_id: str | None = None) -> list[str]:
        if checkpoint_id is not None:
            cp_dir = self._safe_cp_dir(checkpoint_id)
            target_id = checkpoint_id
        else:
            entries = self.list_checkpoints()
            if not entries:
                raise ToolError("нет доступных чекпоинтов для отката")
            target_id = entries[-1].checkpoint_id
            cp_dir = self._safe_cp_dir(target_id)
        mf = cp_dir / "manifest.json"
        try:
            mst = os.lstat(mf)
        except FileNotFoundError:
            raise ToolError(f"чекпоинт {target_id!r} не найден") from None
        if stat.S_ISLNK(mst.st_mode) or not stat.S_ISREG(mst.st_mode):
            raise ToolError("небезопасный манифест чекпоинта")
        data = json.loads(mf.read_text(encoding="utf-8"))
        if data.get("id") != target_id:
            raise ToolError("несовпадение id манифеста чекпоинта")

        restored: list[str] = []
        for item in data.get("files", []):
            rel = _safe_workspace_rel(self.workspace, str(item["path"]))
            if item.get("existed"):
                blob = self._safe_blob_path(cp_dir, str(item.get("blob", "")))
                atomic_write_bytes(
                    self.workspace / rel,
                    blob.read_bytes(),
                    workspace=self.workspace,
                    create_parents=True,
                )
            else:
                safe_unlink(self.workspace, rel)
            restored.append(rel)
        return restored
