"""Deterministic zero-step preflight: detect toolchain and check commands before turn 1.

Read-only, bounded file reads, no LLM steps, no subprocesses.
"""

from __future__ import annotations

import json
import os
import stat
import re
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAX_READ_BYTES = 64 * 1024
BUDGET_MS = 150.0
_SCRIPT_NAMES = ("test", "lint", "build", "typecheck", "check", "format")
_MAKE_TARGETS = ("test", "check", "lint", "build", "format", "typecheck")


@dataclass(frozen=True)
class PreflightResult:
    root: str
    toolchains: tuple[str, ...] = ()
    commands: dict[str, tuple[str, ...]] = field(default_factory=dict)
    elapsed_ms: float = 0.0
    llm_steps: int = 0
    within_budget: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "toolchains": list(self.toolchains),
            "commands": {k: list(v) for k, v in self.commands.items()},
            "elapsed_ms": round(self.elapsed_ms, 3),
            "llm_steps": self.llm_steps,
            "within_budget": self.within_budget,
        }

    def summary(self) -> str:
        if not self.toolchains:
            return "preflight: no recognized toolchain"
        parts = [f"toolchains={','.join(self.toolchains)}"]
        for kind, cmds in sorted(self.commands.items()):
            parts.append(f"{kind}={'; '.join(cmds)}")
        return "preflight: " + " | ".join(parts)


def _read(path: Path) -> str | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return None
            return fh.read(MAX_READ_BYTES).decode("utf-8", "replace")
    except OSError:
        return None


def _add(cmds: dict[str, list[str]], kind: str, cmd: str) -> None:
    bucket = cmds.setdefault(kind, [])
    if cmd not in bucket:
        bucket.append(cmd)


def _python(root: Path, tools: list[str], cmds: dict[str, list[str]]) -> None:
    text = _read(root / "pyproject.toml")
    has_cfg = any((root / n).is_file() for n in ("pytest.ini", "tox.ini", "setup.cfg"))
    if text is None and not has_cfg and not (root / "requirements.txt").is_file():
        return
    tools.append("python")
    data: dict[str, Any] = {}
    if text is not None:
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            data = {}
    tool = data.get("tool", {}) if isinstance(data.get("tool"), dict) else {}
    if "pytest" in tool or has_cfg or (root / "tests").is_dir():
        _add(cmds, "test", "pytest -q")
    if "ruff" in tool:
        _add(cmds, "lint", "ruff check .")
    if "mypy" in tool:
        _add(cmds, "typecheck", "mypy .")


def _node(root: Path, tools: list[str], cmds: dict[str, list[str]]) -> None:
    text = _read(root / "package.json")
    if text is None:
        return
    tools.append("node")
    try:
        raw = json.loads(text)
        scripts = raw.get("scripts", {}) if isinstance(raw, dict) else {}
    except ValueError:
        return
    if not isinstance(scripts, dict):
        return
    runner = "npm run"
    if (root / "pnpm-lock.yaml").is_file():
        runner = "pnpm run"
    elif (root / "yarn.lock").is_file():
        runner = "yarn"
    elif (root / "bun.lock").is_file() or (root / "bun.lockb").is_file():
        runner = "bun run"
    for name in _SCRIPT_NAMES:
        if name in scripts:
            cmd = "npm test" if name == "test" and runner == "npm run" else f"{runner} {name}"
            _add(cmds, name, cmd)


def _makefile(root: Path, tools: list[str], cmds: dict[str, list[str]]) -> None:
    text = _read(root / "Makefile")
    if text is None:
        return
    tools.append("make")
    for target in _MAKE_TARGETS:
        if re.search(rf"^{target}[ \t]*:(?!=)", text, re.M):
            _add(cmds, target, f"make {target}")


def detect(root: str | Path) -> PreflightResult:
    start = time.perf_counter()
    base = Path(root)
    tools: list[str] = []
    cmds: dict[str, list[str]] = {}
    if base.is_dir():
        _python(base, tools, cmds)
        _node(base, tools, cmds)
        if (base / "Cargo.toml").is_file():
            tools.append("cargo")
            for kind, c in (
                ("test", "cargo test"),
                ("build", "cargo build"),
                ("lint", "cargo clippy"),
                ("check", "cargo check"),
            ):
                _add(cmds, kind, c)
        if (base / "go.mod").is_file():
            tools.append("go")
            for kind, c in (
                ("test", "go test ./..."),
                ("build", "go build ./..."),
                ("lint", "go vet ./..."),
            ):
                _add(cmds, kind, c)
        _makefile(base, tools, cmds)
    elapsed = (time.perf_counter() - start) * 1000.0
    return PreflightResult(
        root=str(base),
        toolchains=tuple(tools),
        commands={k: tuple(v) for k, v in cmds.items()},
        elapsed_ms=elapsed,
        llm_steps=0,
        within_budget=elapsed < BUDGET_MS,
    )
