"""S138-03: capability-манифест и consent-гейт для внешних плагин-пакетов.

Допустимые capability ids фиксированы и ровно четыре: ``tools.override``,
``network.egress``, ``fs.write``, ``hooks.install``. Всё остальное — неизвестная
capability: ``capability_unknown``, установка отклоняется (fail-closed).

Версия 0.1.4.0.2 не загружает внешний код: capabilities — декларации манифеста,
а не runtime-перехват. Consent-гейт проверяет, что пользователь явно покрыл все
capabilities пакета; согласие привязано к ``sha256`` архива и пишется в
``.harness/plugin-consents.json`` (0600, атомарная запись, без symlink).
Повторная установка с другим sha требует нового согласия.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .atomic_write import atomic_write_text
from .plugins import PLUGIN_ID_RE, PluginError
from .port import ToolError

# Порядок — канонический: в таком виде capabilities пишутся в отчёт, store и
# сообщение об отсутствующем согласии.
CAPABILITIES: tuple[str, ...] = ("tools.override", "network.egress", "fs.write", "hooks.install")
_CAPABILITY_SET = frozenset(CAPABILITIES)
_CAPABILITY_ORDER = {capability: index for index, capability in enumerate(CAPABILITIES)}

CONSENT_STORE_NAME = "plugin-consents.json"
MAX_CONSENT_STORE_BYTES = 2 * 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$")


class CapabilityError(PluginError):
    """Ошибка capability-манифеста или consent-гейта; `code` — машинный код."""

    def __init__(self, message: str, code: str = "capability_invalid", *, missing: Iterable[str] = ()) -> None:
        super().__init__(message, code)
        self.missing: tuple[str, ...] = tuple(missing)


class CapabilityStoreError(CapabilityError):
    """Store согласий повреждён, недоступен или является symlink — fail-closed."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail, "capability_store_invalid")


def _clean(text: Any, limit: int = 120) -> str:
    """Недоверенная строка для сообщения об ошибке: без управляющих символов, с лимитом."""
    squashed = "".join(ch if ch.isprintable() else "?" for ch in str(text))
    return squashed if len(squashed) <= limit else squashed[: limit - 1] + "…"


def validate_capabilities(value: Any) -> tuple[str, ...]:
    """Проверить список capability ids и вернуть его в каноническом порядке.

    Строка вместо списка, повтор и любой id вне четырёх известных — ошибка:
    неизвестная capability не может быть «проигнорирована» (fail-closed).
    """
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise CapabilityError("capabilities должен быть списком известных capability id")
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise CapabilityError("capability id должен быть строкой")
        if not item.strip():
            raise CapabilityError("capability id не может быть пустым")
        if item not in _CAPABILITY_SET:
            raise CapabilityError(f"неизвестная capability: {_clean(item)}", "capability_unknown")
        if item in seen:
            raise CapabilityError(f"capability повторяется: {item}")
        seen.add(item)
    return tuple(sorted(seen, key=_CAPABILITY_ORDER.__getitem__))


def parse_consent(value: str | Iterable[str] | None) -> tuple[str, ...]:
    """Разобрать consent из CLI-строки ``"tools.override,fs.write"`` или последовательности."""
    if value is None:
        return ()
    if isinstance(value, str):
        raw: list[Any] = [piece.strip() for piece in value.split(",")]
        raw = [piece for piece in raw if piece]
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raise CapabilityError("consent должен быть строкой через запятую или списком capability id")
    return validate_capabilities(raw)


def missing_consent(capabilities: Any, consent: str | Iterable[str] | None) -> tuple[str, ...]:
    """Capabilities пакета, которые не покрыты согласием (в каноническом порядке)."""
    required = validate_capabilities(capabilities)
    granted = set(parse_consent(consent))
    return tuple(capability for capability in required if capability not in granted)


def require_consent(
    capabilities: Any,
    consent: str | Iterable[str] | None,
    *,
    plugin_id: str = "",
) -> tuple[str, ...]:
    """Требовать покрытия всех capabilities пакета; иначе ``capability_consent_required``.

    Сообщение и ``missing`` содержат точный список недостающих ids. Лишние
    известные capabilities в consent допустимы (пользователь дал более широкое
    согласие), неизвестные — по-прежнему ``capability_unknown``.
    """
    required = validate_capabilities(capabilities)
    missing = missing_consent(required, consent)
    if missing:
        subject = f"плагина {_clean(plugin_id, 80)}" if plugin_id else "плагина"
        raise CapabilityError(
            f"для {subject} требуется согласие на capabilities: {', '.join(missing)}",
            "capability_consent_required",
            missing=missing,
        )
    return required


