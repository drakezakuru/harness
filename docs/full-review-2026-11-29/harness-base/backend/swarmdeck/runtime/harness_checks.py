"""Harness check preparation and results; execution requires a trusted sandbox launcher.

No production launcher is configured or implemented here. A private working copy,
minimal environment, named argv and process group are NOT an isolation boundary.
The launcher must isolate uploaded code and own bounded execution and verified
termination of the whole sandbox, including descendants, before returning.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from harness.server_runtime import ServerRuntimeError, compute_result, copy_tree, tree_manifest
from harness.workspace_manifest import ManifestEntry, canonical_bytes, digest_of_bytes

from dontdo.guards import harness_operations as guard
from dontdo.guards.secrets import redact_text

MAX_OUTPUT_BYTES = 1 << 20  # сохраняем не больше 1 MiB на поток; остальное отбрасывается с пометкой
SETUP_DEADLINE_S = 60
MAX_ARTIFACTS = 50


async def _settle_worker(future: asyncio.Future) -> Any:
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(future)
            break
        except asyncio.CancelledError:
            cancelled = True
            if future.done():
                future.result()
                raise
        except BaseException:
            if cancelled:
                raise asyncio.CancelledError from None
            raise
    if cancelled:
        raise asyncio.CancelledError
    return result


async def _to_thread_settled(func, /, *args, **kwargs) -> Any:
    worker = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    return await _settle_worker(worker)


GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "harness", "GIT_AUTHOR_EMAIL": "harness@localhost",
    "GIT_COMMITTER_NAME": "harness", "GIT_COMMITTER_EMAIL": "harness@localhost",
}


class CheckLauncher(Protocol):
    """Trusted dependency supplied by server composition, never by a request.

    Implementations must provide an isolated check profile with separate attempt
    inventory, bounded resources/output/deadline and verified sandbox quiescence.
    They must not fall back to host execution. None is available in production yet.
    """

    async def run(
        self, argv: list[str], *, cwd: Path, env: dict[str, str], out: Path,
        err: Path, deadline_s: float,
    ) -> dict[str, Any]: ...


class CheckUnavailable(Exception):
    """Пресет нельзя выполнить: нет манифеста или инструмента. `code` — конкретная причина."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Plan:
    argv: list[str]
    git: bool = False


@dataclass
class CheckOutcome:
    """Итог пресета: статус (`completed|failed|unavailable`), exit status, ссылки на вывод, артефакты, инвентарь процессов."""

    status: str
    error_code: str | None
    exit_status: int | None
    stdout_ref: str | None = None
    stderr_ref: str | None = None
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    observation: dict[str, Any] = field(default_factory=dict)


def _python() -> str:
    return sys.executable


def _has_module(name: str) -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _package_scripts(root: Path) -> dict[str, Any] | None:
    path = root / "package.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise CheckUnavailable("package_json_invalid") from None
    scripts = data.get("scripts") if isinstance(data, dict) else None
    return scripts if isinstance(scripts, dict) else {}


def _python_project(root: Path) -> bool:
    return any((root / name).is_file() for name in ("pyproject.toml", "setup.py", "setup.cfg", "pytest.ini", "tox.ini"))


def _npm(script: str, root: Path) -> Plan:
    scripts = _package_scripts(root)
    if scripts is None or not isinstance(scripts.get(script), str):
        raise CheckUnavailable("no_package_script")
    if shutil.which("npm") is None:
        raise CheckUnavailable("toolchain_missing")
    return Plan(["npm", "run", "--silent", script])


