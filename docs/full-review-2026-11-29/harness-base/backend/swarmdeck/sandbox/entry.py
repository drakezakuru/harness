"""Внутренняя точка входа coder-контейнера; сеть и БД здесь не используются."""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from dontdo.guards.base import GuardViolation
from dontdo.guards.paths import open_parent_at, open_regular_file, safe_relative_name
from dontdo.guards.secrets import assert_no_secrets, redact_text
from swarmdeck.agents.adapters.base import build_env, run_chain
from swarmdeck.agents.adapters.registry import parse_chain
from swarmdeck.agents.contracts import AgentBootstrap, parse_bootstrap

META = Path(".swarmdeck")
MAX_INPUT = 256 * 1024
MAX_RESULT = 512 * 1024
MAX_FILES = 5000
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{32,256}$")


def _pairs_no_duplicates(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _read(workdir: Path, relative: str, *, limit: int = MAX_INPUT) -> bytes:
    root_fd = os.open(workdir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = open_regular_file(root_fd, relative)
        try:
            info = os.fstat(fd)
            if info.st_size > limit:
                raise ValueError("input too large")
            chunks = bytearray()
            while chunk := os.read(fd, min(65536, limit + 1 - len(chunks))):
                chunks.extend(chunk)
                if len(chunks) > limit:
                    raise ValueError("input too large")
            return bytes(chunks)
        finally:
            os.close(fd)
    finally:
        os.close(root_fd)


def _json(data: bytes) -> Any:
    return json.loads(data.decode("utf-8", errors="strict"), object_pairs_hook=_pairs_no_duplicates)


def _gateway(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("invalid gateway")
    return value


def _created_files(workdir: Path) -> list[str]:
    files: list[str] = []
    for root, directories, names in os.walk(workdir, followlinks=False):
        current = Path(root)
        if current == workdir and META.name in directories:
            directories.remove(META.name)
        directories[:] = [name for name in directories if not (current / name).is_symlink()]
        for name in names:
            path = current / name
            if path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(workdir).as_posix()
            try:
                safe_relative_name(relative)
            except GuardViolation:
                continue
            files.append(relative)
            if len(files) > MAX_FILES:
                raise ValueError("too many output files")
    files.sort()
    assert_no_secrets(files)
    return files


def _write_result(workdir: Path, result: dict[str, Any]) -> None:
    assert_no_secrets(result)
    payload = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_RESULT:
        raise ValueError("result too large")
    root_fd = os.open(workdir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parent_fd, basename = open_parent_at(root_fd, ".swarmdeck/result.json")
        try:
            fd = os.open(
                basename,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=parent_fd,
            )
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError("result is not a regular file")
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "wb", closefd=False) as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
            finally:
                os.close(fd)
        finally:
            os.close(parent_fd)
    finally:
        os.close(root_fd)


async def execute(workdir: Path = Path("/work"), *, environ: Mapping[str, str] | None = None) -> int:
    source = os.environ if environ is None else environ
    workdir = await asyncio.to_thread(workdir.resolve, strict=True)
    result: dict[str, Any] = {"run_id": None, "task_id": None, "outcome": "failed", "summary": "Исполнение не завершено.", "limitations": [], "files": []}
    try:
        raw_bootstrap = _json(_read(workdir, ".swarmdeck/bootstrap.json"))
        if not isinstance(raw_bootstrap, dict):
            raise ValueError("invalid bootstrap")
        bootstrap: AgentBootstrap = parse_bootstrap(raw_bootstrap)
        result["run_id"], result["task_id"] = bootstrap.run_id, bootstrap.task_id
        goal = _read(workdir, ".swarmdeck/goal.txt").decode("utf-8", errors="strict")
        if goal != bootstrap.goal:
            raise ValueError("goal mismatch")
        chain = _json(_read(workdir, ".swarmdeck/chain.json"))
        if not isinstance(chain, dict):
            raise ValueError("invalid chain")
        token = source.get("SWARMDECK_RUN_TOKEN", "")
        if not _TOKEN.fullmatch(token):
            raise ValueError("invalid run token")
        gateway = _gateway(source.get("SWARMDECK_GATEWAY_URL", ""))
        specs = parse_chain(chain)
        env = build_env(
            {"SWARMDECK_RUN_TOKEN": token, "SWARMDECK_GATEWAY_URL": gateway}, base=source, workdir=workdir
        )
        if bootstrap.role != "coder":
            raise ValueError("unsupported sandbox role")
        report = await run_chain(
            specs, workdir=workdir, goal_file=workdir / ".swarmdeck/goal.txt", env=env
        )
        files = _created_files(workdir)
        outcome = report.outcome if report.outcome in {"completed", "partial", "failed"} else "failed"
        note = report.note or f"Цепочка CLI завершилась: {outcome}."
        summary = redact_text(note)[0][:2000]
        limitations = [] if outcome == "completed" else ["Внутренний CLI не подтвердил полное выполнение."]
        result.update(outcome=outcome, summary=summary, limitations=limitations, files=files)
    except Exception as exc:  # повреждённый bootstrap/вход/результат не должен выглядеть успешным
        result.update(
            outcome="failed",
            summary=f"Запуск отклонён ({type(exc).__name__}).",
            limitations=["Внутренний CLI не подтвердил полное выполнение."],
        )
    try:
        _write_result(workdir, result)
    except Exception:
        return 1
    return 0 if result["outcome"] == "completed" else 1


def main() -> int:
    return asyncio.run(execute())


if __name__ == "__main__":
    sys.exit(main())
