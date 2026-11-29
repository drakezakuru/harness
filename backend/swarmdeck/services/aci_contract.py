"""ACI-контракт инструментов in-process агента (как у Hermes, но со своими пределами).

У каждого действия есть `max_result_size_chars` (предел Observation в контексте) и
`execution_timeout` (предел ожидания). Значения задаёт таблица `ACTION_LIMITS`;
действия file/shell могут прислать явное переопределение, которое всегда
ограничивается сверху контрактом. Результат больше предела режется с маркером и
хвостом: агент видит и начало, и конец, но не 10 МБ текста.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any

ACI_DEFAULT_RESULT_CHARS = 20_000
ACI_DEFAULT_TIMEOUT_SEC = 60.0
ACI_MIN_RESULT_CHARS = 512
ACI_MAX_RESULT_CHARS = 200_000
ACI_MIN_TIMEOUT_SEC = 0.1
ACI_MAX_TIMEOUT_SEC = 660.0
TIMEOUT_EXIT_CODE = 124
READ_SAMPLE_BYTES = 256
SEARCH_COLUMN_LIMIT = 200
BASH_FOREGROUND_SEC = 8.0

_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpeg"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"%PDF-", "pdf"),
    (b"PK\x03\x04", "zip"),
    (b"\x7fELF", "elf"),
    (b"\x1f\x8b", "gzip"),
    (b"BM", "bmp"),
    (b"RIFF", "riff"),
    (b"\x00asm", "wasm"),
    (b"OggS", "ogg"),
    (b"\xfd7zXZ\x00", "xz"),
)


@dataclass(frozen=True)
class ToolLimits:
    max_result_size_chars: int = ACI_DEFAULT_RESULT_CHARS
    execution_timeout: float = ACI_DEFAULT_TIMEOUT_SEC


DEFAULT_LIMITS = ToolLimits()
ACTION_LIMITS: dict[str, ToolLimits] = {
    "fetch": ToolLimits(20_000, 30.0),
    "search": ToolLimits(8_000, 30.0),
    "tool": ToolLimits(20_000, 60.0),
    "feed_read": ToolLimits(8_000, 20.0),
    "browser_navigate": ToolLimits(4_000, 30.0),
    "browser_click": ToolLimits(4_000, 30.0),
    "browser_type": ToolLimits(4_000, 30.0),
    "browser_extract": ToolLimits(20_000, 30.0),
    "browser_screenshot": ToolLimits(2_000, 30.0),
    "browser_download": ToolLimits(2_000, 30.0),
    "read_file": ToolLimits(20_000, 20.0),
    "write_file": ToolLimits(2_000, 20.0),
    "edit_file": ToolLimits(2_000, 20.0),
    "bash": ToolLimits(20_000, 130.0),
    "list_dir": ToolLimits(8_000, 15.0),
    "search_files": ToolLimits(12_000, 30.0),
    "patch": ToolLimits(2_000, 20.0),
    "skills_view": ToolLimits(20_000, 15.0),
    "code": ToolLimits(20_000, 60.0),
    "repo_map": ToolLimits(20_000, 20.0),
    "memory_note": ToolLimits(1_000, 10.0),
    "spawn": ToolLimits(2_000, 20.0),
    "wait_children": ToolLimits(4_000, 60.0),
    "ask": ToolLimits(2_000, 10.0),
    "jev.ask": ToolLimits(4_000, 10.0),
    "finish": ToolLimits(8_000, 10.0),
    "draft_finding": ToolLimits(2_000, 20.0),
    "report_update": ToolLimits(2_000, 20.0),
    "save_key": ToolLimits(1_000, 20.0),
    "telegram_action": ToolLimits(8_000, 30.0),
}

_CLASS_KIND = {
    "Fetch": "fetch", "Search": "search", "ToolCall": "tool", "FeedRead": "feed_read",
    "BrowserNavigate": "browser_navigate", "BrowserClick": "browser_click", "BrowserType": "browser_type",
    "BrowserExtract": "browser_extract", "BrowserScreenshot": "browser_screenshot", "BrowserDownload": "browser_download",
    "ReadFile": "read_file", "WriteFile": "write_file", "EditFile": "edit_file", "Bash": "bash",
    "ListDir": "list_dir", "SearchFiles": "search_files", "Patch": "patch", "SkillsView": "skills_view",
    "Code": "code", "RepoMapView": "repo_map",
    "MemoryNote": "memory_note", "Spawn": "spawn", "WaitChildren": "wait_children", "Ask": "ask",
    "JevAsk": "jev.ask", "Finish": "finish", "DraftFinding": "draft_finding", "ReportUpdate": "report_update",
    "SaveKey": "save_key", "TelegramAction": "telegram_action",
}


def action_kind(action_or_kind: Any) -> str:
    if isinstance(action_or_kind, str):
        return action_or_kind
    return _CLASS_KIND.get(type(action_or_kind).__name__, type(action_or_kind).__name__)


def limits_for(action_or_kind: Any) -> ToolLimits:
    """Контракт действия: по имени JSON-действия или по классу. Неизвестное действие получает дефолт."""
    return ACTION_LIMITS.get(action_kind(action_or_kind), DEFAULT_LIMITS)


def effective_limits(
    action_or_kind: Any, *, max_result_size_chars: int = 0, execution_timeout: float = 0.0
) -> ToolLimits:
    """Явные поля агента сужают/расширяют дефолт только внутри жёстких границ контракта."""
    base = limits_for(action_or_kind)
    chars = base.max_result_size_chars if max_result_size_chars == 0 else int(max_result_size_chars)
    chars = min(max(chars, ACI_MIN_RESULT_CHARS), ACI_MAX_RESULT_CHARS)
    seconds = base.execution_timeout if execution_timeout == 0 else float(execution_timeout)
    seconds = min(max(seconds, ACI_MIN_TIMEOUT_SEC), ACI_MAX_TIMEOUT_SEC)
    return ToolLimits(chars, seconds)


def clip_result(text: str, limit: ToolLimits | int, *, label: str = "ACI") -> str:
    """Оставить начало и хвост, между ними — маркер с числом скрытых символов.

    Маркер всегда содержит `[текст усечён]` в конце: старые проверки цикла и агенты
    понимают этот хвост, а длина строки гарантированно <= лимита.
    """
    max_chars = limit.max_result_size_chars if isinstance(limit, ToolLimits) else int(limit)
    if len(text) <= max_chars:
        return text
    if max_chars < 64:
        return text[:max_chars]
    marker = f"\n[{label}: обрезано {len(text) - max_chars} из {len(text)} символов; начало и хвост сохранены]\n"
    suffix = "[текст усечён]"
    budget = max_chars - len(marker) - len(suffix)
    tail = max(1, min(len(text) // 3, budget // 3))
    head = max(1, budget - tail)
    clipped = text[:head] + marker + text[-tail:] + suffix
    return clipped[:max_chars]


def count_lines(data: bytes) -> int:
    if not data:
        return 0
    return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)


def encoding_of(data: bytes) -> str:
    if data.startswith(b"\xff\xfe\x00\x00") or data.startswith(b"\x00\x00\xfe\xff"):
        return "utf-32"
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return "utf-16"
    if data.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    head = data[:READ_SAMPLE_BYTES]
    if b"\x00" in head and len(head) >= 4:
        even, odd = head[0::2], head[1::2]
        if even.count(0) > len(even) // 2 and odd.count(0) == 0:
            return "utf-16-le"
        if odd.count(0) > len(odd) // 2 and even.count(0) == 0:
            return "utf-16-be"
    if b"\x00" in head:
        return "binary"
    return "utf-8"


def magic_of(data: bytes) -> str | None:
    return next((name for prefix, name in _MAGIC if data.startswith(prefix)), None)


def probe_bytes(data: bytes) -> dict[str, Any]:
    """Проба файла для модели: размер, число строк, кодировка, magic bytes, base64-сэмпл."""
    encoding = encoding_of(data)
    magic = magic_of(data)
    binary = magic is not None or encoding == "binary"
    return {
        "size": len(data),
        "lines": count_lines(data),
        "encoding": encoding,
        "magic": magic,
        "binary": binary,
        "sample_base64": base64.b64encode(data[:READ_SAMPLE_BYTES]).decode("ascii"),
        "sample_bytes": min(len(data), READ_SAMPLE_BYTES),
    }


def decode_bytes(data: bytes, encoding: str) -> str:
    """UTF-8/16/32 перекодируются в текст; бинарный файл в текст не превращается."""
    codec = {
        "utf-8": "utf-8", "utf-8-sig": "utf-8-sig", "utf-16": "utf-16",
        "utf-16-le": "utf-16-le", "utf-16-be": "utf-16-be", "utf-32": "utf-32",
    }.get(encoding, "utf-8")
    return data.decode(codec, errors="replace")


def search_repeat_verdict(count: int) -> str:
    """1–2 — обычный поиск, 3 — предупреждение, 4 и дальше — блок (зацикливание)."""
    if count >= 4:
        return "block"
    if count == 3:
        return "warning"
    return "ok"