def plan_for(preset: str, root: Path) -> Plan:
    """Именованный argv пресета для содержимого `root`. Нет манифеста/инструмента — `CheckUnavailable` с кодом причины."""
    guard.check_preset_name(preset)
    if preset in ("git-status", "git-diff"):
        if shutil.which("git") is None:
            raise CheckUnavailable("toolchain_missing")
        argv = (["git", "status", "--porcelain=v1", "--untracked-files=all"] if preset == "git-status"
                else ["git", "diff", "--no-ext-diff", "--no-color", "--no-textconv", "HEAD"])
        return Plan(guard.check_preset_argv(preset, argv), git=True)
    if preset == "pytest":
        if not any(root.rglob("test_*.py")) and not any(root.rglob("*_test.py")):
            raise CheckUnavailable("no_tests")
        if not _has_module("pytest"):
            raise CheckUnavailable("toolchain_missing")
        return Plan(guard.check_preset_argv(preset, [_python(), "-m", "pytest", "-p", "no:cacheprovider", "-q"]))
    if preset == "typecheck":
        if _package_scripts(root) is not None and "typecheck" in (_package_scripts(root) or {}):
            return Plan(guard.check_preset_argv(preset, _npm("typecheck", root).argv))
        if not _python_project(root) and not (root / "mypy.ini").is_file():
            raise CheckUnavailable("no_manifest")
        if not _has_module("mypy"):
            raise CheckUnavailable("toolchain_missing")
        return Plan(guard.check_preset_argv(preset, [_python(), "-m", "mypy", "."]))
    if preset == "test":
        if _package_scripts(root) is not None:
            return Plan(guard.check_preset_argv(preset, _npm("test", root).argv))
        if not any(root.rglob("test*.py")):
            raise CheckUnavailable("no_tests")
        return Plan(guard.check_preset_argv(preset, [_python(), "-m", "unittest", "discover", "-s", ".", "-t", "."]))
    if _package_scripts(root) is not None:  # build
        return Plan(guard.check_preset_argv(preset, _npm("build", root).argv))
    if not (root / "pyproject.toml").is_file():
        raise CheckUnavailable("no_manifest")
    if not _has_module("build"):
        raise CheckUnavailable("toolchain_missing")
    return Plan(guard.check_preset_argv(preset, [_python(), "-m", "build", "--no-isolation", "--outdir", "dist"]))


def _materialize(source: Path, work: Path, manifest: tuple[ManifestEntry, ...]) -> None:
    """Изменяемая копия входа: опубликованный вход read-only, поэтому режимы берутся из манифеста ревизии."""
    copy_tree(source, work)
    for entry in manifest:
        os.chmod(work / entry.path, entry.mode, follow_symlinks=False)


def _env(home: Path, *, git: bool) -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
           "PYTHONDONTWRITEBYTECODE": "1", "CI": "1", "NO_COLOR": "1", "TMPDIR": str(home)}
    if git:
        env.update(GIT_ENV)
    return env


def _publish_output(src: Path, dst: Path) -> int:
    """Редактированная и ограниченная копия вывода. Возвращает число отброшенных байт."""
    data = src.read_bytes()
    dropped = max(0, len(data) - MAX_OUTPUT_BYTES)
    text = data[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace")
    clean, _ = redact_text(text)
    dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    dst.write_text(clean, encoding="utf-8")
    os.chmod(dst, 0o600)
    return dropped


def _apply_overlay(work: Path, overlay: Path | None, deleted: list[str], known: set[str]) -> list[str]:
    if overlay is not None:
        for rel in deleted:
            target = work / rel
            if target.is_file():
                target.unlink()
        if overlay.is_dir():
            for path in sorted(overlay.rglob("*")):
                if path.is_file() and not path.is_symlink():
                    dest = work / path.relative_to(overlay)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, dest)
                    os.chmod(dest, path.stat().st_mode & 0o777)
    return (
        sorted(
            path.relative_to(overlay).as_posix()
            for path in overlay.rglob("*")
            if overlay is not None
            and path.is_file()
            and not path.is_symlink()
            and path.relative_to(overlay).as_posix() not in known
        )
        if overlay is not None
        else []
    )


async def _git_setup(work: Path, env: dict[str, str], overlay: Path | None, deleted: list[str], known: set[str], out: Path, err: Path, launcher: CheckLauncher) -> str | None:
    """Базовая линия = входная ревизия (коммит); затем накладывается результат прогона. Возвращает код ошибки."""
    steps = [["git", "init", "-q"], ["git", "add", "-A", "-f"], ["git", "commit", "-q", "-m", "input", "--allow-empty",
                                                                "--no-verify", "--no-gpg-sign"]]
    for argv in steps:
        res = await launcher.run(argv, cwd=work, env=env, out=out, err=err, deadline_s=SETUP_DEADLINE_S)
        if not res["spawned"] or res["exit_status"] != 0:
            return "git_setup_failed"
    fresh = await _to_thread_settled(_apply_overlay, work, overlay, deleted, known)
    for start in range(0, len(fresh), 100):  # новые файлы видны git как «добавлены» (намерение), удаления остаются удалениями
        res = await launcher.run(["git", "add", "-N", "-f", "--", *fresh[start:start + 100]], cwd=work, env=env, out=out, err=err,
                         deadline_s=SETUP_DEADLINE_S)
        if not res["spawned"] or res["exit_status"] != 0:
            return "git_setup_failed"
    return None


