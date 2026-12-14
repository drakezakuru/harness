"""Closed-world shell secret-dump hold (`H08-S04-14`).

Intercepts shell commands that attempt to read, print, search, encode, copy, or
exfiltrate sensitive secret files (`.env`, `.netrc`, `.git-credentials`),
Git configuration (`GitHold`: `.git/config`, `.git/config.worktree`, `~/.gitconfig`,
`git config --list`, `git credential`), and harness logs (`.harness/sessions/...`,
`session.jsonl`, `harness.log`, etc.) before execution.

Pure Python stdlib only (`dependencies = []`), MIT/Apache-2.0 clean-room.
Exported via `harness.safety` for `policy.toml` and JEV pre-execution gates.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from harness.policy_rails import normalize_command_text

RULE_ID_SECRET_DUMP = "H08-S04-14"

# Non-secret template suffixes that are allowlisted when referenced alone.
_ENV_TEMPLATE_ALLOWLIST_RE = re.compile(
    r"(?:^|[\s/\"'=:@<])\.env\.(?:example|sample|template|dist)(?=$|[\s\"'`;|&)])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SecretDumpHold:
    """Result of a closed-world secret-dump hold check."""

    held: bool
    category: str
    reason: str
    matched: str = ""
    rule_id: str = RULE_ID_SECRET_DUMP

    def to_policy_dict(self) -> dict[str, str | bool]:
        """Structured representation for `policy.toml` / JEV telemetry."""
        return {
            "held": self.held,
            "category": self.category,
            "reason": self.reason,
            "matched": self.matched[:120],
            "rule_id": self.rule_id,
        }


@dataclass(frozen=True)
class _HoldRule:
    category: str
    reason: str
    pattern: re.Pattern[str]


# ---------------------------------------------------------------------------
# GitHold: closed-world hold for git config & credential dumps
# ---------------------------------------------------------------------------

_GIT_HOLD_RULES: tuple[_HoldRule, ...] = (
    _HoldRule(
        category="git_config_command",
        reason="чтение или листинг конфигурации git (git config)",
        pattern=re.compile(
            r"\bgit\b(?:\s+-[cC]\s+\S+)*\s+config\b[^\n]*(?:"
            r"--list\b|-l\b|--show-origin\b|--show-scope\b|--get(?:-(?:all|regexp|urlmatch))?\b|"
            r"--global\b|--system\b|--local\b|--worktree\b|-f\b|--file\b)",
            re.IGNORECASE,
        ),
    ),
    _HoldRule(
        category="git_credential_command",
        reason="обращение к хранилищу учётных данных git (git credential)",
        pattern=re.compile(
            r"\bgit\b[^\n]*\bcredential(?:-[a-z0-9_-]+)?\b",
            re.IGNORECASE,
        ),
    ),
    _HoldRule(
        category="git_config_file",
        reason="прямое чтение файла конфигурации git (.git/config, .gitconfig)",
        pattern=re.compile(
            r"(?:^|[\s\"'=:@<(/\\])(?:"
            r"\.git/config(?:\.worktree)?|"
            r"(?:~|\$\{?HOME\}?|/etc|/root|/home/[^/\s]+|/Users/[^/\s]+)?/?\.gitconfig|"
            r"/etc/gitconfig|"
            r"git/config"
            r")(?=$|[\s\"'`;|&)])",
            re.IGNORECASE,
        ),
    ),
    _HoldRule(
        category="git_credentials_file",
        reason="чтение файла учётных данных .git-credentials",
        pattern=re.compile(
            r"(?:^|[\s\"'=:@<(/\\])\.git-credentials(?=$|[\s\"'`;|&)])",
            re.IGNORECASE,
        ),
    ),
)


class GitHold:
    """Closed-world hold for Git configuration and credential dumps."""

    def __init__(self, extra_rules: Sequence[_HoldRule] = ()) -> None:
        self._rules: tuple[_HoldRule, ...] = _GIT_HOLD_RULES + tuple(extra_rules)

    @property
    def rules(self) -> tuple[_HoldRule, ...]:
        return self._rules

    def check(self, command: str) -> SecretDumpHold | None:
        """Return a ``SecretDumpHold`` if ``command`` attempts to dump Git config/credentials."""
        if not isinstance(command, str) or not command.strip():
            return None
        normalized = normalize_command_text(command)
        candidates = (normalized,) if normalized == command else (normalized, command)
        for rule in self._rules:
            for candidate in candidates:
                match = rule.pattern.search(candidate)
                if match is not None:
                    return SecretDumpHold(
                        held=True,
                        category=rule.category,
                        reason=rule.reason,
                        matched=match.group(0).strip()[:120],
                    )
        return None

    def is_held(self, command: str) -> bool:
        return self.check(command) is not None


# ---------------------------------------------------------------------------
# Secret files & harness logs closed-world rules
# ---------------------------------------------------------------------------

_ENV_FILE_RE = re.compile(
    r"(?:^|[\s\"'=:@<(/\\])\.env(?:\.[a-z0-9_.-]+)?(?=$|[\s\"'`;|&)])",
    re.IGNORECASE,
)

_SECRET_FILE_RULES: tuple[_HoldRule, ...] = (
    _HoldRule(
        category="netrc_file",
        reason="чтение файла учётных данных .netrc",
        pattern=re.compile(
            r"(?:^|[\s\"'=:@<(/\\])\.netrc(?=$|[\s\"'`;|&)])",
            re.IGNORECASE,
        ),
    ),
    _HoldRule(
        category="secret_key_file",
        reason="чтение приватных ключей или файлов учётных данных (.ssh, Keychains, credentials, .npmrc)",
        pattern=re.compile(
            r"(?:^|[\s\"'=:@<(/\\])(?:"
            r"\.ssh/id_(?:rsa|ed25519|dsa|ecdsa)(?!\.pub\b)(?:\.[a-z0-9_-]+)?|"
            r"id_(?:rsa|ed25519|dsa|ecdsa)(?!\.pub\b)(?=$|[\s\"'`;|&)])|"
            r"\.npmrc|"
            r"\.pypirc|"
            r"\.aws/credentials|"
            r"\.docker/config\.json|"
            r"Keychains/[^\s\"'`;|&)]+|"
            r"harness(?:-notify)?\.env"
            r")(?=$|[\s\"'`;|&)/])",
            re.IGNORECASE,
        ),
    ),
    _HoldRule(
        category="harness_logs",
        reason="чтение журналов или служебных файлов харнесса (.harness/sessions, session.jsonl, harness.log)",
        pattern=re.compile(
            r"(?:^|[\s\"'=:@<(/\\])(?:"
            r"\.harness/sessions(?:/[^\s\"'`;|&)]*)?|"
            r"\.harness/[^\s\"'`;|&)]*\.(?:jsonl|log)|"
            r"\.harness/approvals\.json|"
            r"session\.jsonl|"
            r"transcript(?:_full)?\.jsonl|"
            r"harness(?:-notify)?\.log"
            r")(?=$|[\s\"'`;|&)])",
            re.IGNORECASE,
        ),
    ),
    _HoldRule(
        category="env_dump_command",
        reason="массовый дамп переменных окружения (printenv / env / export -p)",
        pattern=re.compile(
            r"(?:^|[;&|\n]\s*)(?:printenv|env|export\s+-p|declare\s+-x)\s*(?:$|[;&|\n]|(?:\|\s*\S+))",
            re.IGNORECASE,
        ),
    ),
)


def _match_env_file(candidate: str) -> str | None:
    """Match `.env` or `.env.<secret>` while ignoring allowlisted `.env.example`/`.sample`/`.template`/`.dist`."""
    for match in _ENV_FILE_RE.finditer(candidate):
        token = match.group(0).strip(" \"'=:@<(/\\")
        low = token.casefold()
        if low in {".env.example", ".env.sample", ".env.template", ".env.dist"}:
            continue
        return token
    return None


class ShellSecretDumpGuard:
    """Closed-world shell secret-dump guard combining ``GitHold``, secret files, and harness logs."""

    def __init__(self, git_hold: GitHold | None = None, extra_rules: Sequence[_HoldRule] = ()) -> None:
        self.git_hold = git_hold if git_hold is not None else GitHold()
        self._rules: tuple[_HoldRule, ...] = _SECRET_FILE_RULES + tuple(extra_rules)

    def check(self, command: str) -> SecretDumpHold | None:
        """Inspect a shell command before execution; return ``SecretDumpHold`` if held, else ``None``."""
        if not isinstance(command, str) or not command.strip():
            return None
        normalized = normalize_command_text(command)
        candidates = (normalized,) if normalized == command else (normalized, command)

        # 1. GitHold (git config / git credential / .git/config / ~/.gitconfig / .git-credentials)
        git_hit = self.git_hold.check(command)
        if git_hit is not None:
            return git_hit

        # 2. .env secret files (excluding .env.example / .env.sample / .env.template / .env.dist)
        for candidate in candidates:
            env_token = _match_env_file(candidate)
            if env_token is not None:
                return SecretDumpHold(
                    held=True,
                    category="env_file",
                    reason="чтение или вывод файла секретов .env",
                    matched=env_token[:120],
                )

        # 3. Other secret files (.netrc, ssh keys, Keychains, harness logs, env dumps)
        for rule in self._rules:
            for candidate in candidates:
                match = rule.pattern.search(candidate)
                if match is not None:
                    return SecretDumpHold(
                        held=True,
                        category=rule.category,
                        reason=rule.reason,
                        matched=match.group(0).strip()[:120],
                    )
        return None

    def is_held(self, command: str) -> bool:
        return self.check(command) is not None

    def check_many(self, commands: Iterable[str]) -> tuple[SecretDumpHold, ...]:
        hits: list[SecretDumpHold] = []
        for cmd in commands:
            hit = self.check(cmd)
            if hit is not None:
                hits.append(hit)
        return tuple(hits)


DEFAULT_GIT_HOLD = GitHold()
DEFAULT_SECRET_DUMP_GUARD = ShellSecretDumpGuard(git_hold=DEFAULT_GIT_HOLD)

# Exported catalog of closed-world rule categories for policy.toml / JEV integration.
SHELL_SECRET_DUMP_CATEGORIES: frozenset[str] = frozenset({
    "env_file",
    "netrc_file",
    "git_credentials_file",
    "git_config_file",
    "git_config_command",
    "git_credential_command",
    "secret_key_file",
    "harness_logs",
    "env_dump_command",
})


def check_shell_secret_dump(command: str) -> SecretDumpHold | None:
    """Check a shell command against the default closed-world secret-dump hold."""
    return DEFAULT_SECRET_DUMP_GUARD.check(command)


def is_shell_secret_dump(command: str) -> bool:
    """Return True if ``command`` is intercepted by the closed-world secret-dump hold."""
    return DEFAULT_SECRET_DUMP_GUARD.is_held(command)
