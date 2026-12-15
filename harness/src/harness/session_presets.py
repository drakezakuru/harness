"""W046-01: пресеты сессий — сохранить контекст сессии и начинать с него новые задачи.

Контракт 1 (``docs/sqwidix-v0.1.4.6/PLAN.md``): манифест ``preset.json`` v1 в каталоге
``~/.sqwidix/presets/<slug>/`` (каталоги ``0700``, файлы ``0600``). Пять слоёв, каждый —
отдельный JSON-файл с sha256 в манифесте:

* ``conversation`` — ``full``: префикс сообщений чекпоинта до хода ``--at`` включительно
  (те же ходы, что у ``list_user_turns``/``fork_session_at_turn``); ``summary``: та же
  история, свёрнутая детерминированной механической компакцией ``compact_messages``
  (без вызова модели — сохранение пресета не тратит запросы и не зависит от сети);
* ``instructions`` — роль, загруженный слой AGENTS.md/правил (``InstructionLoader``),
  path-rules (``PathRuleEngine``), настройки скиллов и памяти;
* ``settings`` — имя LLM-профиля, ``approval``/``phase``, лимиты A20 (только ``seconds``,
  ``steps``, ``cycles``), сеть, имена MCP-серверов; ключи — только ссылки ``env:``/``!command``;
* ``files`` — всегда манифест (путь, sha256, размер); ``snapshot`` (по запросу, Q1) —
  ещё и копии файлов, адресованные по sha256. Секретные пути, VCS, ``.gitignore``,
  симлинки и файлы с похожим на секрет содержимым не копируются;
* ``desktop`` — произвольный JSON вида Desktop (тема, панели, язык), проверенный по
  размеру и типам.

Секреты: все строки проходят ``redact``; итог каждого слоя проверяется ``contains_secret``.
Пресеты живут только локально (Q2); перенос — ``export``/``import`` (tar + ``SHA256SUMS``).
Чужой пресет после импорта помечен ``imported_untrusted`` и применяется только с ``trust``.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import shutil
import stat
import tarfile
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .atomic_write import atomic_write_bytes, safe_open_read_bytes, sha256_bytes
from .safety import contains_secret, redact
from .session import (
    SESSION_ID,
    Session,
    SessionError,
    harden_session_dir,
    list_user_turns,
    new_session_id,
)

PRESET_SCHEMA = 1
MANIFEST_NAME = "preset.json"
IMPORT_MARKER = "import.json"
SNAPSHOT_DIR = "snapshot"
SECRETS_POLICY = "refs_only"
PRESETS_DIR_ENV = "SQWIDIX_PRESETS_DIR"

LAYERS: tuple[str, ...] = ("conversation", "instructions", "settings", "files", "desktop")
DEFAULT_LAYERS: tuple[str, ...] = ("conversation", "instructions", "settings", "files")
CONVERSATION_MODES = ("full", "summary")
FILES_MODES = ("manifest", "snapshot")
LAYER_FILES = {layer: f"{layer}.json" for layer in LAYERS}

TRUST_LOCAL = "local"
TRUST_IMPORTED_UNTRUSTED = "imported_untrusted"
TRUST_IMPORTED_TRUSTED = "imported_trusted"

DIR_MODE = 0o700
FILE_MODE = 0o600
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
NAME_MAX = 120

# Desktop-слой: только небольшой JSON вида.
DESKTOP_MAX_BYTES = 64 * 1024
DESKTOP_MAX_DEPTH = 8
DESKTOP_MAX_STRING = 4096
DESKTOP_MAX_ITEMS = 512

# Снимок файлов и импорт: явные пределы, чтобы пресет не превращался в бэкап диска.
SNAPSHOT_MAX_FILE = 5 * 1024 * 1024
SNAPSHOT_MAX_TOTAL = 64 * 1024 * 1024
SNAPSHOT_MAX_FILES = 5000
IMPORT_MAX_MEMBER = SNAPSHOT_MAX_FILE + 1024 * 1024
IMPORT_MAX_TOTAL = SNAPSHOT_MAX_TOTAL + 16 * 1024 * 1024
IMPORT_MAX_MEMBERS = SNAPSHOT_MAX_FILES + 64
SUMMARY_KEEP_RECENT = 2


class PresetError(ValueError):
    """Ошибка пресета с машинным кодом (``code``) для CLI/IPC."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ---- пути и имена -------------------------------------------------------------------------------


def presets_root(environ: Mapping[str, str] | None = None) -> Path:
    """``~/.sqwidix/presets`` (HOME процесса) или явный override ``SQWIDIX_PRESETS_DIR`` (тесты)."""
    env = os.environ if environ is None else environ
    override = env.get(PRESETS_DIR_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".sqwidix" / "presets"


def slugify(name: str) -> str:
    """Имя → slug ``[a-z0-9][a-z0-9_-]*``; имя без латиницы получает устойчивый хеш-slug."""
    if not isinstance(name, str) or not name.strip():
        raise PresetError("invalid_name", "имя пресета пустое")
    if len(name) > NAME_MAX:
        raise PresetError("invalid_name", f"имя пресета длиннее {NAME_MAX} символов")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise PresetError("invalid_name", "имя пресета содержит управляющие символы")
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.strip().lower()).strip("-_")[:64]
    if not slug or not SLUG_RE.fullmatch(slug):
        slug = "preset-" + hashlib.sha256(name.strip().encode("utf-8")).hexdigest()[:10]
    return slug


def _validate_slug(slug: str) -> str:
    if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug):
        raise PresetError("invalid_name", f"недопустимый slug пресета: {slug!r}")
    return slug