def consent_store_path(workspace: Path | str) -> Path:
    """Путь store согласий проекта: ``<workspace>/.harness/plugin-consents.json``."""
    return Path(workspace) / ".harness" / CONSENT_STORE_NAME


def _validate_plugin_id(plugin_id: Any) -> str:
    if not isinstance(plugin_id, str) or PLUGIN_ID_RE.fullmatch(plugin_id) is None:
        raise CapabilityError(f"недопустимый id плагина: {_clean(plugin_id, 80)}")
    return plugin_id


def _validate_sha256(value: Any) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value.strip().lower()) is None:
        raise CapabilityError("sha256 должен быть 64 hex-символа")
    return value.strip().lower()


def utc_now_iso(now: datetime | None = None) -> str:
    """UTC-время в стабильном виде ``YYYY-MM-DDTHH:MM:SSZ`` (секунды, без микросекунд)."""
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class ConsentRecord:
    """Одно согласие: id, точный sha256 пакета, покрытые capabilities и время."""

    id: str
    sha256: str
    capabilities: tuple[str, ...]
    granted_at: str

    def __post_init__(self) -> None:
        try:
            object.__setattr__(self, "id", _validate_plugin_id(self.id))
            object.__setattr__(self, "sha256", _validate_sha256(self.sha256))
        except CapabilityError as exc:
            raise CapabilityStoreError(f"запись согласия: {exc}") from exc
        try:
            capabilities = validate_capabilities(self.capabilities)
        except CapabilityError as exc:
            raise CapabilityStoreError(f"capabilities в store согласий: {exc}") from exc
        object.__setattr__(self, "capabilities", capabilities)
        if not isinstance(self.granted_at, str) or _TIMESTAMP_RE.fullmatch(self.granted_at) is None:
            raise CapabilityStoreError("granted_at в store согласий должен быть UTC-временем")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConsentRecord:
        if not isinstance(data, Mapping):
            raise CapabilityStoreError("запись согласия должна быть объектом")
        unknown = sorted(set(data) - {"id", "sha256", "capabilities", "granted_at"})
        if unknown:
            raise CapabilityStoreError(f"неизвестные ключи согласия: {', '.join(unknown)}")
        missing = [key for key in ("id", "sha256", "capabilities", "granted_at") if key not in data]
        if missing:
            raise CapabilityStoreError(f"в записи согласия нет полей: {', '.join(missing)}")
        return cls(
            id=data["id"],
            sha256=data["sha256"],
            capabilities=tuple(data["capabilities"]) if isinstance(data["capabilities"], list) else data["capabilities"],
            granted_at=data["granted_at"],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "sha256": self.sha256,
            "capabilities": list(self.capabilities),
            "granted_at": self.granted_at,
        }