async def run_check(
    *, preset: str, source: Path, manifest: tuple[ManifestEntry, ...], input_digest: str, work_root: Path, out_root: Path, out_prefix: str, deadline_s: int,
    overlay: Path | None = None, deleted: list[str] | None = None, launcher: CheckLauncher | None = None,
) -> CheckOutcome:
    """Копия `source` → `work_root/work`; сверка с `input_digest`; запуск пресета; вывод и артефакты в `out_root`.

    `out_root/<out_prefix>/` получает stdout/stderr/artifacts; `work_root` удаляется целиком по завершении.
    """
    if launcher is None:
        return CheckOutcome("unavailable", "sandbox_unconfigured", None,
                            observation={"isolation": "unavailable", "spawned": False})
    guard.check_preset_name(preset)
    deadline_s = guard.check_deadline(deadline_s)
    work = work_root / "work"
    out_dir = out_root / out_prefix
    obs: dict[str, Any] = {"preset": preset}
    try:
        shutil.rmtree(work_root, ignore_errors=True)
        await _to_thread_settled(work_root.mkdir, parents=True, mode=0o700)
        shutil.rmtree(out_dir, ignore_errors=True)  # повтор попытки начинается с чистого вывода
        out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            await _to_thread_settled(_materialize, source, work, manifest)
            before = await asyncio.to_thread(tree_manifest, work)
        except ServerRuntimeError as exc:
            return CheckOutcome("failed", f"input_{exc}", None, observation=obs)
        if digest_of_bytes(canonical_bytes(before)) != input_digest:
            return CheckOutcome("failed", "input_mismatch", None, observation=obs)
        try:
            plan = plan_for(preset, work)
        except CheckUnavailable as unavailable:
            obs["unavailable"] = unavailable.code
            return CheckOutcome("unavailable", unavailable.code, None, observation=obs)
        home = work_root / "home"
        home.mkdir(mode=0o700)
        env = _env(home, git=plan.git)
        raw_out, raw_err = work_root / "stdout.raw", work_root / "stderr.raw"
        if plan.git:
            failure = await _git_setup(work, env, overlay, deleted or [], {e.path for e in manifest}, raw_out, raw_err, launcher)
            if failure is not None:
                return CheckOutcome("failed", failure, None, observation=obs)
        shown = [os.path.basename(plan.argv[0]), *plan.argv[1:]]  # без абсолютного пути интерпретатора сервера
        obs["argv"] = shown
        result = await launcher.run(plan.argv, cwd=work, env=env, out=raw_out, err=raw_err, deadline_s=deadline_s)
        obs["process"] = {key: result[key] for key in ("seen", "survivors", "duration_ms", "timed_out", "output_overflow")
                          if key in result} | {"survivors_remaining": result.get("survivors_remaining", [])}
        if not result["spawned"]:
            return CheckOutcome("unavailable", "spawn_failed", None, observation=obs | {"spawn_error": result["error"]})
        stdout_ref = f"{out_prefix}/stdout.txt"
        stderr_ref = f"{out_prefix}/stderr.txt"
        obs["stdout_dropped"] = _publish_output(raw_out, out_root / stdout_ref)
        obs["stderr_dropped"] = _publish_output(raw_err, out_root / stderr_ref)
        artifacts: list[dict[str, Any]] = []
        if not plan.git:
            try:
                produced = await _to_thread_settled(compute_result, before, work, out_dir / "artifacts")
                artifacts = [{"path": e.path, "size": e.size, "sha256": e.sha256, "ref": f"{out_prefix}/artifacts/{e.path}"}
                             for e in produced.files[:MAX_ARTIFACTS]]
                obs["artifacts_total"] = len(produced.files)
                obs["deleted_by_check"] = list(produced.deleted)[:MAX_ARTIFACTS]
            except ServerRuntimeError as exc:
                obs["artifacts_error"] = str(exc)
        code = result["exit_status"]
        if result["timed_out"]:
            return CheckOutcome("failed", "deadline_exceeded", code, stdout_ref, stderr_ref, artifacts, obs)
        if result["output_overflow"]:
            return CheckOutcome("failed", "output_overflow", code, stdout_ref, stderr_ref, artifacts, obs)
        if code != 0:
            return CheckOutcome("failed", "exit_nonzero", code, stdout_ref, stderr_ref, artifacts, obs)
        return CheckOutcome("completed", None, 0, stdout_ref, stderr_ref, artifacts, obs)
    finally:
        await _to_thread_settled(shutil.rmtree, work_root, True)