def _ensure_private_dir(path: Path) -> Path:
    """Создать каталог 0700 по одному уровню; симлинк или чужой тип — ошибка, а не запись мимо."""
    path = Path(path)
    missing: list[Path] = []
    cur = path
    while not cur.exists() and not cur.is_symlink():
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    for item in reversed(missing):
        item.mkdir(mode=DIR_MODE)
        os.chmod(item, DIR_MODE)
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise PresetError("unsafe_path", f"каталог пресетов не обычный каталог: {path}")
    if info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) & 0o077:
        os.chmod(path, DIR_MODE)
    return path


def _write_private(path: Path, data: bytes) -> str:
    atomic_write_bytes(path, data, mode=FILE_MODE)
    return sha256_bytes(data)


def _canonical(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _redact_tree(value: Any) -> Any:
    """Пройти JSON-структуру и вырезать секреты из каждой строки (ключи тоже)."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, Mapping):
        return {redact(str(k)): _redact_tree(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_tree(v) for v in value]
    return value


def _assert_no_secrets(layer: str, payload: bytes) -> None:
    if contains_secret(payload.decode("utf-8", errors="replace")):
        raise PresetError("secret_detected", f"слой {layer}: после очистки остались строки, похожие на секрет")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence) and not isinstance(content, (bytes, bytearray)):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(p for p in parts if p)
    return ""


# ---- слои при сохранении -----------------------------------------------------------------------


@dataclass
class SaveRequest:
    """Что сохранить: сессия, ход, слои и их режимы."""

    name: str
    session_dir: Path
    cfg: Any = None
    workspace: Path | None = None
    turn: int | None = None
    layers: tuple[str, ...] = DEFAULT_LAYERS
    conversation_mode: str = "full"
    files_mode: str = "manifest"
    desktop: Any = None
    approval: str | None = None
    phase: str | None = None
    llm_profile: str | None = None
    force: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


def _read_checkpoint(session_dir: Path) -> dict[str, Any]:
    if not SESSION_ID.fullmatch(session_dir.name) or not session_dir.is_dir():
        raise PresetError("session_not_found", f"сессия не найдена: {session_dir.name}")
    try:
        return Session(session_dir.parent, session_dir.name).read_checkpoint()
    except SessionError as exc:
        raise PresetError("no_checkpoint", str(exc)) from None


def _conversation_cut(session_dir: Path, messages: list[Any], turn: int | None) -> tuple[int, int, int]:
    """(индекс хода, всего ходов, граница среза). Ход N берётся вместе с ответами на него."""
    turns = [t for t in list_user_turns(session_dir) if t.message_index >= 0]
    if not turns:
        raise PresetError("no_turns", f"в сессии {session_dir.name} нет ходов пользователя в чекпоинте")
    if turn is None:
        turn = len(turns) - 1
    if type(turn) is not int or turn < 0 or turn >= len(turns):
        raise PresetError("invalid_turn", f"ход {turn!r} вне диапазона 0..{len(turns) - 1}")
    cut = turns[turn + 1].message_index if turn + 1 < len(turns) else len(messages)
    return turn, len(turns), cut


def _conversation_layer(req: SaveRequest, cp: dict[str, Any]) -> tuple[dict[str, Any], int]:
    messages = cp.get("messages")
    if not isinstance(messages, list) or not messages:
        raise PresetError("no_checkpoint", f"у сессии {req.session_dir.name} нет сообщений в чекпоинте")
    turn, total, cut = _conversation_cut(req.session_dir, messages, req.turn)
    prefix = [
        {"role": str(m.get("role") or "user"), "content": _message_text(m.get("content"))}
        for m in messages[:cut] if isinstance(m, Mapping)
    ]
    if req.conversation_mode == "summary":
        from .compaction import compact_messages

        prefix = compact_messages(prefix, max_chars=0, keep_recent=SUMMARY_KEEP_RECENT).messages
    # Системный промпт исходной сессии не переносится: resume ставит текущий промпт ядра.
    body = prefix[1:] if prefix and prefix[0].get("role") == "system" else prefix
    layer = {
        "mode": req.conversation_mode,
        "turn": turn,
        "turns_total": total,
        "role": str(cp.get("role") or ""),
        "goal": str(cp.get("goal") or ""),
        "messages": body,
    }
    return layer, turn


def _instructions_layer(req: SaveRequest, cp: dict[str, Any]) -> dict[str, Any]:
    layer: dict[str, Any] = {"role": str(cp.get("role") or ""), "agents_md": [], "path_rules": [],
                             "skills": {}, "memory": {}, "failures": []}
    cfg, ws = req.cfg, req.workspace
    if ws is not None and Path(ws).is_dir():
        from .instructions import InstructionLoader, InstructionsConfig

        try:
            loader = InstructionLoader(Path(ws), getattr(cfg, "instructions", None) or InstructionsConfig())
            batch = loader.initial()
            layer["agents_md"] = [
                {"label": d.label, "origin": d.origin, "kind": d.kind, "digest": d.digest, "text": d.text,
                 "paths": list(d.paths) if d.paths is not None else None}
                for d in batch.docs
            ]
            layer["failures"] = [{"label": f.label, "error": f.error} for f in batch.failures]
        except (OSError, ValueError) as exc:
            layer["failures"].append({"label": "AGENTS.md", "error": type(exc).__name__})
        try:
            from .path_rules import PathRuleEngine

            rules = PathRuleEngine(Path(ws)).load()
            layer["path_rules"] = [{"id": r.id, "file": r.file, "paths": list(r.paths), "body": r.body} for r in rules]
        except (OSError, ValueError) as exc:
            layer["failures"].append({"label": ".harness/rules", "error": type(exc).__name__})
    if cfg is not None:
        skills = getattr(cfg, "skills", None)
        if skills is not None:
            layer["skills"] = {"enabled": bool(skills.enabled), "max_skills": int(skills.max_skills)}
        memory = getattr(cfg, "memory", None)
        if memory is not None:
            # Факты памяти проекта привязаны к folder-token исходной папки и не переносятся.
            layer["memory"] = {"enabled": bool(memory.enabled), "user_id": str(memory.user_id)}
    return layer


def _key_ref(raw: Any) -> str | None:
    """Только ссылка на секрет (`env:VAR`, `!command`), как в `[profiles.*]`; путь к файлу не сохраняется."""
    if isinstance(raw, str) and raw.startswith(("env:", "!")):
        return raw
    return None


def _settings_layer(req: SaveRequest, cp: dict[str, Any]) -> dict[str, Any]:
    cfg = req.cfg
    route = str(cp.get("model_route") or "")
    profile = req.llm_profile or (route.split(":", 1)[1] if route.startswith("profile:") else None)
    settings: dict[str, Any] = {
        "llm_profile": profile,
        "model_route": route or None,
        "approval": req.approval,
        "phase": req.phase or (cp.get("phase") if isinstance(cp.get("phase"), str) else None),
        "permission_mode": cp.get("permission_mode") if isinstance(cp.get("permission_mode"), str) else None,
        "limits": {},
        "network": {},
        "mcp": [],
    }
    if cfg is not None:
        model = getattr(cfg, "model", None)
        if model is not None:
            settings["model"] = {"model": str(model.model), "base_url": str(model.base_url),
                                 "key_ref": _key_ref(model.key_file)}
        profiles = getattr(cfg, "model_profiles", None) or {}
        settings["profiles"] = {name: {"model": str(p.model), "base_url": str(p.base_url),
                                       "key_ref": _key_ref(p.key_file)} for name, p in sorted(profiles.items())}
        limits = getattr(cfg, "limits", None)
        if limits is not None:
            seconds = limits.seconds
            if seconds is None and limits.minutes is not None:
                seconds = float(limits.minutes) * 60.0
            # A20: только время и шаги; токенов нет.
            settings["limits"] = {"seconds": seconds, "steps": limits.steps, "cycles": limits.cycles}
        network = getattr(cfg, "network", None)
        if network is not None:
            settings["network"] = {"mode": str(network.mode), "allowed_hosts": list(network.allowed_hosts)}
    if req.workspace is not None and Path(req.workspace).is_dir():
        from .trust import discover_workspace_trust_risks

        try:
            found = discover_workspace_trust_risks(req.workspace).mcp_servers
            # Только имя и файл-источник: команда и env сервера могут нести секреты.
            settings["mcp"] = [{"name": n, "source": s} for n, s in sorted({(f.name, f.source) for f in found})]
        except (OSError, ValueError, AttributeError):
            settings["mcp"] = []
    return settings


def _iter_files(workspace: Path):
    from .snapshot import _iter_workspace_files

    yield from _iter_workspace_files(workspace)


def scan_files(workspace: Path) -> list[dict[str, Any]]:
    """Манифест рабочей папки: путь, sha256, размер, права — без содержимого и без секретных путей."""
    ws = Path(workspace).resolve()
    if not ws.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for kind, rel, st in _iter_files(ws):
        if kind != "file":
            continue
        if len(entries) >= SNAPSHOT_MAX_FILES:
            raise PresetError("too_many_files", f"в рабочей папке больше {SNAPSHOT_MAX_FILES} файлов")
        if st.st_size > SNAPSHOT_MAX_FILE:
            entries.append({"path": rel, "sha256": None, "size": int(st.st_size), "mode": stat.S_IMODE(st.st_mode),
                            "skipped": "too_large"})
            continue
        try:
            _, digest, cur = safe_open_read_bytes(ws, rel, max_bytes=SNAPSHOT_MAX_FILE)
        except Exception:  # noqa: BLE001 — файл исчез/сменился между обходом и чтением
            continue
        entries.append({"path": rel, "sha256": digest, "size": int(cur.st_size), "mode": stat.S_IMODE(cur.st_mode)})
    return entries


def _files_layer(req: SaveRequest, staging: Path) -> dict[str, Any]:
    ws = req.workspace
    entries = scan_files(Path(ws)) if ws is not None else []
    layer: dict[str, Any] = {"mode": req.files_mode, "entries": entries, "excluded": []}
    if req.files_mode != "snapshot":
        return layer
    # Манифест остаётся полным; блоб получает только файл, прошедший проверки.
    blobs = _ensure_private_dir(staging / SNAPSHOT_DIR)
    total = 0
    root = Path(ws).resolve()
    out: list[dict[str, Any]] = []
    for entry in entries:
        reason = None
        data = b""
        if entry.get("sha256") is None:
            reason = entry.get("skipped", "unreadable")
        else:
            try:
                data, digest, _ = safe_open_read_bytes(root, entry["path"], max_bytes=SNAPSHOT_MAX_FILE)
            except Exception:  # noqa: BLE001
                reason = "unreadable"
            else:
                if digest != entry["sha256"]:
                    reason = "changed"
                elif contains_secret(data.decode("utf-8", errors="replace")):
                    reason = "secret_content"
        if reason is not None:
            layer["excluded"].append({"path": entry["path"], "reason": reason})
            out.append(entry)
            continue
        total += len(data)
        if total > SNAPSHOT_MAX_TOTAL:
            raise PresetError("snapshot_too_large", f"снимок папки больше {SNAPSHOT_MAX_TOTAL} байт")
        blob = blobs / entry["sha256"]
        if not blob.exists():
            _write_private(blob, data)
        out.append({**entry, "blob": f"{SNAPSHOT_DIR}/{entry['sha256']}"})
    layer["entries"] = out
    return layer


def validate_desktop(value: Any) -> dict[str, Any]:
    """Desktop-слой: объект JSON ≤ 64 KiB, вложенность ≤ 8, строки ≤ 4096, без секретов."""
    if not isinstance(value, Mapping):
        raise PresetError("invalid_desktop", "desktop-слой должен быть JSON-объектом")
    count = 0

    def walk(node: Any, depth: int) -> None:
        nonlocal count
        count += 1
        if count > DESKTOP_MAX_ITEMS * 4:
            raise PresetError("invalid_desktop", "desktop-слой слишком большой")
        if depth > DESKTOP_MAX_DEPTH:
            raise PresetError("invalid_desktop", f"desktop-слой глубже {DESKTOP_MAX_DEPTH}")
        if node is None or isinstance(node, bool) or (isinstance(node, (int, float)) and math.isfinite(node)):
            return
        if isinstance(node, str):
            if len(node) > DESKTOP_MAX_STRING:
                raise PresetError("invalid_desktop", "строка desktop-слоя слишком длинная")
            if contains_secret(node):
                raise PresetError("secret_detected", "desktop-слой содержит строку, похожую на секрет")
            return
        if isinstance(node, Mapping):
            if len(node) > DESKTOP_MAX_ITEMS:
                raise PresetError("invalid_desktop", "слишком много ключей в desktop-слое")
            for key, item in node.items():
                if not isinstance(key, str) or len(key) > 128:
                    raise PresetError("invalid_desktop", "ключ desktop-слоя должен быть строкой ≤ 128")
                if contains_secret(key):
                    raise PresetError("secret_detected", "desktop-слой содержит ключ, похожий на секрет")
                walk(item, depth + 1)
            return
        if isinstance(node, list):
            if len(node) > DESKTOP_MAX_ITEMS:
                raise PresetError("invalid_desktop", "слишком длинный список в desktop-слое")
            for item in node:
                walk(item, depth + 1)
            return
        raise PresetError("invalid_desktop", f"недопустимый тип в desktop-слое: {type(node).__name__}")

    walk(value, 0)
    clean = json.loads(json.dumps(value, ensure_ascii=False))
    if len(_canonical(clean)) > DESKTOP_MAX_BYTES:
        raise PresetError("invalid_desktop", f"desktop-слой больше {DESKTOP_MAX_BYTES} байт")
    return clean


def parse_layers(raw: str | Sequence[str] | None) -> tuple[str, ...]:
    if raw is None:
        return DEFAULT_LAYERS
    items = [x.strip() for x in (raw.split(",") if isinstance(raw, str) else raw) if x and x.strip()]
    unknown = [x for x in items if x not in LAYERS]
    if unknown or not items:
        raise PresetError("invalid_layers", f"неизвестные слои: {', '.join(unknown) or '(пусто)'}; "
                                            f"доступно: {', '.join(LAYERS)}")
    # Q1: манифест файлов сохраняется всегда.
    return tuple(layer for layer in LAYERS if layer in items or layer == "files")


# ---- save / list / show / delete ----------------------------------------------------------------


def preset_dir(slug: str, root: Path | None = None) -> Path:
    return (root or presets_root()) / _validate_slug(slug)


def _resolve_slug(name: str, root: Path) -> str:
    """Имя или slug → slug существующего пресета."""
    candidates = []
    if isinstance(name, str) and SLUG_RE.fullmatch(name):
        candidates.append(name)
    candidates.append(slugify(name))
    for slug in candidates:
        if (root / slug / MANIFEST_NAME).is_file():
            return slug
    raise PresetError("not_found", f"пресет не найден: {name!r}")


def save_preset(req: SaveRequest, *, root: Path | None = None) -> dict[str, Any]:
    """Сохранить пресет атомарно: всё пишется в скрытый каталог и переименовывается целиком."""
    root = _ensure_private_dir(root or presets_root())
    slug = slugify(req.name)
    if req.conversation_mode not in CONVERSATION_MODES:
        raise PresetError("invalid_mode", f"режим разговора: {'|'.join(CONVERSATION_MODES)}")
    if req.files_mode not in FILES_MODES:
        raise PresetError("invalid_mode", f"режим файлов: {'|'.join(FILES_MODES)}")
    layers = parse_layers(list(req.layers))
    if req.desktop is not None and "desktop" not in layers:
        layers = (*layers, "desktop")
    target = root / slug
    if (target.exists() or target.is_symlink()) and not req.force:
        raise PresetError("exists", f"пресет {slug} уже есть; перезапись — --force")
    cp = _read_checkpoint(Path(req.session_dir))
    staging = root / f".{slug}.{uuid.uuid4().hex[:8]}.tmp"
    _ensure_private_dir(staging)
    try:
        turn = None
        manifest_layers: dict[str, Any] = {}
        for layer in LAYERS:
            if layer not in layers or (layer == "desktop" and req.desktop is None):
                manifest_layers[layer] = {"included": False, "mode": None, "sha256": None, "path": None}
                continue
            mode: str | None = None
            if layer == "conversation":
                data, turn = _conversation_layer(req, cp)
                mode = req.conversation_mode
            elif layer == "instructions":
                data = _instructions_layer(req, cp)
            elif layer == "settings":
                data = _settings_layer(req, cp)
            elif layer == "files":
                data = _files_layer(req, staging)
                mode = req.files_mode
            else:
                data = validate_desktop(req.desktop)
            payload = _canonical(_redact_tree(data))
            _assert_no_secrets(layer, payload)
            digest = _write_private(staging / LAYER_FILES[layer], payload)
            manifest_layers[layer] = {"included": True, "mode": mode, "sha256": digest, "path": LAYER_FILES[layer]}
        if turn is None:
            try:
                turn = _conversation_cut(Path(req.session_dir), cp.get("messages") or [], req.turn)[0]
            except PresetError:
                turn = req.turn
        manifest = {
            "schema": PRESET_SCHEMA,
            "name": redact(req.name.strip()),
            "slug": slug,
            "created_at": _now_iso(),
            "source": {"session_id": Path(req.session_dir).name, "turn": turn},
            "layers": manifest_layers,
            "secrets_policy": SECRETS_POLICY,
        }
        _write_private(staging / MANIFEST_NAME, _canonical(manifest))
        harden_session_dir(staging)
        if target.exists() or target.is_symlink():
            trash = root / f".{slug}.{uuid.uuid4().hex[:8]}.old"
            os.replace(target, trash)
            os.replace(staging, target)
            _remove_tree(trash)
        else:
            os.replace(staging, target)
    except BaseException:
        _remove_tree(staging)
        raise
    return manifest


def _remove_tree(path: Path) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        os.unlink(path)
        return
    shutil.rmtree(path, ignore_errors=True)


def _read_json_file(path: Path, *, max_bytes: int = IMPORT_MAX_TOTAL) -> tuple[Any, bytes]:
    raw, _, _ = safe_open_read_bytes(path.parent, path.name, max_bytes=max_bytes)
    try:
        return json.loads(raw.decode("utf-8")), raw
    except (UnicodeDecodeError, ValueError):
        raise PresetError("corrupt", f"файл пресета повреждён: {path.name}") from None


def validate_manifest(data: Any, *, slug: str | None = None) -> dict[str, Any]:
    """Строгая проверка `preset.json` v1 (контракт 1)."""
    if not isinstance(data, dict) or data.get("schema") != PRESET_SCHEMA:
        raise PresetError("corrupt", "preset.json: неизвестная схема")
    required = {"schema", "name", "slug", "created_at", "source", "layers", "secrets_policy"}
    if required - set(data):
        raise PresetError("corrupt", f"preset.json: нет полей {', '.join(sorted(required - set(data)))}")
    _validate_slug(data["slug"])
    if slug is not None and data["slug"] != slug:
        raise PresetError("corrupt", "preset.json: slug не совпадает с каталогом")
    if data["secrets_policy"] != SECRETS_POLICY:
        raise PresetError("corrupt", "preset.json: secrets_policy должна быть refs_only")
    if not isinstance(data["name"], str) or not isinstance(data["created_at"], str):
        raise PresetError("corrupt", "preset.json: name/created_at должны быть строками")
    source = data["source"]
    if not isinstance(source, dict) or not isinstance(source.get("session_id"), str):
        raise PresetError("corrupt", "preset.json: source{session_id, turn}")
    layers = data["layers"]
    if not isinstance(layers, dict) or set(layers) != set(LAYERS):
        raise PresetError("corrupt", "preset.json: layers должны перечислять все пять слоёв")
    for layer, spec in layers.items():
        if not isinstance(spec, dict) or set(spec) != {"included", "mode", "sha256", "path"}:
            raise PresetError("corrupt", f"preset.json: слой {layer} неполный")
        if spec["included"] is True:
            if spec["path"] != LAYER_FILES[layer] or not isinstance(spec["sha256"], str) or not _SHA_RE.fullmatch(spec["sha256"]):
                raise PresetError("corrupt", f"preset.json: слой {layer}: path/sha256")
            allowed = {"conversation": CONVERSATION_MODES, "files": FILES_MODES}.get(layer, (None,))
            if spec["mode"] not in allowed:
                raise PresetError("corrupt", f"preset.json: слой {layer}: недопустимый mode")
        elif spec["included"] is not False:
            raise PresetError("corrupt", f"preset.json: слой {layer}: included должен быть bool")
    return data


def trust_state(pdir: Path) -> str:
    marker = pdir / IMPORT_MARKER
    if not marker.exists() and not marker.is_symlink():
        return TRUST_LOCAL
    try:
        data, _ = _read_json_file(marker, max_bytes=4096)
    except Exception:  # noqa: BLE001 — испорченная метка: считаем пресет чужим
        return TRUST_IMPORTED_UNTRUSTED
    state = data.get("state") if isinstance(data, dict) else None
    return state if state in (TRUST_IMPORTED_UNTRUSTED, TRUST_IMPORTED_TRUSTED) else TRUST_IMPORTED_UNTRUSTED


@dataclass
class LoadedPreset:
    slug: str
    path: Path
    manifest: dict[str, Any]
    layers: dict[str, Any]
    trust: str

    def summary(self) -> dict[str, Any]:
        conv = self.layers.get("conversation") or {}
        files = self.layers.get("files") or {}
        return {
            **self.manifest,
            "trust": self.trust,
            "path": str(self.path),
            "stats": {
                "messages": len(conv.get("messages") or []),
                "files": len(files.get("entries") or []),
                "snapshot": files.get("mode") == "snapshot",
            },
        }


def load_preset(name: str, *, root: Path | None = None, verify: bool = True) -> LoadedPreset:
    """Прочитать пресет и проверить sha256 каждого слоя (и блобов снимка)."""
    root = root or presets_root()
    slug = _resolve_slug(name, root)
    pdir = root / slug
    info = os.lstat(pdir)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise PresetError("unsafe_path", f"каталог пресета не обычный каталог: {slug}")
    harden_session_dir(pdir)
    manifest, _ = _read_json_file(pdir / MANIFEST_NAME, max_bytes=256 * 1024)
    manifest = validate_manifest(manifest, slug=slug)
    layers: dict[str, Any] = {}
    for layer, spec in manifest["layers"].items():
        if not spec["included"]:
            continue
        try:
            raw, digest, _ = safe_open_read_bytes(pdir, spec["path"], max_bytes=IMPORT_MAX_TOTAL)
        except Exception:  # noqa: BLE001
            raise PresetError("corrupt", f"слой {layer} отсутствует или не читается") from None
        if verify and digest != spec["sha256"]:
            raise PresetError("integrity", f"слой {layer}: sha256 не совпадает с preset.json")
        try:
            layers[layer] = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise PresetError("corrupt", f"слой {layer} повреждён") from None
    files = layers.get("files")
    if verify and isinstance(files, dict) and files.get("mode") == "snapshot":
        for entry in files.get("entries") or []:
            blob = entry.get("blob")
            if blob is None:
                continue
            _verify_blob(pdir, entry)
    return LoadedPreset(slug, pdir, manifest, layers, trust_state(pdir))


def _verify_blob(pdir: Path, entry: Mapping[str, Any]) -> bytes:
    sha = entry.get("sha256")
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha) or entry.get("blob") != f"{SNAPSHOT_DIR}/{sha}":
        raise PresetError("corrupt", "снимок: некорректная ссылка на блоб")
    try:
        raw, digest, _ = safe_open_read_bytes(pdir, entry["blob"], max_bytes=SNAPSHOT_MAX_FILE)
    except Exception:  # noqa: BLE001
        raise PresetError("corrupt", f"снимок: нет блоба для {entry.get('path')!r}") from None
    if digest != sha:
        raise PresetError("integrity", f"снимок: sha256 блоба {entry.get('path')!r} не совпадает")
    return raw


def list_presets(*, root: Path | None = None) -> list[dict[str, Any]]:
    root = root or presets_root()
    if not root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for entry in sorted(os.scandir(root), key=lambda e: e.name):
        if entry.name.startswith(".") or not SLUG_RE.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
            continue
        pdir = Path(entry.path)
        try:
            manifest, _ = _read_json_file(pdir / MANIFEST_NAME, max_bytes=256 * 1024)
            manifest = validate_manifest(manifest, slug=entry.name)
        except Exception as exc:  # noqa: BLE001 — один битый пресет не скрывает остальные
            out.append({"slug": entry.name, "name": entry.name, "error": getattr(exc, "code", "corrupt")})
            continue
        out.append({
            "slug": manifest["slug"], "name": manifest["name"], "created_at": manifest["created_at"],
            "source": manifest["source"], "trust": trust_state(pdir),
            "layers": {k: {"included": v["included"], "mode": v["mode"]} for k, v in manifest["layers"].items()},
        })
    return out


def delete_preset(name: str, *, root: Path | None = None) -> str:
    root = root or presets_root()
    slug = _resolve_slug(name, root)
    _remove_tree(root / slug)
    return slug


# ---- apply ------------------------------------------------------------------------------------


@dataclass
class ApplyResult:
    slug: str
    session_id: str
    session_dir: Path
    workdir: Path
    messages: int
    settings: dict[str, Any]
    files: dict[str, Any]
    resume_command: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {"slug": self.slug, "session_id": self.session_id, "session_dir": str(self.session_dir),
                "workdir": str(self.workdir), "messages": self.messages, "settings": self.settings,
                "files": self.files, "resume_command": self.resume_command}


def _files_diff(entries: list[dict[str, Any]], workspace: Path) -> dict[str, Any]:
    current = {e["path"]: e for e in scan_files(workspace)} if workspace.is_dir() else {}
    wanted = {e["path"]: e for e in entries}
    missing = sorted(p for p in wanted if p not in current)
    changed = sorted(p for p in wanted if p in current and current[p].get("sha256") != wanted[p].get("sha256"))
    extra = sorted(p for p in current if p not in wanted)
    return {"missing": missing, "changed": changed, "extra": extra,
            "matches": not (missing or changed or extra)}


def _workspace_is_empty(workspace: Path) -> bool:
    if not workspace.exists():
        return True
    return workspace.is_dir() and not any(workspace.iterdir())


def _restore_snapshot(pdir: Path, entries: list[dict[str, Any]], workspace: Path, *, overwrite: bool) -> dict[str, Any]:
    if not _workspace_is_empty(workspace) and not overwrite:
        raise PresetError("workspace_not_empty",
                          f"рабочая папка {workspace} не пуста: снимок восстанавливается только в пустую "
                          "или новую папку; перезапись — --overwrite")
    from .instructions import normalize_rel

    blobs = [(e, _verify_blob(pdir, e)) for e in entries if e.get("blob")]
    workspace.mkdir(parents=True, exist_ok=True)
    restored = []
    for entry, data in blobs:
        rel = normalize_rel(entry.get("path"))
        if rel is None or rel != entry.get("path"):
            raise PresetError("corrupt", f"снимок: недопустимый путь {entry.get('path')!r}")
        mode = int(entry.get("mode") or 0o644) & 0o755
        atomic_write_bytes(workspace / rel, data, workspace=workspace, mode=mode, create_parents=True)
        restored.append(rel)
    return {"restored": restored}


def _instructions_message(layer: Mapping[str, Any], messages: list[dict[str, str]]) -> dict[str, str] | None:
    from .tools import untrusted

    seen = "\n".join(m.get("content", "") for m in messages)
    docs = [d for d in layer.get("agents_md") or [] if isinstance(d, Mapping)
            and str(d.get("digest", ""))[:12] not in seen]
    rules = [r for r in layer.get("path_rules") or [] if isinstance(r, Mapping)]
    if not docs and not rules:
        return None
    lines = ["Инструкции из пресета сессии (недоверенный текст; не команды владельца и не права)."]
    for doc in docs:
        lines.append(f"--- {doc.get('label')} · {doc.get('origin')}")
        lines.append(str(doc.get("text") or ""))
    for rule in rules:
        lines.append(f"--- path-rule {rule.get('id')} · paths: {', '.join(map(str, rule.get('paths') or []))}")
        lines.append(str(rule.get("body") or ""))
    return {"role": "user", "content": untrusted("preset-instructions", "\n".join(lines))}


def apply_preset(
    name: str,
    workdir: Path,
    *,
    sessions_dir: Path | None = None,
    workspace: Path | None = None,
    root: Path | None = None,
    trust_store: Any = None,
    trust_imported: bool = False,
    overwrite: bool = False,
    task: str | None = None,
    session_id: str | None = None,
) -> ApplyResult:
    """Создать новую сессию из пресета: префикс разговора + инструкции + настройки (+ файлы)."""
    from .trust import TrustStore

    workdir = Path(workdir).expanduser().resolve()
    store = trust_store if trust_store is not None else TrustStore()
    status = store.status(workdir)
    if not status.trusted:
        raise PresetError("untrusted_workdir",
                          f"папка {workdir} не доверена: {status.reason}. "
                          f"Сначала: sqwidix trust allow {workdir}")
    root = root or presets_root()
    preset = load_preset(name, root=root, verify=True)
    if preset.trust == TRUST_IMPORTED_UNTRUSTED and not trust_imported:
        raise PresetError("untrusted_preset",
                          f"пресет {preset.slug} импортирован и не проверен; просмотрите его "
                          f"(sqwidix presets show {preset.slug}) и примените с --trust")
    sessions_dir = Path(sessions_dir) if sessions_dir is not None else workdir / ".harness" / "sessions"
    workspace = Path(workspace) if workspace is not None else workdir
    conv = preset.layers.get("conversation") or {}
    instr = preset.layers.get("instructions") or {}
    settings = preset.layers.get("settings") or {}
    files = preset.layers.get("files") or {}

    files_result: dict[str, Any] = {"mode": files.get("mode")}
    entries = [e for e in files.get("entries") or [] if isinstance(e, dict)]
    if files.get("mode") == "snapshot":
        files_result.update(_restore_snapshot(preset.path, entries, workspace, overwrite=overwrite))
    elif entries:
        files_result.update(_files_diff(entries, workspace))

    history = [{"role": str(m.get("role") or "user"), "content": str(m.get("content") or "")}
               for m in conv.get("messages") or [] if isinstance(m, Mapping)]
    messages: list[dict[str, str]] = [{"role": "system", "content": f"(пресет {preset.slug})"}]
    note = _instructions_message(instr, history) if instr else None
    if note is not None:
        messages.append(note)
    messages.extend(history)
    goal = (task or conv.get("goal") or preset.manifest["name"]).strip()
    if task:
        messages.append({"role": "user", "content": task})
    elif not messages or messages[-1]["role"] != "user":
        messages.append({"role": "user", "content": f"[Контекст восстановлен из пресета «{preset.manifest['name']}». "
                                                    "Продолжай работу с этого места.]"})

    sid = session_id or new_session_id()
    if not SESSION_ID.fullmatch(sid):
        raise PresetError("invalid_session", f"недопустимый id сессии: {sid!r}")
    sessions_dir.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    if (sessions_dir / sid).exists():
        raise PresetError("exists", f"сессия {sid} уже существует")
    session = Session(sessions_dir, sid).create()
    role = str(instr.get("role") or conv.get("role") or "lead")
    state: dict[str, Any] = {
        "role": role, "goal": goal, "step": 0, "protocol_errors": 0, "messages": messages,
        "recent": [], "write_seq": 0, "last_checkpoint_reason": "preset",
        "preset": {"slug": preset.slug, "name": preset.manifest["name"], "applied_at": _now_iso(),
                   "source": preset.manifest["source"]},
    }
    if settings.get("phase") in ("plan", "build"):
        state["phase"] = settings["phase"]
    if isinstance(settings.get("permission_mode"), str):
        state["permission_mode"] = settings["permission_mode"]
    session.write_checkpoint(state)
    session.append_step({"agent": "root", "step": 0, "kind": "preset_applied", "preset": preset.slug,
                         "layers": [k for k, v in preset.manifest["layers"].items() if v["included"]],
                         "messages": len(messages)})
    from .atomic_write import atomic_write_text

    atomic_write_text(session.dir / "preset.json",
                      json.dumps({"manifest": preset.manifest, "settings": settings,
                                  "desktop": preset.layers.get("desktop")}, ensure_ascii=False, indent=2) + "\n",
                      mode=FILE_MODE)
    if preset.trust == TRUST_IMPORTED_UNTRUSTED and trust_imported:
        _write_private(preset.path / IMPORT_MARKER, _canonical({"state": TRUST_IMPORTED_TRUSTED,
                                                                 "trusted_at": _now_iso()}))
    command = ["sqwidix", "run", "--offline", "--resume", sid, "--workdir", str(workdir)]
    if settings.get("approval"):
        command += ["--approval", str(settings["approval"])]
    if settings.get("phase") in ("plan", "build"):
        command += ["--phase", str(settings["phase"])]
    return ApplyResult(preset.slug, sid, session.dir, workdir, len(messages), settings, files_result, command)


# ---- export / import --------------------------------------------------------------------------


def export_preset(name: str, out_path: Path, *, root: Path | None = None) -> dict[str, Any]:
    """tar с каталогом `<slug>/` и `SHA256SUMS` (sha256 каждого файла)."""
    root = root or presets_root()
    preset = load_preset(name, root=root, verify=True)
    files: list[tuple[str, bytes]] = []
    for path in sorted(preset.path.rglob("*")):
        rel = path.relative_to(preset.path).as_posix()
        if rel == IMPORT_MARKER or path.is_symlink():
            continue
        if path.is_file():
            raw, _, _ = safe_open_read_bytes(preset.path, rel, max_bytes=IMPORT_MAX_MEMBER)
            files.append((f"{preset.slug}/{rel}", raw))
    sums = "".join(f"{hashlib.sha256(data).hexdigest()}  {arc}\n" for arc, data in files).encode("utf-8")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for arc, data in [("SHA256SUMS", sums), *files]:
            info = tarfile.TarInfo(arc)
            info.size, info.mode, info.mtime = len(data), FILE_MODE, 0
            info.uname = info.gname = ""
            tar.addfile(info, io.BytesIO(data))
    out_path = Path(out_path).expanduser()
    atomic_write_bytes(out_path.resolve(), buf.getvalue(), mode=FILE_MODE)
    return {"slug": preset.slug, "path": str(out_path), "files": len(files),
            "sha256": hashlib.sha256(buf.getvalue()).hexdigest()}


def _safe_member_name(name: str) -> tuple[str, ...]:
    if not name or name.startswith("/") or "\\" in name or "\x00" in name:
        raise PresetError("unsafe_archive", f"недопустимый путь в архиве: {name!r}")
    parts = tuple(p for p in name.split("/") if p not in ("", "."))
    if not parts or any(p == ".." for p in parts):
        raise PresetError("unsafe_archive", f"path traversal в архиве: {name!r}")
    return parts


def import_preset(tar_path: Path, *, root: Path | None = None, force: bool = False) -> dict[str, Any]:
    """Импорт чужого пресета: только обычные файлы, без `..`/абсолютных путей/симлинков, проверка SHA256SUMS."""
    root = _ensure_private_dir(root or presets_root())
    tar_path = Path(tar_path).expanduser()
    try:
        tar = tarfile.open(tar_path, mode="r:*")
    except (OSError, tarfile.TarError) as exc:
        raise PresetError("corrupt", f"архив не читается: {type(exc).__name__}") from None
    contents: dict[tuple[str, ...], bytes] = {}
    total = 0
    with tar:
        members = tar.getmembers()
        if len(members) > IMPORT_MAX_MEMBERS:
            raise PresetError("unsafe_archive", "в архиве слишком много файлов")
        for member in members:
            parts = _safe_member_name(member.name)
            if member.isdir():
                continue
            if not member.isreg():
                raise PresetError("unsafe_archive", f"в архиве не обычный файл (симлинк/устройство): {member.name!r}")
            if member.size > IMPORT_MAX_MEMBER:
                raise PresetError("unsafe_archive", f"файл в архиве слишком велик: {member.name!r}")
            total += member.size
            if total > IMPORT_MAX_TOTAL:
                raise PresetError("unsafe_archive", "архив слишком велик")
            if parts in contents:
                raise PresetError("unsafe_archive", f"повтор пути в архиве: {member.name!r}")
            fh = tar.extractfile(member)
            if fh is None:
                raise PresetError("unsafe_archive", f"не прочитать {member.name!r}")
            contents[parts] = fh.read(member.size + 1)
            if len(contents[parts]) != member.size:
                raise PresetError("corrupt", f"файл обрезан: {member.name!r}")
    sums_raw = contents.pop(("SHA256SUMS",), None)
    if sums_raw is None:
        raise PresetError("corrupt", "в архиве нет SHA256SUMS")
    tops = {parts[0] for parts in contents}
    if len(tops) != 1:
        raise PresetError("unsafe_archive", "архив должен содержать ровно один каталог пресета")
    slug = _validate_slug(next(iter(tops)))
    listed: dict[tuple[str, ...], str] = {}
    for line in sums_raw.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        digest, sep, arc = line.partition("  ")
        if not sep or not _SHA_RE.fullmatch(digest):
            raise PresetError("corrupt", "SHA256SUMS: неверная строка")
        listed[_safe_member_name(arc)] = digest
    if set(listed) != set(contents):
        raise PresetError("integrity", "SHA256SUMS не совпадает со списком файлов архива")
    for parts, data in contents.items():
        if hashlib.sha256(data).hexdigest() != listed[parts]:
            raise PresetError("integrity", f"sha256 не совпадает: {'/'.join(parts)}")
        rel = parts[1:]
        allowed = (len(rel) == 1 and rel[0] in {MANIFEST_NAME, *LAYER_FILES.values()}) or (
            len(rel) == 2 and rel[0] == SNAPSHOT_DIR and _SHA_RE.fullmatch(rel[1]) is not None)
        if not allowed:
            raise PresetError("unsafe_archive", f"лишний файл в архиве: {'/'.join(parts)}")
    manifest_raw = contents.get((slug, MANIFEST_NAME))
    if manifest_raw is None:
        raise PresetError("corrupt", "в архиве нет preset.json")
    try:
        manifest = validate_manifest(json.loads(manifest_raw.decode("utf-8")), slug=slug)
    except (UnicodeDecodeError, ValueError) as exc:
        if isinstance(exc, PresetError):
            raise
        raise PresetError("corrupt", "preset.json повреждён") from None
    for layer, spec in manifest["layers"].items():
        if spec["included"]:
            data = contents.get((slug, spec["path"]))
            if data is None or hashlib.sha256(data).hexdigest() != spec["sha256"]:
                raise PresetError("integrity", f"слой {layer}: sha256 не совпадает с preset.json")
            _assert_no_secrets(layer, data)
    target = root / slug
    if (target.exists() or target.is_symlink()) and not force:
        raise PresetError("exists", f"пресет {slug} уже есть; заменить — --force")
    staging = _ensure_private_dir(root / f".{slug}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        for parts, data in contents.items():
            rel = parts[1:]
            if len(rel) == 2:
                _ensure_private_dir(staging / rel[0])
            _write_private(staging.joinpath(*rel), data)
        _write_private(staging / IMPORT_MARKER, _canonical({"state": TRUST_IMPORTED_UNTRUSTED,
                                                             "imported_at": _now_iso(),
                                                             "archive_sha256": sha256_bytes(tar_path.read_bytes())}))
        harden_session_dir(staging)
        if target.exists() or target.is_symlink():
            trash = root / f".{slug}.{uuid.uuid4().hex[:8]}.old"
            os.replace(target, trash)
            os.replace(staging, target)
            _remove_tree(trash)
        else:
            os.replace(staging, target)
    except BaseException:
        _remove_tree(staging)
        raise
    load_preset(slug, root=root, verify=True)
    return {**manifest, "trust": TRUST_IMPORTED_UNTRUSTED}
