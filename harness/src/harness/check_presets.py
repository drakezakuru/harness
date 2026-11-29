"""Пресеты серверных проверок: закрытый белый список именованных argv и ограниченный запуск.

Белый список и правила argv — `dontdo.guards.harness_operations` (B17/B40): только `pytest`, `typecheck`,
`test`, `build`, `git-status`, `git-diff`; без shell, без инлайн-кода, срок 1..600 с. План команды выбирается
по содержимому рабочей копии (npm-скрипт package.json либо штатный python-инструмент), как в серверном
`swarmdeck.runtime.harness_checks.plan_for`, но без зависимости от backend.

Запуск — обычный subprocess с новой сессией процесса, таймаутом и принудительным завершением всей группы
процессов. Это НЕ граница изоляции: запуск недоверенного кода требует доверенного песочничного лаунчера
(см. `swarmdeck.runtime.harness_checks.CheckLauncher`). Вывод ограничен 1 MiB на поток и редактируется
(`dontdo.guards.secrets.redact_text`) перед возвратом.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from dontdo.guards import harness_operations as guard
from dontdo.guards.secrets import redact_text

PRESETS = guard.PRESETS
MAX_OUTPUT_BYTES = 1 << 20
SETUP_DEADLINE_S = 60
_POLL_S = 0.05

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "harness", "GIT_AUTHOR_EMAIL": "harness@localhost",
    "GIT_COMMITTER_NAME": "harness", "GIT_COMMITTER_EMAIL": "harness@localhost",
}


class CheckUnavailable(Exception):
    """Пресет нельзя выполнить: нет манифеста или инструмента. `code` — конкретная причина."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Plan:
    argv: list[str]
    git: bool = False


@dataclass(frozen=True)
class CheckResult:
    """Итог пресета: `completed|failed|unavailable|cancelled`, код ошибки, exit status и редактированный вывод."""

    preset: str
    status: str
    error_code: str | None
    exit_status: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    duration_ms: int = 0


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _package_scripts(root: Path) -> dict[str, object] | None:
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
    root = Path(root)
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
        return Plan(guard.check_preset_argv(preset, [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q"]))
    if preset == "typecheck":
        scripts = _package_scripts(root)
        if scripts is not None and "typecheck" in scripts:
            return Plan(guard.check_preset_argv(preset, _npm("typecheck", root).argv))
        if not _python_project(root) and not (root / "mypy.ini").is_file():
            raise CheckUnavailable("no_manifest")
        if not _has_module("mypy"):
            raise CheckUnavailable("toolchain_missing")
        return Plan(guard.check_preset_argv(preset, [sys.executable, "-m", "mypy", "."]))
    if preset == "test":
        if _package_scripts(root) is not None:
            return Plan(guard.check_preset_argv(preset, _npm("test", root).argv))
        if not any(root.rglob("test*.py")):
            raise CheckUnavailable("no_tests")
        return Plan(guard.check_preset_argv(preset, [sys.executable, "-m", "unittest", "discover", "-s", ".", "-t", "."]))
    if _package_scripts(root) is not None:  # build
        return Plan(guard.check_preset_argv(preset, _npm("build", root).argv))
    if not (root / "pyproject.toml").is_file():
        raise CheckUnavailable("no_manifest")
    if not _has_module("build"):
        raise CheckUnavailable("toolchain_missing")
    return Plan(guard.check_preset_argv(preset, [sys.executable, "-m", "build", "--no-isolation", "--outdir", "dist"]))


def _env(home: Path, *, git: bool) -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
           "PYTHONDONTWRITEBYTECODE": "1", "CI": "1", "NO_COLOR": "1", "TMPDIR": str(home)}
    if git:
        env.update(GIT_ENV)
    return env


def _bounded_output(path: Path) -> str:
    data = path.read_bytes()[:MAX_OUTPUT_BYTES]
    clean, _ = redact_text(data.decode("utf-8", errors="replace"))
    return clean


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    """Завершить всю группу процессов (лидер уже в новой сессии) и дождаться фактического выхода."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()
    proc.wait()


def _git_setup(root: Path, env: dict[str, str]) -> str | None:
    """Базовая линия git-пресета = входная копия (коммит). Фиксированные argv настройки, не пользовательский ввод."""
    if (root / ".git").exists():
        return None
    for argv in (["git", "init", "-q"], ["git", "add", "-A", "-f"],
                 ["git", "commit", "-q", "-m", "input", "--allow-empty", "--no-verify", "--no-gpg-sign"]):
        try:
            done = subprocess.run(argv, check=False, cwd=root, env=env, shell=False, capture_output=True, timeout=SETUP_DEADLINE_S)
        except (OSError, subprocess.TimeoutExpired):
            return "git_setup_failed"
        if done.returncode != 0:
            return "git_setup_failed"
    return None


def run_preset(
    preset: str, root: Path, *, deadline_s: int = 120,
    should_stop: Callable[[], bool] = lambda: False, clock: Callable[[], float] = time.monotonic,
) -> CheckResult:
    """Выполнить пресет в `root` с таймаутом и кооперативной остановкой; вывод ограничен и редактирован.

    Остановка (`should_stop`) и таймаут убивают всю группу процессов и ждут её выхода: результат возвращается
    только после фактического завершения исполнителя.
    """
    guard.check_preset_name(preset)
    deadline_s = guard.check_deadline(deadline_s)
    root = Path(root)
    started = clock()
    try:
        plan = plan_for(preset, root)
    except CheckUnavailable as exc:
        return CheckResult(preset, "unavailable", exc.code, None)
    with tempfile.TemporaryDirectory(prefix="harness-check-") as tmp:
        home = Path(tmp) / "home"
        home.mkdir(mode=0o700)
        env = _env(home, git=plan.git)
        if plan.git:
            failure = _git_setup(root, env)
            if failure is not None:
                return CheckResult(preset, "failed", failure, None)
        out_path, err_path = Path(tmp) / "stdout.raw", Path(tmp) / "stderr.raw"
        with open(out_path, "wb") as fout, open(err_path, "wb") as ferr:
            try:
                proc = subprocess.Popen(plan.argv, cwd=root, env=env, shell=False,
                                        stdout=fout, stderr=ferr, start_new_session=True)
            except OSError:
                return CheckResult(preset, "unavailable", "spawn_failed", None)
            timed_out = stopped = False
            while proc.poll() is None:
                if should_stop():
                    stopped = True
                elif clock() - started >= deadline_s:
                    timed_out = True
                if stopped or timed_out:
                    _kill_group(proc)
                    break
                time.sleep(_POLL_S)
            proc.wait()
        duration_ms = max(0, int((clock() - started) * 1000))
        stdout, stderr = _bounded_output(out_path), _bounded_output(err_path)
        code = proc.returncode
        if stopped:
            return CheckResult(preset, "cancelled", "stop_requested", code, stdout, stderr, False, duration_ms)
        if timed_out:
            return CheckResult(preset, "failed", "deadline_exceeded", code, stdout, stderr, True, duration_ms)
        if code != 0:
            return CheckResult(preset, "failed", "exit_nonzero", code, stdout, stderr, False, duration_ms)
        return CheckResult(preset, "completed", None, 0, stdout, stderr, False, duration_ms)


__all__ = ["PRESETS", "CheckResult", "CheckUnavailable", "Plan", "plan_for", "run_preset"]
