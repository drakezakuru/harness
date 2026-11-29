"""L1-3B: авто-allow — безопасные операции идут без вопроса, разрушительные — никогда.

Автопилот запускает агента в режиме авто-одобрения (`opencode run --auto`), где действие по
умолчанию одобряется. Этот модуль — код-уровневая политика поверх авто-режима:

* разрешение по умолчанию НЕ выдаётся: одобряется только операция из явного белого списка;
* разрушительная операция отвергается всегда — проверка `deny` идёт ПЕРВОЙ, поэтому попадание
  инструмента в белый список, широкое правило `*` или прежнее согласие её не снимают (B31);
* неизвестный инструмент не одобряется автоматически (fail-closed): лучше спросить владельца,
  чем выполнить необратимое (B40 — «пустой успех» хуже явного отказа);
* запись разрешена только внутри корня проекта (`ProjectBoundary`), вне корня — отказ;
* оболочка разбирается по сегментам: обёртки (`env`, `command`, `nohup`, `sudo`, `time`, `nice`)
  не прячут разрушительную команду, перенаправление вывода наружу корня — отказ, произвольный
  интерпретатор/скрипт автоматически не одобряется.

Функции чистые: решение объяснимо и не трогает диск.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

from swarmdeck.services.path_boundary import ProjectBoundary

# Инструменты, которые только читают состояние: сеть здесь есть (fetch), но ничего не рушат.
SAFE_TOOLS = frozenset({"read", "list", "glob", "grep", "search", "webfetch", "todowrite", "todoread", "question"})
# Инструменты записи: автоматически одобряются только внутри корня проекта.
WRITE_TOOLS = frozenset({"write", "edit", "patch"})
SHELL_TOOL = "bash"

# Команды-оболочки, которые разрешены к авто-исполнению, если не попали в разрушительные.
SAFE_BASH_COMMANDS = frozenset(
    {
        "ls", "pwd", "cat", "head", "tail", "wc", "grep", "egrep", "fgrep", "rg", "find", "sed", "awk",
        "sort", "uniq", "cut", "tr", "diff", "echo", "printf", "date", "which", "basename", "dirname",
        "realpath", "stat", "file", "tree", "test", "[", "true", "false", "pytest", "ruff", "uv",
        "mkdir", "touch", "cp", "mv", "ln", "git", "python", "python3", "node", "npm", "pnpm", "tsc",
        "go", "cargo",
    }
)
# Разрушительные утилиты: как только слово-команда сегмента совпало — отказ.
DESTRUCTIVE_COMMANDS = frozenset(
    {
        "rm", "rmdir", "unlink", "shred", "dd", "mkfs", "mkswap", "truncate", "fdisk", "parted",
        "wipefs", "chmod", "chown", "chgrp", "kill", "pkill", "killall", "shutdown", "reboot",
        "halt", "poweroff", "userdel", "groupdel", "passwd", "sudo", "doas", "systemctl", "service",
        "crontab", "mount", "umount", "iptables", "nft", "init",
    }
)
# Обёртки, которые не меняют смысл следующей команды: их надо снять до проверки.
WRAPPERS = frozenset({"env", "command", "nohup", "time", "nice", "stdbuf", "setsid", "builtin", "exec"})
# Интерпретаторы: разрешаем только известные безопасные режимы, иначе fail-closed.
INTERPRETERS = frozenset({"python", "python3", "node", "bash", "sh", "perl", "ruby", "php", "make", "pip", "pip3"})
SAFE_MODULES = frozenset({"pytest", "ruff", "compileall", "unittest", "json.tool", "py_compile"})
# Опасные конструкции в любом месте строки (снос истории, in-place, -delete, массовые DML/DDL).
DESTRUCTIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\brm\s+-[a-z]*r", re.IGNORECASE),
    re.compile(r"\bgit\s+(reset\s+--hard|clean\s+-[a-z]*[fd]|checkout\s+--\s|push\b[^\n]*(--force|\s-f\b)|branch\s+-D)",
               re.IGNORECASE),
    re.compile(r"\b(DROP|TRUNCATE)\s+(TABLE|DATABASE|SCHEMA|INDEX)", re.IGNORECASE),
    re.compile(r"\bDELETE\s+FROM\b", re.IGNORECASE),
    re.compile(r"\bUPDATE\s+\w+\s+SET\b", re.IGNORECASE),
    re.compile(r"\bsed\b[^\n]*(-i\b|--in-place)", re.IGNORECASE),
    re.compile(r"\b(find|xargs)\b[^\n]*(?:-delete\b|-exec\s+(?:rm|shred|dd)\b)", re.IGNORECASE),
    re.compile(r">\s*/dev/(sd|nvme|hd|vd)", re.IGNORECASE),
)
# Разделители команд оболочки: каждый сегмент проверяется отдельно.
_SPLIT = re.compile(r"(?:&&|\|\||[;|&\n()])")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=\S*$")
_REDIRECT = re.compile(r"(?:^|\s)(?:>>?|&>)\s*([^\s;|&]+)")
_GIT_GLOBAL_WITH_ARG = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"})


@dataclass(frozen=True)
class ProposedAction:
    """Предложенное действие агента в терминах инструмента и его аргументов (без исполнения)."""

    tool: str
    command: str | None = None
    target: str | None = None


@dataclass(frozen=True)
class Decision:
    """Итог политики: одобрять ли действие автоматически и почему (объяснимо, без значений)."""

    allowed: bool
    reason: str
    rule: str
    destructive: bool = False


def _tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


def _strip_prefix(tokens: list[str]) -> list[str]:
    """Снять env-присваивания и обёртки, не трогая саму команду."""
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if _ENV_ASSIGN.match(token):
            index += 1
            continue
        word = token.rsplit("/", 1)[-1].casefold()
        if word not in WRAPPERS:
            break
        index += 1
        # опции обёрток, которые принимают аргумент
        while index < len(tokens) and tokens[index].startswith("-"):
            option = tokens[index]
            index += 1
            if option in {"-u", "-n", "-c", "-g", "-p", "-o", "-e"} and index < len(tokens):
                index += 1
    return tokens[index:]


def _segments(command: str) -> list[list[str]]:
    return [tokens for segment in _SPLIT.split(command) if (tokens := _strip_prefix(_tokens(segment)))]


def _git_command(tokens: list[str]) -> tuple[str, list[str]] | None:
    if not tokens or tokens[0].rsplit("/", 1)[-1].casefold() != "git":
        return None
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token in _GIT_GLOBAL_WITH_ARG:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token.casefold(), tokens[index + 1:]
    return None


def _redirect_outside(command: str, boundary: ProjectBoundary | None) -> bool:
    for match in _REDIRECT.finditer(command):
        target = match.group(1).strip("\"'")
        if target in {"&1", "&2", "/dev/null"} or target.startswith("&"):
            continue
        if boundary is None:
            return True
        if not boundary.contains(target):
            return True
    return False


def _interpreted_safely(tokens: list[str]) -> bool:
    """Интерпретатор разрешён только для известных безопасных режимов (pytest/ruff/compileall)."""
    if len(tokens) < 2:
        return False
    if tokens[1] in {"--version", "-V"}:
        return True
    if tokens[1] == "-m" and len(tokens) >= 3 and tokens[2] in SAFE_MODULES:
        return True
    if tokens[1] == "-c":
        return False  # произвольный код одной строкой не одобряем
    return False


def destructive_reason(*, command: str | None = None, target: str | None = None,
                       boundary: ProjectBoundary | None = None) -> str | None:
    """Почему действие разрушительно (или None). Проверяется ДО любых белых списков."""
    if command:
        for tokens in _segments(command):
            if not tokens:
                continue
            word = tokens[0].rsplit("/", 1)[-1].casefold()
            base = word.split(".", 1)[0]
            if word in DESTRUCTIVE_COMMANDS or base in DESTRUCTIVE_COMMANDS:
                return f"разрушительная команда «{base}»"
            git = _git_command(tokens)
            if git is not None:
                sub, rest = git
                if sub == "reset" and "--hard" in rest:
                    return "git reset --hard"
                if sub == "clean" and any(flag.startswith("-") and ("f" in flag or "d" in flag) for flag in rest):
                    return "git clean"
                if sub == "push":
                    return "git push"
                if sub == "branch" and any(flag == "-D" for flag in rest):
                    return "git branch -D"
        for pattern in DESTRUCTIVE_PATTERNS:
            if pattern.search(command):
                return "разрушительная конструкция в команде"
        if _redirect_outside(command, boundary):
            return "перенаправление вывода за пределы корня проекта"
    if target is not None:
        lowered = target.casefold()
        if lowered in {"", "/", "~", "$home", "%userprofile%"}:
            return "запись в корень файловой системы"
    return None


def _safe_shell(command: str, boundary: ProjectBoundary | None) -> bool:
    for tokens in _segments(command):
        if not tokens:
            continue
        word = tokens[0].rsplit("/", 1)[-1].casefold()
        base = word.split(".", 1)[0]
        if word in INTERPRETERS or base in INTERPRETERS:
            if not _interpreted_safely(tokens):
                return False
            continue
        if word not in SAFE_BASH_COMMANDS:
            return False
        if word in {"cp", "mv", "ln"}:
            if boundary is None:
                return False
            paths = [token for token in tokens[1:] if not token.startswith("-")]
            if not paths or any(not boundary.contains(path) for path in paths):
                return False
    return True


def decide(action: ProposedAction, *, boundary: ProjectBoundary | None = None) -> Decision:
    """Авто-allow только для безопасного. Разрушительное и неизвестное — отказ."""
    hit = destructive_reason(command=action.command, target=action.target, boundary=boundary)
    if hit is not None:
        return Decision(False, hit, rule="B10", destructive=True)

    if action.tool in SAFE_TOOLS:
        return Decision(True, "безопасное действие из белого списка", rule="B40")

    if action.tool == SHELL_TOOL:
        if not action.command or not _safe_shell(action.command, boundary):
            return Decision(False, "команда оболочки не в белом списке безопасных", rule="B40")
        return Decision(True, "команда оболочки из белого списка безопасных", rule="B40")

    if action.tool in WRITE_TOOLS:
        if boundary is None:
            return Decision(False, "запись без границы проекта не одобряется", rule="B10")
        if action.target is None:
            return Decision(False, "запись без цели не одобряется", rule="B10")
        if not boundary.contains(action.target):
            return Decision(False, "запись за пределами корня проекта запрещена", rule="B10")
        return Decision(True, "запись внутри корня проекта", rule="B10")

    return Decision(False, "неизвестное действие: автоматически не одобряется", rule="B40")


def auto_approved(action: ProposedAction, *, boundary: ProjectBoundary | None = None) -> bool:
    """Удобная булева обёртка для вызывающего кода (автопилот спрашивает «можно без вопроса?»)."""
    return decide(action, boundary=boundary).allowed


__all__ = [
    "DESTRUCTIVE_COMMANDS",
    "DESTRUCTIVE_PATTERNS",
    "SAFE_BASH_COMMANDS",
    "SAFE_TOOLS",
    "WRITE_TOOLS",
    "Decision",
    "ProposedAction",
    "auto_approved",
    "decide",
    "destructive_reason",
]
