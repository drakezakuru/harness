"""Правила опасного (контракт, раздел 3), секретов и режима подтверждений (approval-gate).

Базовая политика (harness-oss-and-distribution.md §8): промпт action-first, а «циферблат»
режима `ultra`/`careful` управляет только approval-gate. Разрушительные действия и работа с
секретами — жёсткий пол SAFETY и подтверждаются в обоих режимах, независимо от dial.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from harness.actions import Action

APPROVAL_MODES: frozenset[str] = frozenset({"ultra", "careful", "smart", "always", "never"})

MODE_PROMPT_HINT: dict[str, str] = {
    "ultra": "Режим ultra: действуй инициативно, рутину решай сам, не переспрашивай; разрушительные действия и работа с секретами всё равно требуют подтверждения владельца.",
    "careful": "Режим careful: предлагай план и запрашивай подтверждение перед каждым изменяющим действием; без согласия владельца состояние не меняй.",
    "smart": "Режим smart: рутину решай сам, спрашивай только про опасные действия.",
    "always": "Режим always: запрашивай подтверждение перед любым действием, кроме чтения.",
    "never": "Режим never: действуй без подтверждений — только для автоматических прогонов.",
}

SECRET_COMPONENTS = frozenset({".env", ".npmrc", ".netrc", ".htpasswd", ".git-credentials", "credentials", "secret", "secrets"})
SECRET_PREFIXES = (".env.", "id_rsa", "id_ed25519", "id_dsa", "id_ecdsa")
SECRET_SUFFIXES = (".pem", ".p12", ".pfx", ".key")

DANGEROUS_LABEL = re.compile(
    r"delete|remove|destroy|drop|erase|buy|purchase|pay|checkout|order|subscribe|publish|post\b|submit|confirm|"
    r"удал|купить|оплат|заказ|опублик|отправ|подтверд",
    re.IGNORECASE,
)
DANGEROUS_TEXT = re.compile(
    r"\brm\s+-[a-z]*[rf]|\bgit\s+push\b|\bgit\s+reset\s+--hard|\bdrop\s+(table|database)\b|\btruncate\s+table\b|"
    r"\bsudo\b|\bmkfs\b|\bdd\s+if=|(curl|wget)[^|\n]*\|\s*(ba)?sh|\bchmod\s+-R\b|>\s*/dev/sd|"
    r"\bkillall\b|\bpkill\s+-9|\b(terraform|pulumi)\s+destroy\b",
    re.IGNORECASE,
)

_SECRET_PATTERNS = [
    re.compile(r"\b(sk|pk|rk)-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{16,}"),
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{30,}\b"),  # токен Telegram-бота
    re.compile(r"(?i)\b(api[_-]?key|secret|token|password)\b\s*[:=]\s*[\"']?[^\s\"']{8,}"),
]


def redact(text: str) -> str:
    """Вырезать распознаваемые секреты. Шаблонное: полной гарантии нет, это страховка, а не защита."""
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[секрет вырезан]", text)
    return text


def contains_secret(value: str) -> bool:
    """Похоже ли значение на секрет (ключ, токен, пароль). Консервативная шаблонная проверка."""
    return any(pattern.search(value) for pattern in _SECRET_PATTERNS)


def looks_like_secret_path(path: str) -> bool:
    """Путь к файлу/каталогу секретов по имени компонента (кроссплатформенно)."""
    for part in re.split(r"[/\\]", path):
        low = part.lower().rstrip(".:")
        if not low:
            continue
        if low in SECRET_COMPONENTS or low.startswith(SECRET_PREFIXES) or low.endswith(SECRET_SUFFIXES):
            return True
    return False


def secret_reason(action: Action, workspace: Path) -> str | None:
    """Почему действие работает с секретами (причина для журнала) или `None`.

    Жёсткий пол безопасности: срабатывает в любом режиме, включая `ultra`.
    """
    p = action.params
    if action.type in {"read", "write"} and looks_like_secret_path(str(p.get("path", ""))):
        return "работа с файлом секретов"
    for value in p.values():
        if isinstance(value, str) and contains_secret(value):
            return "секрет в параметрах действия"
    return None


def outside_workspace(path: str, workspace: Path) -> bool:
    root = workspace.resolve()
    target = (root / path).resolve() if not os.path.isabs(path) else Path(path).resolve()
    return target != root and root not in target.parents


def danger_reason(action: Action, workspace: Path) -> str | None:
    """Почему действие опасное (текст для журнала) или `None`."""
    t, p = action.type, action.params
    if t == "write" and outside_workspace(str(p.get("path", "")), workspace):
        return "запись вне рабочей папки"
    if t == "browser_click":
        label = str(p.get("label", "")) or str(p.get("selector", ""))
        if DANGEROUS_LABEL.search(label):
            return f"опасная подпись клика: {label[:60]}"
    if t == "browser_type" and DANGEROUS_TEXT.search(str(p.get("text", ""))):
        return "опасная команда в тексте ввода"
    if t == "write" and DANGEROUS_TEXT.search(str(p.get("content", ""))) and str(p.get("path", "")).endswith((".sh", ".bash", ".yml", ".yaml")):
        return "опасная команда в исполняемом файле"
    return None


READ_ONLY_ACTIONS = frozenset({"read", "search_files", "browser_screenshot", "web_search", "web_fetch", "wait_children"})


def guard_reason(action: Action, workspace: Path) -> str | None:
    """Жёсткий пол SAFETY: разрушительное действие или работа с секретами. Не зависит от режима."""
    return danger_reason(action, workspace) or secret_reason(action, workspace)


def needs_confirmation(mode: str, action: Action, danger: str | None, secret: str | None = None) -> str | None:
    """Причина вопроса владельцу или `None`.

    Режим — это «циферблат» approval-gate, а не basic safety:
    - `ultra`: рутину решает агент сам; подтверждается только жёсткий пол (destroy/секреты);
    - `careful`: подтверждается любое изменяющее действие, плюс жёсткий пол;
    - `smart`/`always` — легаси-псевдонимы прежней политики; `never` — легаси full-auto.
    """
    guard = danger or secret
    if mode == "never":
        return None
    if mode in {"smart", "ultra"}:
        return guard
    if mode in {"always", "careful"}:
        if action.type in READ_ONLY_ACTIONS:
            return guard
        return guard or f"режим {mode}"
    return None