def _reject_symlink_or_special(path: Path, *, what: str) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CapabilityStoreError(f"не проверить {what}: {type(exc).__name__}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise CapabilityStoreError(f"{what} — symlink; чтение и запись запрещены")
    if not stat.S_ISREG(info.st_mode):
        raise CapabilityStoreError(f"{what} — не обычный файл")
    return info


def load_consents(path: Path | str) -> dict[str, ConsentRecord]:
    """Прочитать store согласий. Отсутствующий файл — пустой store; symlink/мусор — ошибка."""
    store = Path(path)
    info = _reject_symlink_or_special(store, what="store согласий")
    if info is None:
        return {}
    if info.st_size > MAX_CONSENT_STORE_BYTES:
        raise CapabilityStoreError(f"store согласий больше {MAX_CONSENT_STORE_BYTES} байт")
    try:
        raw = store.read_bytes()
    except OSError as exc:
        raise CapabilityStoreError(f"не прочитать store согласий: {type(exc).__name__}") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CapabilityStoreError(f"store согласий — битый JSON ({type(exc).__name__})") from exc
    if not isinstance(payload, dict):
        raise CapabilityStoreError("store согласий должен быть объектом")
    unknown = sorted(set(payload) - {"version", "consents"})
    if unknown:
        raise CapabilityStoreError(f"неизвестные ключи store согласий: {', '.join(unknown)}")
    if payload.get("version", 1) != 1:
        raise CapabilityStoreError(f"неизвестная версия store согласий: {payload.get('version')!r}")
    items = payload.get("consents", [])
    if not isinstance(items, list):
        raise CapabilityStoreError("в store согласий отсутствует массив consents")
    records: dict[str, ConsentRecord] = {}
    for item in items:
        record = ConsentRecord.from_dict(item)
        if record.id in records:
            raise CapabilityStoreError(f"в store согласий повторяется id {record.id}")
        records[record.id] = record
    return records


def save_consents(path: Path | str, records: Mapping[str, ConsentRecord]) -> None:
    """Атомарно записать store (0600). Неизменённые записи сохраняются, порядок стабилен."""
    store = Path(path)
    body = {
        "version": 1,
        "consents": [records[key].to_dict() for key in sorted(records)],
    }
    text = json.dumps(body, ensure_ascii=False, indent=2) + "\n"
    try:
        atomic_write_text(store, text, encoding="utf-8", mode=0o600, create_parents=True)
    except ToolError as exc:
        raise CapabilityStoreError(f"не записать store согласий: {exc}") from exc
    except OSError as exc:
        raise CapabilityStoreError(f"не записать store согласий: {type(exc).__name__}") from exc


def find_consent(path: Path | str, plugin_id: str, sha256: str) -> ConsentRecord | None:
    """Найти согласие именно для этой пары id+sha256; другой sha — другое согласие."""
    record = load_consents(path).get(_validate_plugin_id(plugin_id))
    if record is None:
        return None
    return record if record.sha256 == _validate_sha256(sha256) else None


def grant_consent(
    path: Path | str,
    plugin_id: str,
    sha256: str,
    capabilities: Any,
    *,
    now: datetime | None = None,
) -> ConsentRecord:
    """Записать согласие на точный sha256 пакета; запись с тем же id заменяется."""
    record = ConsentRecord(
        id=plugin_id,
        sha256=sha256,
        capabilities=validate_capabilities(capabilities),
        granted_at=utc_now_iso(now),
    )
    records = load_consents(path)
    records[record.id] = record
    save_consents(path, records)
    return record


# --- H08-S01-05: Update-diff consent ---

_SCRIPT_EXTENSIONS: frozenset[str] = frozenset({
    ".py", ".sh", ".bash", ".zsh", ".ksh", ".js", ".mjs", ".cjs", ".ts",
    ".rb", ".pl", ".php", ".ps1", ".bat", ".cmd", ".exe",
})


def is_executable_script_file(rel_path: str, content: bytes = b"") -> bool:
    """Return True if a plugin file is an executable script by extension or shebang."""
    lower = rel_path.casefold()
    if any(lower.endswith(ext) for ext in _SCRIPT_EXTENSIONS):
        return True
    return content.startswith(b"#!")


@dataclass(frozen=True)
class UpdateConsentDiff:
    """Security-surface diff between an installed plugin and a candidate update."""

    requires_reconsent: bool
    reasons: tuple[str, ...] = ()
    capabilities_changed: bool = False
    hooks_changed: bool = False
    mcp_changed: bool = False
    scripts_changed: bool = False
    changed_files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "requires_reconsent": self.requires_reconsent,
            "reasons": list(self.reasons),
            "capabilities_changed": self.capabilities_changed,
            "hooks_changed": self.hooks_changed,
            "mcp_changed": self.mcp_changed,
            "scripts_changed": self.scripts_changed,
            "changed_files": list(self.changed_files),
        }


def _file_digest(files: Mapping[str, bytes], rel_path: str | None) -> str | None:
    if rel_path is None or rel_path not in files:
        return None
    return hashlib.sha256(files[rel_path]).hexdigest()


