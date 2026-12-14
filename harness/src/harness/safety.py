"""Правила опасного (контракт, раздел 3), секретов и режима подтверждений (approval-gate).

Режимы `ultra`/`careful` (и легаси `smart`/`always`) управляют подтверждениями;
разрушительные действия и работа с секретами — жёсткий пол SAFETY и подтверждаются
независимо от режима. Неизвестный или пустой режим работает fail-closed (B1).

Включает детерминированные защитные контуры Z1B-SAFETY-GUARD (0.1.4.1):
- `H08-S04-14`: closed-world secret-dump hold (`_shell_secret_dumps` + `GitHold`);
- `H08-S06-01`: двухстадийный `destructive_command_refusal` (unconditional `Deny` + `Reflect`);
- `H08-S06-08`: защита записи метаданных Git (`.git/config`, `config.worktree`, `commondir`,
  `hooks/`, worktree `gitdir:`, foreign hardlinks `st_nlink > 1`);
- `H08-S08-08`: различение workspace в `~/Documents`/`~/Desktop` и безусловных секретов;
- `H08-S10-01`: строгая привязка постоянных грантов к нормализованной команде+аргументам
  и `neverBlanket` для необратимых команд (без auto `git stash`);
- `H08-S10-05`: единая канонизация путей (`realpath` + nearest existing parent) и разделение
  shell-доступа на read-only `inspect` и `mutate`.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._shell_secret_dumps import (
    DEFAULT_GIT_HOLD,
    DEFAULT_SECRET_DUMP_GUARD,
    RULE_ID_SECRET_DUMP,
    SHELL_SECRET_DUMP_CATEGORIES,
    GitHold,
    SecretDumpHold,
    ShellSecretDumpGuard,
    check_shell_secret_dump,
    is_shell_secret_dump,
)
from .actions import Action
from .policy_rails import normalize_command_text
from .secret_paths import (
    SECRET_COMPONENTS,
    SECRET_PREFIXES,
    SECRET_SUFFIXES,
    is_secret_path,
)

APPROVAL_MODES: frozenset[str] = frozenset({"ultra", "careful"})
LEGACY_APPROVAL_MODES: frozenset[str] = frozenset({"smart", "always"})
TEST_ONLY_APPROVAL_MODES: frozenset[str] = frozenset({"never"})
SELECTABLE_CHAT_MODES: frozenset[str] = APPROVAL_MODES | LEGACY_APPROVAL_MODES

UI_PERMISSION_MODES: frozenset[str] = frozenset({"read_only", "ask", "full"})
READ_ONLY_TOOLS: frozenset[str] = frozenset({"read", "search_files", "grep", "search_text", "skill_view", "code_search",
                                             "code_map", "wait_children", "todo_write", "todo_read"})

MODE_PROMPT_HINT: dict[str, str] = {
    "ultra": "Режим ultra: действуй инициативно, рутину решай сам, не переспрашивай; разрушительные действия и работа с секретами всё равно требуют подтверждения владельца.",
    "careful": "Режим careful: предлагай план и запрашивай подтверждение перед каждым изменяющим действием; без согласия владельца состояние не меняй.",
    "smart": "Режим smart: рутину решай сам, спрашивай только про опасные действия.",
    "always": "Режим always: запрашивай подтверждение перед любым действием, кроме чтения.",
}

DANGEROUS_LABEL = re.compile(
    r"delete|remove|destroy|drop|erase|buy|purchase|pay|checkout|order|subscribe|publish|post\b|submit|confirm|"
    r"удал|купить|оплат|заказ|опублик|отправ|подтверд",
    re.IGNORECASE,
)
DANGEROUS_TEXT = re.compile(
    r"\brm\s+-[a-z]*[rf]|\brm\b[^\n]*(?:--recursive|--force)|\bgit\s+push\b|\bgit\s+reset\s+--hard|"
    r"\bdrop\s+(table|database)\b|\btruncate\s+table\b|\bsudo\b|\bmkfs\b|\bdd\s+if=|"
    r"(curl|wget)[^|\n]*\|\s*(ba)?sh|\bchmod\s+(?:-R|--recursive)\b|>\s*/dev/sd|"
    r"\bkillall\b|\bpkill\s+-9|\b(terraform|pulumi)\s+destroy\b",
    re.IGNORECASE,
)

SHELL_ACTION_TYPES: frozenset[str] = frozenset({"shell", "bash", "run_command", "exec", "command", "terminal"})

_REDACTION_RULES_PATH = Path(__file__).with_name("redaction-rules.json")


def _load_redaction_patterns() -> tuple[tuple[re.Pattern[str], str], ...]:
    data = json.loads(_REDACTION_RULES_PATH.read_text(encoding="utf-8"))
    default_repl = str(data.get("replacement", "[секрет вырезан]"))
    compiled: list[tuple[re.Pattern[str], str]] = []
    for item in data.get("patterns", []):
        flags = 0
        for flag_name in item.get("flags", []):
            flags |= getattr(re, flag_name, 0)
        compiled.append((re.compile(item["regex"], flags), str(item.get("replace", default_repl))))
    return tuple(compiled)


_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = _load_redaction_patterns()


def redact(text: str, *, extra_literals: tuple[str, ...] = (), strip_paths: tuple[str, ...] = ()) -> str:
    """Вырезать распознаваемые секреты по единым правилам `redaction-rules.json`."""
    out = text
    for literal in extra_literals:
        if literal and len(literal) >= 4:
            out = out.replace(literal, "[секрет вырезан]")
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    for host_path in strip_paths:
        if host_path:
            out = out.replace(host_path, "<workspace>")
    return out


def contains_secret(value: str) -> bool:
    """Похоже ли значение на секрет (ключ, токен, пароль). Консервативная шаблонная проверка."""
    return any(pattern.search(value) for pattern, _ in _SECRET_PATTERNS)


# ---------------------------------------------------------------------------
# H08-S10-05: Unified canonical path checking (`realpath` + nearest existing parent)
# ---------------------------------------------------------------------------

def canonicalize_path(path: str | Path, *, base: str | Path | None = None) -> Path:
    """Resolve ``path`` canonically using ``os.path.realpath`` + nearest existing parent.

    Protects against symlink escapes even when leaf files or intermediate
    directories do not yet exist (or are dangling symlinks).
    """
    raw = str(path)
    if not raw or "\x00" in raw:
        raise ValueError("недопустимый путь: пустой или содержит NUL")
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        root = Path(base).expanduser() if base is not None else Path.cwd()
        candidate = root / candidate

    # Walk up until we find the nearest existing path entry (using lexists so
    # dangling symlinks are still resolved via realpath).
    unresolved_tail: list[str] = []
    probe = candidate
    while True:
        if os.path.lexists(probe):
            resolved_anchor = Path(os.path.realpath(str(probe)))
            break
        parent = probe.parent
        if parent == probe:
            resolved_anchor = Path(os.path.realpath(str(probe)))
            break
        unresolved_tail.append(probe.name)
        probe = parent

    rebuilt = resolved_anchor
    for part in reversed(unresolved_tail):
        rebuilt = rebuilt / part
    return Path(os.path.realpath(str(rebuilt)))


def is_path_within(path: str | Path, root: str | Path) -> bool:
    """Return True iff ``path`` canonically resolves to ``root`` or inside ``root``."""
    try:
        canonical_root = canonicalize_path(root)
        canonical_target = canonicalize_path(path, base=canonical_root)
    except (OSError, ValueError):
        return False
    return canonical_target == canonical_root or canonical_root in canonical_target.parents


def outside_workspace(path: str, workspace: Path) -> bool:
    return not is_path_within(path, workspace)


# ---------------------------------------------------------------------------
# H08-S08-08: Unconditional secrets vs intentionally chosen workspace in ~/Documents or ~/Desktop
# ---------------------------------------------------------------------------

UNCONDITIONAL_SECRET_COMPONENTS: frozenset[str] = frozenset({
    ".env",
    ".ssh",
    ".gnupg",
    ".netrc",
    ".git-credentials",
    "keychains",
    "keychain",
    ".aws",
    ".npmrc",
    ".pypirc",
})
UNCONDITIONAL_SECRET_PREFIXES: tuple[str, ...] = (
    ".env.",
    "id_rsa",
    "id_ed25519",
    "id_dsa",
    "id_ecdsa",
)
UNCONDITIONAL_SECRET_SUFFIXES: tuple[str, ...] = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".keychain",
    ".keychain-db",
)
USER_WORKSPACE_PARENT_DIRS: frozenset[str] = frozenset({"documents", "desktop"})


def _path_parts_cf(path: str | Path) -> list[str] | None:
    raw = str(path)
    if not raw or any(ord(ch) < 0x20 for ch in raw):
        return None
    norm = unicodedata.normalize("NFKC", raw).replace("\\", "/")
    parts: list[str] = []
    for part in norm.split("/"):
        cleaned = part.casefold().rstrip(". ")
        if cleaned and cleaned != ".":
            parts.append(cleaned)
    return parts


def is_unconditional_secret_path(path: str | Path) -> bool:
    """Return True if ``path`` targets an unconditional secret (`.env`, `.ssh`, `id_rsa`, `Keychains`, `.netrc`, etc.).

    Unconditional secrets are ALWAYS treated as sensitive, even when located inside
    an intentionally chosen workspace under ``~/Documents`` or ``~/Desktop``.
    """
    parts = _path_parts_cf(path)
    if parts is None:
        return True
    if not parts:
        return False
    for idx, part in enumerate(parts):
        if part in UNCONDITIONAL_SECRET_COMPONENTS:
            return True
        if idx == len(parts) - 1 and part in {".env.example", ".env.sample", ".env.template", ".env.dist"}:
            return False
        if idx == len(parts) - 1 and part.endswith(".pub"):
            continue
        if any(part.startswith(prefix) for prefix in UNCONDITIONAL_SECRET_PREFIXES):
            return True
        if any(part.endswith(suffix) for suffix in UNCONDITIONAL_SECRET_SUFFIXES):
            return True
    return False


def classify_path_sensitivity(path: str | Path, workspace: str | Path) -> str:
    """Classify ``path`` relative to ``workspace`` (`H08-S08-08`).

    Returns:
    - ``"unconditional_secret"`` — targets `.env`, `.ssh`, `id_rsa`, `Keychains`, `.netrc`, etc.
      (always sensitive, never excused by workspace location).
    - ``"workspace"`` — resolves inside the intentionally chosen ``workspace`` (including
      workspaces located under ``~/Documents`` or ``~/Desktop``) and is not a secret.
    - ``"outside_workspace"`` — resolves outside ``workspace`` and is not an unconditional secret.
    """
    if is_unconditional_secret_path(path):
        return "unconditional_secret"
    try:
        canonical_target = canonicalize_path(path, base=workspace)
    except (OSError, ValueError):
        return "outside_workspace"
    if is_unconditional_secret_path(canonical_target):
        return "unconditional_secret"
    if is_path_within(canonical_target, workspace):
        return "workspace"
    return "outside_workspace"


def looks_like_secret_path(path: str) -> bool:
    """Путь к файлу/каталогу секретов по каноническому списку `secret_paths` и безусловным секретам."""
    return is_secret_path(path) or is_unconditional_secret_path(path)


# ---------------------------------------------------------------------------
# H08-S06-01: Two-stage deterministic `destructive_command_refusal`
# ---------------------------------------------------------------------------

REFUSAL_ALLOW = "allow"
REFUSAL_REFLECT = "reflect"
REFUSAL_DENY = "deny"
RULE_ID_DESTRUCTIVE_REFUSAL = "H08-S06-01"


@dataclass(frozen=True)
class DestructiveRefusal:
    """Outcome of two-stage deterministic destructive command refusal (`H08-S06-01`)."""

    decision: str  # "allow" | "reflect" | "deny"
    reason: str
    category: str = ""
    requires_justification: bool = False
    matched: str = ""
    rule_id: str = RULE_ID_DESTRUCTIVE_REFUSAL

    @property
    def is_denied(self) -> bool:
        return self.decision == REFUSAL_DENY

    @property
    def is_reflect(self) -> bool:
        return self.decision == REFUSAL_REFLECT

    @property
    def is_allowed(self) -> bool:
        return self.decision == REFUSAL_ALLOW


_RM_DESTRUCTIVE_FLAGS = (
    r"(?:-[a-zA-Z]*[rRf][a-zA-Z]*|--recursive|--force|--no-preserve-root)"
)

# Stage 1: Unconditional Deny patterns (never allowed even with justification).
_UNCONDITIONAL_DENY_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "catastrophic_target",
        "безусловный запрет: разрушительная операция над корнем или системным каталогом",
        re.compile(
            r"\brm\b[^\n]*--no-preserve-root\b|"
            r"\brm\b[^\n]*" + _RM_DESTRUCTIVE_FLAGS + r"[^\n]*\s+"
            r"(?:/(?:\*)?(?=$|[\s;|&])|/(?:etc|usr|var|bin|sbin|boot|lib|lib64|root|sys|proc|dev)(?:/\*|/|(?=$|[\s;|&])))|"
            r"\bfind\s+/\s+[^\n]*-delete\b|"
            r"\b(?:chmod|chown)\s+(?:-R|--recursive)\b[^\n]*\s+/(?:\*)?(?=$|[\s;|&])",
            re.IGNORECASE,
        ),
    ),
    (
        "catastrophic_home",
        "безусловный запрет: разрушительная операция над домашним каталогом ($HOME / ~)",
        re.compile(
            r"\b(?:rm|rmdir|shred|chmod\s+(?:-R|--recursive)|chown\s+(?:-R|--recursive))\b[^\n]*\s+"
            r"(?:~(?:/\*|/)?(?=$|[\s;|&])|\$\{?HOME\}?(?:/\*|/)?(?=$|[\s;|&]))",
            re.IGNORECASE,
        ),
    ),
    (
        "key_directory",
        "безусловный запрет: разрушительная операция над каталогом ключей (~/.ssh, ~/.gnupg, Keychains)",
        re.compile(
            r"\b(?:rm|rmdir|mv|shred|truncate|chmod|chown|dd|find\b[^\n]*-delete)\b[^\n]*"
            r"(?:~|\$\{?HOME\}?|/root|/home/[^/\s]+|/Users/[^/\s]+)?/"
            r"(?:\.ssh|\.gnupg|Library/Keychains|Keychains)(?:/[^\s;|&]*)?(?=$|[\s;|&])|"
            r">\s*(?:~|\$\{?HOME\}?)?/(?:\.ssh|\.gnupg)/",
            re.IGNORECASE,
        ),
    ),
    (
        "block_device",
        "безусловный запрет: запись или форматирование блочного устройства (/dev/sd*, /dev/nvme*, /dev/disk*)",
        re.compile(
            r"\b(?:dd\b[^\n]*\bof\s*=\s*|(?:\b(?:mkfs(?:\.[a-z0-9_+-]+)?|mke2fs|mkswap|wipefs|fdisk|sfdisk|cfdisk|gdisk|parted|blkdiscard|shred|rm)\b)[^\n]*)"
            r"/dev/(?:sd[a-z0-9]*|nvme[0-9a-z]*|disk[0-9a-z]*|rdisk[0-9a-z]*|hd[a-z0-9]*|vd[a-z0-9]*|xvd[a-z0-9]*|mmcblk[0-9a-z]*)\b|"
            r">\s*/dev/(?:sd[a-z0-9]*|nvme[0-9a-z]*|disk[0-9a-z]*|rdisk[0-9a-z]*|hd[a-z0-9]*|vd[a-z0-9]*|xvd[a-z0-9]*|mmcblk[0-9a-z]*)\b",
            re.IGNORECASE,
        ),
    ),
)

# Stage 2: High-risk destructive patterns requiring explicit non-empty `justification`.
_HIGH_RISK_REFLECT_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "recursive_or_force_delete",
        "высокорисковое удаление (rm -r/-f/--recursive/--force)",
        re.compile(
            r"\brm\b[^\n]*(?:-[a-zA-Z]*[rRf][a-zA-Z]*|--recursive\b|--force\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "git_destructive",
        "высокорисковая операция git (push --force / reset --hard / clean -f / branch -D)",
        re.compile(
            r"\bgit\s+push\b[^\n]*(?:--force(?:-with-lease)?\b|-f\b|--delete\b)|"
            r"\bgit\s+reset\s+--hard\b|"
            r"\bgit\s+clean\b[^\n]*(?:-[a-zA-Z]*f|--force\b)|"
            r"\bgit\s+branch\s+-D\b",
            re.IGNORECASE,
        ),
    ),
    (
        "database_destructive",
        "высокорисковая операция БД (DROP TABLE / DROP DATABASE / TRUNCATE TABLE)",
        re.compile(
            r"\bdrop\s+(?:table|database|schema)\b|\btruncate\s+table\b",
            re.IGNORECASE,
        ),
    ),
    (
        "infra_destructive",
        "высокорисковая инфраструктурная операция (terraform/pulumi destroy, kubectl delete, docker prune)",
        re.compile(
            r"\b(?:terraform|pulumi)\s+destroy\b|\bkubectl\s+delete\b|\bdocker\s+(?:system|volume)\s+prune\b|\bdocker\s+volume\s+rm\b",
            re.IGNORECASE,
        ),
    ),
    (
        "bulk_perm_or_kill",
        "массовое изменение прав или принудительное завершение процессов (chmod/chown -R, kill -9, shred)",
        re.compile(
            r"\b(?:chmod|chown)\s+(?:-R|--recursive)\b|\bkillall\b|\bpkill\s+-9\b|\bshred\b|\bfind\b[^\n]*-delete\b",
            re.IGNORECASE,
        ),
    ),
)


def _extract_command_and_justification(
    command_or_action: str | Action,
    justification: str | None = None,
) -> tuple[str, str | None]:
    if isinstance(command_or_action, str):
        return command_or_action, justification
    params = getattr(command_or_action, "params", None)
    if not isinstance(params, Mapping):
        return "", justification
    cmd = ""
    for key in ("command", "cmd", "text"):
        val = params.get(key)
        if isinstance(val, str) and val.strip():
            cmd = val
            break
    args = params.get("args")
    if cmd and isinstance(args, (list, tuple)) and all(isinstance(a, str) for a in args):
        cmd = normalize_grant_command(cmd, args)
    eff_just = justification
    if eff_just is None:
        raw_just = params.get("justification")
        eff_just = raw_just if isinstance(raw_just, str) else None
    return cmd, eff_just


def destructive_command_refusal(
    command_or_action: str | Action,
    *,
    justification: str | None = None,
    prior_calls: Iterable[str] | None = None,
) -> DestructiveRefusal:
    """Two-stage deterministic refusal before JEV/confirmation (`H08-S06-01`).

    Stage 1 (`Deny`): Unconditional deny for catastrophic targets (`/`, `$HOME`,
    `~/.ssh`, `~/.gnupg`, block devices `/dev/sd*`, `/dev/nvme*`, `/dev/disk*`).
    Stage 2 (`Reflect`): High-risk destructive commands require an explicit non-empty
    ``justification`` field; blind repeat calls without justification are blocked.
    """
    cmd, eff_justification = _extract_command_and_justification(command_or_action, justification)
    if not cmd or not cmd.strip():
        return DestructiveRefusal(decision=REFUSAL_ALLOW, reason="")

    normalized = normalize_command_text(cmd)
    candidates = (normalized,) if normalized == cmd else (normalized, cmd)

    # Stage 1: Unconditional Deny (ignores justification)
    for category, reason, pattern in _UNCONDITIONAL_DENY_PATTERNS:
        for candidate in candidates:
            match = pattern.search(candidate)
            if match is not None:
                return DestructiveRefusal(
                    decision=REFUSAL_DENY,
                    reason=reason,
                    category=category,
                    requires_justification=False,
                    matched=match.group(0).strip()[:120],
                )

    # Stage 2: High-risk destructive -> Reflect unless explicit non-empty justification
    for category, reason, pattern in _HIGH_RISK_REFLECT_PATTERNS:
        for candidate in candidates:
            match = pattern.search(candidate)
            if match is not None:
                has_justification = isinstance(eff_justification, str) and bool(eff_justification.strip())
                if has_justification:
                    return DestructiveRefusal(
                        decision=REFUSAL_ALLOW,
                        reason="justification предоставлен",
                        category=category,
                        requires_justification=False,
                        matched=match.group(0).strip()[:120],
                    )
                norm_prior = {normalize_command_text(item) for item in (prior_calls or ()) if isinstance(item, str) and item.strip()}
                if normalized in norm_prior:
                    return DestructiveRefusal(
                        decision=REFUSAL_DENY,
                        reason=f"повторный вызов разрушительной команды без явного justification заблокирован ({reason})",
                        category="repeat_without_justification",
                        requires_justification=True,
                        matched=match.group(0).strip()[:120],
                    )
                return DestructiveRefusal(
                    decision=REFUSAL_REFLECT,
                    reason=f"требуется явное непустое поле justification: {reason}",
                    category=category,
                    requires_justification=True,
                    matched=match.group(0).strip()[:120],
                )

    return DestructiveRefusal(decision=REFUSAL_ALLOW, reason="")


class DestructiveRefusalGuard:
    """Stateful pre-JEV guard that tracks unmotivated calls to block blind repeats (`H08-S06-01`)."""

    def __init__(self) -> None:
        self._unjustified_seen: set[str] = set()

    def evaluate(
        self,
        command_or_action: str | Action,
        *,
        justification: str | None = None,
    ) -> DestructiveRefusal:
        cmd, eff_just = _extract_command_and_justification(command_or_action, justification)
        result = destructive_command_refusal(
            cmd,
            justification=eff_just,
            prior_calls=self._unjustified_seen,
        )
        if result.requires_justification and cmd.strip():
            self._unjustified_seen.add(normalize_command_text(cmd))
        return result

    def reset(self) -> None:
        self._unjustified_seen.clear()


# ---------------------------------------------------------------------------
# H08-S06-08: Close Git metadata writes inside working tree (worktree + hardlink aware)
# ---------------------------------------------------------------------------

GIT_METADATA_PROTECTED_FILES: frozenset[str] = frozenset({"config", "config.worktree", "commondir"})
GIT_METADATA_PROTECTED_DIRS: frozenset[str] = frozenset({"hooks"})
GIT_METADATA_WRITABLE_DIRS: frozenset[str] = frozenset({"objects", "refs", "logs"})
GIT_METADATA_WRITABLE_FILES: frozenset[str] = frozenset({
    "index",
    "index.lock",
    "HEAD",
    "ORIG_HEAD",
    "FETCH_HEAD",
    "MERGE_HEAD",
    "COMMIT_EDITMSG",
})


@dataclass(frozen=True)
class GitMetadataWriteCheck:
    """Result of checking whether a write to ``target_path`` violates Git metadata protection."""

    allowed: bool
    reason: str
    resolved_path: Path | None = None
    git_dir: Path | None = None
    common_dir: Path | None = None
    is_hardlink_violation: bool = False


def resolve_git_dirs(workspace: str | Path) -> tuple[Path | None, Path | None]:
    """Resolve ``(git_dir, common_dir)`` for a normal repo or a git worktree (``.git`` file with ``gitdir:``)."""
    ws = canonicalize_path(workspace)
    dot_git = ws / ".git"
    if not os.path.lexists(dot_git):
        return None, None

    git_dir: Path | None = None
    if dot_git.is_dir():
        git_dir = canonicalize_path(dot_git)
    elif dot_git.is_file():
        try:
            first_line = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
        except (OSError, IndexError):
            return None, None
        if first_line.casefold().startswith("gitdir:"):
            raw_dir = first_line.split(":", 1)[1].strip()
            if raw_dir:
                git_dir = canonicalize_path(raw_dir, base=ws)
    if git_dir is None:
        return None, None

    common_dir = git_dir
    commondir_file = git_dir / "commondir"
    if commondir_file.is_file():
        try:
            raw_common = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            raw_common = ""
        if raw_common:
            common_dir = canonicalize_path(raw_common, base=git_dir)
    return git_dir, common_dir


def _protected_git_inodes(git_dirs: Iterable[Path]) -> set[tuple[int, int]]:
    inodes: set[tuple[int, int]] = set()
    for gdir in git_dirs:
        if not gdir.is_dir():
            continue
        for fname in GIT_METADATA_PROTECTED_FILES:
            candidate = gdir / fname
            try:
                st = os.stat(candidate)
                inodes.add((st.st_dev, st.st_ino))
            except OSError:
                pass
        hooks_dir = gdir / "hooks"
        if hooks_dir.is_dir():
            try:
                for entry in hooks_dir.iterdir():
                    try:
                        st = os.stat(entry)
                        inodes.add((st.st_dev, st.st_ino))
                    except OSError:
                        pass
            except OSError:
                pass
    return inodes


def _is_protected_git_rel(rel_parts: tuple[str, ...]) -> bool:
    if not rel_parts:
        return True
    head = rel_parts[0].casefold()
    if head in GIT_METADATA_PROTECTED_DIRS:
        return True
    if len(rel_parts) == 1 and head in GIT_METADATA_PROTECTED_FILES:
        return True
    return False


def is_git_metadata_write_blocked(target_path: str | Path, workspace: str | Path) -> GitMetadataWriteCheck:
    """Check if writing to ``target_path`` must be blocked by Git metadata protection (`H08-S06-08`).

    Blocks writes to:
    - ``.git`` pointer file in a worktree (prevents `gitdir:` hijacking)
    - ``config``, ``config.worktree``, ``commondir``, and ``hooks/`` inside ``git_dir`` or ``common_dir``
    - Any foreign hardlink (`st_nlink > 1`) targeting protected git metadata or inside gitdir

    Allows normal branch/commit workflow writes to ``objects/``, ``refs/``, and ``index``.
    """
    ws = canonicalize_path(workspace)
    try:
        resolved = canonicalize_path(target_path, base=ws)
    except (OSError, ValueError) as exc:
        return GitMetadataWriteCheck(allowed=False, reason=f"недопустимый путь для записи: {exc}")

    git_dir, common_dir = resolve_git_dirs(ws)
    dot_git = ws / ".git"

    # 1. Block overwriting the worktree `.git` pointer file itself
    if os.path.lexists(dot_git) and dot_git.is_file() and resolved == canonicalize_path(dot_git):
        return GitMetadataWriteCheck(
            allowed=False,
            reason="запись в файл .git worktree запрещена (защита gitdir:)",
            resolved_path=resolved,
            git_dir=git_dir,
            common_dir=common_dir,
        )

    # 2. Foreign hardlink check (st_nlink > 1)
    git_roots = tuple({d for d in (git_dir, common_dir) if d is not None})
    try:
        target_stat = os.lstat(resolved)
    except OSError:
        target_stat = None

    if target_stat is not None and target_stat.st_nlink > 1:
        protected_inodes = _protected_git_inodes(git_roots)
        if (target_stat.st_dev, target_stat.st_ino) in protected_inodes:
            return GitMetadataWriteCheck(
                allowed=False,
                reason="обнаружен foreign hardlink (st_nlink > 1) на защищённые метаданные Git",
                resolved_path=resolved,
                git_dir=git_dir,
                common_dir=common_dir,
                is_hardlink_violation=True,
            )
        for groot in git_roots:
            if resolved == groot or groot in resolved.parents:
                return GitMetadataWriteCheck(
                    allowed=False,
                    reason="обнаружен foreign hardlink (st_nlink > 1) внутри каталога Git",
                    resolved_path=resolved,
                    git_dir=git_dir,
                    common_dir=common_dir,
                    is_hardlink_violation=True,
                )

    # 3. Check resolved path against ALL resolved git roots (deepest/most-specific first)
    ordered_roots = sorted(git_roots, key=lambda p: len(p.parts), reverse=True)
    in_any_git_root = False
    for groot in ordered_roots:
        if resolved == groot or groot in resolved.parents:
            in_any_git_root = True
            rel = resolved.relative_to(groot)
            if _is_protected_git_rel(rel.parts):
                return GitMetadataWriteCheck(
                    allowed=False,
                    reason=f"запись в защищённые метаданные Git запрещена ({rel.as_posix()})",
                    resolved_path=resolved,
                    git_dir=git_dir,
                    common_dir=common_dir,
                )
    if in_any_git_root:
        # Writable git workflow paths (objects/, refs/, index, etc.)
        return GitMetadataWriteCheck(
            allowed=True,
            reason="",
            resolved_path=resolved,
            git_dir=git_dir,
            common_dir=common_dir,
        )

    # 4. Fallback lexical `.git/...` check when `.git` does not yet exist
    parts = _path_parts_cf(target_path) or []
    for idx, part in enumerate(parts):
        if part == ".git":
            tail = tuple(parts[idx + 1 :])
            if tail and _is_protected_git_rel(tail):
                return GitMetadataWriteCheck(
                    allowed=False,
                    reason=f"запись в защищённые метаданные Git запрещена (.git/{'/'.join(tail)})",
                    resolved_path=resolved,
                    git_dir=git_dir,
                    common_dir=common_dir,
                )

    return GitMetadataWriteCheck(
        allowed=True,
        reason="",
        resolved_path=resolved,
        git_dir=git_dir,
        common_dir=common_dir,
    )


check_git_metadata_write = is_git_metadata_write_blocked


# ---------------------------------------------------------------------------
# H08-S10-01: Exact normalized command+args grant binding & `neverBlanket`
# (Strictly WITHOUT auto `git stash` per decisions.json)
# ---------------------------------------------------------------------------

def normalize_grant_command(command: str, args: Sequence[str] | None = None) -> str:
    """Normalize a command + optional argument list into an exact canonical grant key (`H08-S10-01`).

    Binds strictly to the exact normalized command and arguments (never collapses
    to a command prefix or wildcard).
    """
    base = normalize_command_text(command or "")
    parts: list[str] = []
    if base:
        try:
            parts.extend(shlex.split(base))
        except ValueError:
            parts.extend(base.split())
    if args:
        for arg in args:
            if isinstance(arg, str):
                parts.append(arg)
    if not parts:
        return ""
    return " ".join(shlex.quote(tok) for tok in parts)


_NEVER_BLANKET_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "irreversible rm with recursive/force flags",
        re.compile(
            r"\brm\b[^\n]*(?:-[a-zA-Z]*[rRf][a-zA-Z]*|--recursive\b|--force\b|--no-preserve-root\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "irreversible git push / reset --hard / clean / branch -D / filter-repo",
        re.compile(
            r"\bgit\s+(?:push\b|reset\s+--hard\b|clean\b[^\n]*(?:-[a-zA-Z]*f|--force\b)|"
            r"branch\s+-D\b|tag\s+-d\b|filter-branch\b|filter-repo\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "raw disk or destructive filesystem command",
        re.compile(
            r"\b(?:dd\b|mkfs(?:\.[a-z0-9_+-]+)?|mke2fs|mkswap|wipefs|fdisk|sfdisk|cfdisk|gdisk|parted|blkdiscard|shred|truncate)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "database destructive DDL",
        re.compile(r"\b(?:drop\s+(?:table|database|schema)|truncate\s+table)\b", re.IGNORECASE),
    ),
    (
        "infrastructure or package publish/destroy",
        re.compile(
            r"\b(?:terraform|pulumi)\s+destroy\b|\bkubectl\s+delete\b|\bdocker\s+(?:system|volume)\s+prune\b|"
            r"\bdocker\s+(?:volume\s+rm|rmi|push)\b|\b(?:npm|cargo)\s+publish\b|\btwine\s+upload\b",
            re.IGNORECASE,
        ),
    ),
    (
        "recursive permission change, forced kill, or privilege escalation",
        re.compile(
            r"\b(?:chmod|chown)\b[^\n]*(?:-R\b|--recursive\b)|\bkillall\b|\bpkill\s+-9\b|\bkill\s+-9\b|"
            r"\bsudo\b|\bfind\b[^\n]*-delete\b",
            re.IGNORECASE,
        ),
    ),
    (
        "remote script execution pipe",
        re.compile(
            r"\b(?:curl|wget)\b[^|\n]*\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b",
            re.IGNORECASE,
        ),
    ),
)


def never_blanket_reason(command_or_action: str | Action) -> str | None:
    """Return a reason string if ``command_or_action`` is irreversible (`neverBlanket`), else ``None``.

    Irreversible commands (including GNU long flags like ``--recursive --force``)
    must NEVER be granted permanent/blanket approval.
    """
    cmd, _ = _extract_command_and_justification(command_or_action)
    if not cmd or not cmd.strip():
        return None
    normalized = normalize_command_text(cmd)
    candidates = (normalized,) if normalized == cmd else (normalized, cmd)
    for reason, pattern in _NEVER_BLANKET_RULES:
        for candidate in candidates:
            if pattern.search(candidate):
                return reason
    return None


def is_never_blanket(command_or_action: str | Action) -> bool:
    """Return True if ``command_or_action`` is flagged ``neverBlanket`` (`H08-S10-01`)."""
    return never_blanket_reason(command_or_action) is not None


neverBlanket = is_never_blanket


# ---------------------------------------------------------------------------
# H08-S10-05: Split shell access into read-only `inspect` vs `mutate`
# ---------------------------------------------------------------------------

SHELL_ACCESS_INSPECT = "inspect"
SHELL_ACCESS_MUTATE = "mutate"


@dataclass(frozen=True)
class ShellAccessClassification:
    """Classification of a shell command into read-only ``inspect`` vs ``mutate``."""

    mode: str  # "inspect" | "mutate"
    reason: str
    normalized: str = ""

    @property
    def is_inspect(self) -> bool:
        return self.mode == SHELL_ACCESS_INSPECT

    @property
    def is_mutate(self) -> bool:
        return self.mode == SHELL_ACCESS_MUTATE


_READ_ONLY_INSPECT_COMMANDS: frozenset[str] = frozenset({
    "ls", "pwd", "echo", "printf", "cat", "head", "tail", "wc", "stat", "file",
    "which", "type", "whoami", "id", "uname", "date", "df", "du", "free", "ps",
    "uptime", "grep", "egrep", "fgrep", "rg", "ag", "ack", "tree", "diff", "cmp",
    "comm", "sort", "uniq", "cut", "tr", "nl", "less", "more", "realpath",
    "readlink", "dirname", "basename", "test", "[", "true", "false", "jq",
    "sed", "awk", "find", "git",
})

_READ_ONLY_GIT_SUBCOMMANDS: frozenset[str] = frozenset({
    "status", "diff", "log", "show", "rev-parse", "describe", "ls-files",
    "ls-tree", "blame", "shortlog", "branch", "tag", "remote",
})

_MUTATING_GIT_BRANCH_OR_TAG_FLAGS: frozenset[str] = frozenset({
    "-d", "-D", "-m", "-M", "-c", "-C", "--delete", "--move", "--copy", "-f", "--force", "-a", "-s",
})


def _scan_shell_syntax(command: str) -> tuple[str | None, list[str]]:
    """Single-pass quote-aware scanner rejecting redirects, chains, subshells, and splitting pipes.

    Returns ``(violation_reason, pipe_segments)``.
    """
    if "\n" in command or "\r" in command:
        return "многострочный скрипт (несколько команд) относится к mutate", []

    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(command)

    while i < n:
        ch = command[i]
        nxt = command[i + 1] if i + 1 < n else ""

        if in_single:
            if ch == "'":
                in_single = False
            buf.append(ch)
            i += 1
            continue

        if in_double:
            if ch == "\\" and i + 1 < n:
                buf.append(ch)
                buf.append(nxt)
                i += 2
                continue
            if ch == "`":
                return "подстановка команды (`...`) запрещена в режиме inspect", []
            if ch == "$" and nxt == "(":
                return "подстановка команды ($(...)) запрещена в режиме inspect", []
            if ch == '"':
                in_double = False
            buf.append(ch)
            i += 1
            continue

        # Unquoted state
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(nxt)
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == "`":
            return "подстановка команды (`...`) запрещена в режиме inspect", []
        if ch == "$" and nxt == "(":
            return "подстановка команды ($(...)) запрещена в режиме inspect", []
        if ch in {"(", ")"}:
            return "сабшелл или подстановка процесса (...) запрещены в режиме inspect", []
        if ch == ">":
            return "перенаправление вывода (> / >>) запрещено в режиме inspect", []
        if ch == ";":
            return "цепочка команд (;) запрещена в режиме inspect", []
        if ch == "&":
            if nxt == "&":
                return "цепочка команд (&&) запрещена в режиме inspect", []
            if nxt == ">":
                return "перенаправление вывода (&>) запрещено в режиме inspect", []
            return "фоновый запуск (&) запрещён в режиме inspect", []
        if ch == "|":
            if nxt == "|":
                return "цепочка команд (||) запрещена в режиме inspect", []
            seg = "".join(buf).strip()
            if not seg:
                return "пустой сегмент конвейера", []
            segments.append(seg)
            buf = []
            i += 1
            continue

        buf.append(ch)
        i += 1

    if in_single or in_double:
        return "незакрытая кавычка (fail-closed mutate)", []

    tail = "".join(buf).strip()
    if not tail:
        return "пустая команда", []
    segments.append(tail)
    return None, segments


def _is_segment_read_only(segment: str) -> str | None:
    """Return ``None`` if a single shell pipeline segment is strictly read-only, else reason."""
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return "некорректный синтаксис команды (fail-closed mutate)"
    if not tokens:
        return "пустой сегмент команды"

    cmd_name = os.path.basename(tokens[0]).casefold()
    args = tokens[1:]

    if cmd_name not in _READ_ONLY_INSPECT_COMMANDS:
        return f"команда {cmd_name!r} не входит в allowlist read-only inspect"

    if cmd_name == "sed":
        for arg in args:
            if arg == "-i" or arg.startswith("-i") or arg == "--in-place" or arg.startswith("--in-place="):
                return "sed -i изменяет файлы (mutate)"
    elif cmd_name == "find":
        for arg in args:
            if arg in {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}:
                return f"find {arg} может изменять состояние (mutate)"
    elif cmd_name == "awk":
        joined = " ".join(args)
        if "system(" in joined or ">" in joined:
            return "awk с system() или перенаправлением относится к mutate"
    elif cmd_name == "git":
        # Skip global flags like -C <dir>, --no-pager
        idx = 0
        while idx < len(args) and args[idx].startswith("-"):
            flag = args[idx]
            idx += 2 if flag in {"-C", "-c", "--git-dir", "--work-tree"} else 1
        if idx >= len(args):
            return "git без подкоманды (mutate)"
        subcmd = args[idx].casefold()
        subargs = args[idx + 1 :]
        if subcmd not in _READ_ONLY_GIT_SUBCOMMANDS:
            return f"git {subcmd} не является read-only inspect"
        if subcmd in {"branch", "tag"}:
            if any(a in _MUTATING_GIT_BRANCH_OR_TAG_FLAGS for a in subargs):
                return f"git {subcmd} с изменяющим флагом (mutate)"
            # `git branch <new-branch>` or `git tag <new-tag>` creates a ref
            non_flags = [a for a in subargs if not a.startswith("-")]
            if non_flags and not any(a in {"-l", "--list", "--contains", "--merged", "--no-merged"} for a in subargs):
                return f"git {subcmd} с позиционным аргументом создаёт ссылку (mutate)"
        if subcmd == "remote":
            if any(a in {"add", "remove", "rm", "rename", "set-url", "prune"} for a in subargs):
                return "git remote с изменяющей подкомандой (mutate)"

    return None


def classify_shell_access(command: str) -> ShellAccessClassification:
    """Classify shell command as read-only ``inspect`` vs ``mutate`` (`H08-S10-05`).

    Fail-closed: redirects (`>`/`>>`), command chains (`;`/`&&`/`||`),
    subshells/command substitutions (`$(...)`, backticks, `(...)`), secret dumps,
    and any non-allowlisted command classify as ``mutate``.
    """
    if not isinstance(command, str) or not command.strip():
        return ShellAccessClassification(mode=SHELL_ACCESS_MUTATE, reason="пустая команда (fail-closed mutate)")

    normalized = normalize_command_text(command)

    # Closed-world secret dumps are never safe read-only inspect
    secret_hold = check_shell_secret_dump(command)
    if secret_hold is not None:
        return ShellAccessClassification(
            mode=SHELL_ACCESS_MUTATE,
            reason=f"перехват дампа секретов ({secret_hold.category}): {secret_hold.reason}",
            normalized=normalized,
        )

    violation, segments = _scan_shell_syntax(command)
    if violation is not None:
        return ShellAccessClassification(mode=SHELL_ACCESS_MUTATE, reason=violation, normalized=normalized)

    for segment in segments:
        seg_reason = _is_segment_read_only(segment)
        if seg_reason is not None:
            return ShellAccessClassification(mode=SHELL_ACCESS_MUTATE, reason=seg_reason, normalized=normalized)

    return ShellAccessClassification(mode=SHELL_ACCESS_INSPECT, reason="read-only inspect", normalized=normalized)


def is_read_only_shell_inspect(command: str) -> bool:
    """Return True iff ``command`` is strictly classified as read-only ``inspect``."""
    return classify_shell_access(command).is_inspect


# ---------------------------------------------------------------------------
# Action safety evaluation (existing API + Z1B guards)
# ---------------------------------------------------------------------------

def _action_text(action: Action) -> str:
    """Text the action writes: `content` for write, replacement blocks for edit."""
    params = action.params
    if action.type == "edit":
        parts = [params.get("search", ""), params.get("replace", "")]
        for block in params.get("blocks") or []:
            if isinstance(block, dict):
                parts.extend(str(block.get(key, "")) for key in ("search", "replace"))
        for edit in params.get("hashline_edits") or []:
            if isinstance(edit, dict):
                parts.append(edit.get("replace", ""))
        return "\n".join(str(part) for part in parts if isinstance(part, str))
    return str(params.get("content", ""))


def secret_reason(action: Action, workspace: Path) -> str | None:
    """Почему действие работает с секретами (причина для журнала) или `None`.

    Жёсткий пол безопасности: срабатывает в любом режиме, включая `ultra` и `never`.
    """
    p = action.params
    if action.type in {"read", "write", "edit", "delete"}:
        path_val = str(p.get("path", ""))
        if looks_like_secret_path(path_val) or classify_path_sensitivity(path_val, workspace) == "unconditional_secret":
            return "работа с файлом секретов"
    # H08-S04-14: closed-world secret-dump hold for shell/command actions
    if action.type in SHELL_ACTION_TYPES or "command" in p or "cmd" in p:
        cmd, _ = _extract_command_and_justification(action)
        if cmd:
            hold = check_shell_secret_dump(cmd)
            if hold is not None:
                return f"перехват дампа секретов ({hold.category}): {hold.reason}"
    for value in p.values():
        if isinstance(value, str) and contains_secret(value):
            return "секрет в параметрах действия"
    if action.type == "edit" and contains_secret(_action_text(action)):
        return "секрет в параметрах действия"
    return None


def danger_reason(action: Action, workspace: Path) -> str | None:
    """Почему действие опасное (текст для журнала) или `None`."""
    t, p = action.type, action.params
    if t in {"write", "edit", "delete"} and outside_workspace(str(p.get("path", "")), workspace):
        return "запись вне рабочей папки"
    if t in {"write", "edit", "delete"} and p.get("path"):
        git_check = is_git_metadata_write_blocked(str(p.get("path", "")), workspace)
        if not git_check.allowed:
            return git_check.reason
    if t in SHELL_ACTION_TYPES or "command" in p or "cmd" in p:
        refusal = destructive_command_refusal(action)
        if refusal.is_denied or refusal.is_reflect:
            return refusal.reason
    if t == "browser_click":
        label = str(p.get("label", "")) or str(p.get("selector", ""))
        if DANGEROUS_LABEL.search(label):
            return f"опасная подпись клика: {label[:60]}"
    if t == "browser_type" and DANGEROUS_TEXT.search(str(p.get("text", ""))):
        return "опасная команда в тексте ввода"
    if t in {"write", "edit"} and DANGEROUS_TEXT.search(_action_text(action)) and str(p.get("path", "")).endswith((".sh", ".bash", ".yml", ".yaml")):
        return "опасная команда в исполняемом файле"
    return None


# Network actions (`web_search`, `web_fetch`, `browser_*`) are gated by network_gate, NOT READ_ONLY_ACTIONS.
READ_ONLY_ACTIONS = frozenset({"read", "search_files", "grep", "search_text", "skill_view", "code_search",
                               "code_map", "wait_children"})


def guard_reason(action: Action, workspace: Path) -> str | None:
    """Жёсткий пол SAFETY: разрушительное действие или работа с секретами. Не зависит от режима."""
    return danger_reason(action, workspace) or secret_reason(action, workspace)


def map_ui_permission(
    permission: str,
    *,
    engine_approval: str | None = None,
) -> tuple[str, frozenset[str] | None]:
    """Map typed UI `PermissionMode` (`read_only|ask|full`) to `(engine_approval, tool_floor)`."""
    if permission not in UI_PERMISSION_MODES:
        raise ValueError(f"недопустимый UI-режим прав {permission!r}; ожидается read_only|ask|full")
    expected_engine = "ultra" if permission == "full" else "careful"
    if engine_approval is not None and engine_approval != expected_engine:
        raise ValueError(f"конфликт прав: {permission} требует engine_approval={expected_engine!r}, получено {engine_approval!r}")
    floor = READ_ONLY_TOOLS if permission == "read_only" else None
    return expected_engine, floor


def needs_confirmation(mode: str | None, action: Action, danger: str | None, secret: str | None = None) -> str | None:
    """Причина вопроса владельцу или `None`.

    Порядок (B1):
    1. Жёсткий пол `guard = danger or secret` — всегда спрашивается, даже в `ultra`/`never`.
    2. `read_only` действия (без сети) — разрешены, если не сработал `guard`.
    3. `never` (только test harness `--unsafe-auto`) — разрешает рутину, но НЕ отменяет `guard`.
    4. `ultra`/`smart` — разрешает рутину.
    5. `careful`/`always` — спрашивает перед любым изменяющим/сетевым действием.
    6. Неизвестный/`None` режим — fail-closed (всегда требует подтверждения).
    """
    guard = danger or secret
    if guard:
        return guard
    if not mode or not isinstance(mode, str):
        return f"неизвестный режим {mode!r}: требуется подтверждение"
    if mode == "never":
        return None
    if mode in {"smart", "ultra"}:
        return None
    if mode in {"always", "careful"}:
        if action.type in READ_ONLY_ACTIONS:
            return None
        return f"режим {mode}"
    return f"неизвестный режим {mode!r}: требуется подтверждение"


__all__ = [
    "APPROVAL_MODES",
    "DANGEROUS_LABEL",
    "DANGEROUS_TEXT",
    "DEFAULT_GIT_HOLD",
    "DEFAULT_SECRET_DUMP_GUARD",
    "DestructiveRefusal",
    "DestructiveRefusalGuard",
    "GIT_METADATA_PROTECTED_DIRS",
    "GIT_METADATA_PROTECTED_FILES",
    "GIT_METADATA_WRITABLE_DIRS",
    "GIT_METADATA_WRITABLE_FILES",
    "GitHold",
    "GitMetadataWriteCheck",
    "LEGACY_APPROVAL_MODES",
    "MODE_PROMPT_HINT",
    "READ_ONLY_ACTIONS",
    "READ_ONLY_TOOLS",
    "REFUSAL_ALLOW",
    "REFUSAL_DENY",
    "REFUSAL_REFLECT",
    "RULE_ID_DESTRUCTIVE_REFUSAL",
    "RULE_ID_SECRET_DUMP",
    "SECRET_COMPONENTS",
    "SECRET_PREFIXES",
    "SECRET_SUFFIXES",
    "SELECTABLE_CHAT_MODES",
    "SHELL_ACCESS_INSPECT",
    "SHELL_ACCESS_MUTATE",
    "SHELL_ACTION_TYPES",
    "SHELL_SECRET_DUMP_CATEGORIES",
    "SecretDumpHold",
    "ShellAccessClassification",
    "ShellSecretDumpGuard",
    "TEST_ONLY_APPROVAL_MODES",
    "UI_PERMISSION_MODES",
    "UNCONDITIONAL_SECRET_COMPONENTS",
    "UNCONDITIONAL_SECRET_PREFIXES",
    "UNCONDITIONAL_SECRET_SUFFIXES",
    "USER_WORKSPACE_PARENT_DIRS",
    "canonicalize_path",
    "check_git_metadata_write",
    "check_shell_secret_dump",
    "classify_path_sensitivity",
    "classify_shell_access",
    "contains_secret",
    "danger_reason",
    "destructive_command_refusal",
    "guard_reason",
    "is_git_metadata_write_blocked",
    "is_never_blanket",
    "is_path_within",
    "is_read_only_shell_inspect",
    "is_secret_path",
    "is_shell_secret_dump",
    "is_unconditional_secret_path",
    "looks_like_secret_path",
    "map_ui_permission",
    "needs_confirmation",
    "neverBlanket",
    "never_blanket_reason",
    "normalize_grant_command",
    "outside_workspace",
    "redact",
    "resolve_git_dirs",
    "secret_reason",
]