def compute_update_consent_diff(
    *,
    old_capabilities: Iterable[str],
    old_hooks_path: str | None,
    old_mcp_path: str | None,
    old_files: Mapping[str, bytes],
    new_capabilities: Iterable[str],
    new_hooks_path: str | None,
    new_mcp_path: str | None,
    new_files: Mapping[str, bytes],
) -> UpdateConsentDiff:
    """H08-S01-05: determine whether an extension update requires fresh user consent.

    Re-consent is required iff capabilities, hooks, MCP definitions, or executable
    scripts changed between old and new versions. Docs/metadata-only updates return
    `requires_reconsent=False`.
    """
    old_caps = validate_capabilities(tuple(old_capabilities))
    new_caps = validate_capabilities(tuple(new_capabilities))
    capabilities_changed = old_caps != new_caps

    hooks_changed = (
        old_hooks_path != new_hooks_path
        or _file_digest(old_files, old_hooks_path) != _file_digest(new_files, new_hooks_path)
    )
    mcp_changed = (
        old_mcp_path != new_mcp_path
        or _file_digest(old_files, old_mcp_path) != _file_digest(new_files, new_mcp_path)
    )

    old_scripts = {
        rel: hashlib.sha256(content).hexdigest()
        for rel, content in old_files.items()
        if is_executable_script_file(rel, content)
    }
    new_scripts = {
        rel: hashlib.sha256(content).hexdigest()
        for rel, content in new_files.items()
        if is_executable_script_file(rel, content)
    }
    changed_script_paths = sorted(
        {rel for rel in set(old_scripts) | set(new_scripts) if old_scripts.get(rel) != new_scripts.get(rel)}
    )
    scripts_changed = bool(changed_script_paths)

    reasons: list[str] = []
    changed_files: list[str] = []
    if capabilities_changed:
        reasons.append("capabilities_changed")
    if hooks_changed:
        reasons.append("hooks_changed")
        for path in (old_hooks_path, new_hooks_path):
            if path and path not in changed_files:
                changed_files.append(path)
    if mcp_changed:
        reasons.append("mcp_changed")
        for path in (old_mcp_path, new_mcp_path):
            if path and path not in changed_files:
                changed_files.append(path)
    if scripts_changed:
        reasons.append("scripts_changed")
        for path in changed_script_paths:
            if path not in changed_files:
                changed_files.append(path)

    return UpdateConsentDiff(
        requires_reconsent=bool(reasons),
        reasons=tuple(reasons),
        capabilities_changed=capabilities_changed,
        hooks_changed=hooks_changed,
        mcp_changed=mcp_changed,
        scripts_changed=scripts_changed,
        changed_files=tuple(sorted(changed_files)),
    )


# --- H08-S07-08: Immutable capability ceiling ---


@dataclass(frozen=True)
class CapabilityCeiling:
    """Immutable upper bound of capabilities that child or updated plugin versions may never exceed."""

    allowed: tuple[str, ...]
    plugin_id: str = ""

    def __post_init__(self) -> None:
        normalized = validate_capabilities(tuple(self.allowed))
        object.__setattr__(self, "allowed", normalized)
        if self.plugin_id:
            object.__setattr__(self, "plugin_id", _validate_plugin_id(self.plugin_id))

    def exceeded(self, requested: Iterable[str]) -> tuple[str, ...]:
        """Return requested capabilities that exceed this immutable ceiling (canonical order)."""
        req = validate_capabilities(tuple(requested))
        allowed_set = frozenset(self.allowed)
        return tuple(cap for cap in req if cap not in allowed_set)

    def check(self, requested: Iterable[str], *, plugin_id: str = "") -> tuple[str, ...]:
        """Verify `requested` stays within ceiling; fail-closed with `capability_ceiling_exceeded`."""
        req = validate_capabilities(tuple(requested))
        over = self.exceeded(req)
        if over:
            target = plugin_id or self.plugin_id
            subject = f"плагина {_clean(target, 80)}" if target else "плагина"
            raise CapabilityError(
                f"capabilities {subject} превышают неизменяемый потолок: {', '.join(over)}",
                "capability_ceiling_exceeded",
                missing=over,
            )
        return req

    def narrow(self, subset: Iterable[str]) -> CapabilityCeiling:
        """Return a stricter (or equal) child ceiling; widening is rejected fail-closed."""
        validated = self.check(subset, plugin_id=self.plugin_id)
        return CapabilityCeiling(allowed=validated, plugin_id=self.plugin_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": list(self.allowed),
            **({"plugin_id": self.plugin_id} if self.plugin_id else {}),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CapabilityCeiling:
        if not isinstance(data, Mapping):
            raise CapabilityError("потолок capabilities должен быть объектом")
        raw_allowed = data.get("allowed", ())
        if isinstance(raw_allowed, list):
            raw_allowed = tuple(raw_allowed)
        return cls(
            allowed=raw_allowed,
            plugin_id=str(data.get("plugin_id", "") or ""),
        )


__all__ = [
    "CAPABILITIES",
    "CONSENT_STORE_NAME",
    "MAX_CONSENT_STORE_BYTES",
    "CapabilityCeiling",
    "CapabilityError",
    "CapabilityStoreError",
    "ConsentRecord",
    "UpdateConsentDiff",
    "compute_update_consent_diff",
    "consent_store_path",
    "find_consent",
    "grant_consent",
    "is_executable_script_file",
    "load_consents",
    "missing_consent",
    "parse_consent",
    "require_consent",
    "save_consents",
    "utc_now_iso",
    "validate_capabilities",
]
