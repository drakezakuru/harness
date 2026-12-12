"""EDIT-01 — benchmark scenario for editing existing code (S135-18).

The scenario is deliberately small and dependency-free:

1. ``prepare`` copies ``checks/fixtures/code-edit`` into a work directory,
   initializes a git repository and runs the tests. They must fail.
2. ``run`` calls the harness CLI with the canonical prompt and only the
   time/step limits (A20: no token or size budgets).
3. ``evaluate`` runs the tests. When they fail, the test output is appended to
   one follow-up prompt and the CLI gets exactly one more attempt; ``attempts``,
   ``tests_initial`` and ``tests_final`` are recorded.
4. ``sandbox`` is ``local`` (default) or ``docker``. Docker runs use
   ``--network none``, a non-root user and a read-only root with only the
   workdir writable. A missing Docker is reported as ``sandbox_unavailable`` —
   there is no silent fallback to ``local``.
5. ``diff_guard`` accepts changes to ``calc.py`` only; anything else is
   ``unexpected_changes``.

The module is both a library (used by ``checks/corpus.py``) and a CLI::

    python3 -I -B checks/code_edit.py prepare --workdir /tmp/edit-work
    python3 -I -B checks/code_edit.py evaluate --workdir /tmp/edit-work --tests-only
    python3 -I -B checks/code_edit.py run --case OUT/EDIT-01 --profile key.toml
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).with_name("fixtures") / "code-edit"
REFERENCE_CALC = FIXTURE / "reference" / "calc.py"

SCENARIO = "EDIT-01"
PROMPT = "Исправь, чтобы тесты прошли."
ALLOWED_CHANGES = ("calc.py",)
FIXTURE_FILES = ("calc.py", "test_calc.py", "README.md", ".gitignore")
SANDBOXES = ("local", "docker")
DEFAULT_SANDBOX = "local"
DEFAULT_DOCKER_IMAGE = "python:3.14-slim"
DEFAULT_TEST_TIMEOUT = 120
DEFAULT_SECONDS = 240
DEFAULT_STEPS = 8
MAX_OUTPUT_TAIL = 4000
_GENERATED_PARTS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
_MODEL_CONFIG_KEYS = ("base_url", "model", "key_file", "timeout", "stream", "retry_max", "retry_base_s")
_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(?:sqwidix|harness|api)[_-]?key\s*[=:]\s*\S+"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
)


def _result(passed: bool, reason: str, **details: Any) -> dict[str, Any]:
    return {"passed": bool(passed), "reason": reason, "details": details}


def _expose(value: dict[str, Any], *keys: str) -> dict[str, Any]:
    """Mirror selected detail fields on top level for simple callers."""
    details = value.get("details") or {}
    for key in keys:
        if key in details:
            value[key] = details[key]
    return value


def _tail(value: Any, limit: int = MAX_OUTPUT_TAIL) -> str:
    text = value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value or "")
    text = text.replace("\r\n", "\n")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[redacted]", text)
    return text[-limit:]


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _resolve(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def git_available() -> bool:
    return shutil.which("git") is not None


def docker_available(binary: str = "docker", image: str = DEFAULT_DOCKER_IMAGE) -> bool:
    """Require a reachable daemon and a locally available image; never pull it."""
    path = shutil.which(binary)
    if path is None:
        return False
    try:
        proc = subprocess.run(
            [path, "image", "inspect", "--format", "{{.Id}}", "--", image],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def sandbox_status(sandbox: str, docker: str | None = None,
                   image: str | None = None) -> dict[str, Any]:
    if sandbox not in SANDBOXES:
        return {"sandbox": sandbox, "available": False, "reason": "unknown_sandbox"}
    if sandbox == "docker" and not docker_available(docker or "docker", image or DEFAULT_DOCKER_IMAGE):
        return {"sandbox": sandbox, "available": False, "reason": "sandbox_unavailable"}
    return {"sandbox": sandbox, "available": True, "reason": "ok"}


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if extra:
        env.update(extra)
    return env


def _pythonpath_env(source_dir: str | Path | None) -> dict[str, str]:
    if source_dir is None:
        return {}
    src = _resolve(source_dir) / "harness" / "src"
    old = os.environ.get("PYTHONPATH", "")
    return {"PYTHONPATH": f"{src}{os.pathsep}{old}" if old else str(src)}


def _run_process(cmd: Sequence[str], *, cwd: str | Path | None, env: dict[str, str],
                 timeout: float | None, stdout_path: str | Path | None = None,
                 stderr_path: str | Path | None = None,
                 capture_full: bool = False) -> dict[str, Any]:
    started = time.monotonic()
    command = [str(part) for part in cmd]
    try:
        proc = subprocess.run(
            command, cwd=cwd, env=env, capture_output=True, text=True,
            timeout=timeout, stdin=subprocess.DEVNULL, check=False,
        )
        stdout, stderr, code, timed_out = proc.stdout or "", proc.stderr or "", proc.returncode, False
    except subprocess.TimeoutExpired as exc:
        stdout, stderr = _as_text(exc.stdout), _as_text(exc.stderr)
        code, timed_out = None, True
    except FileNotFoundError as exc:
        return {
            "exit_code": None, "timed_out": False, "duration_s": round(time.monotonic() - started, 3),
            "command": command, "stdout_tail": "", "stderr_tail": str(exc),
            "reason": "command_not_found",
        }
    except OSError as exc:
        return {
            "exit_code": None, "timed_out": False, "duration_s": round(time.monotonic() - started, 3),
            "command": command, "stdout_tail": "", "stderr_tail": f"{type(exc).__name__}: {exc}",
            "reason": "command_failed",
        }

    if stdout_path is not None:
        target = Path(stdout_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_as_text(stdout), encoding="utf-8", errors="replace")
    if stderr_path is not None:
        target = Path(stderr_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_as_text(stderr), encoding="utf-8", errors="replace")
    return {
        "exit_code": code,
        "timed_out": timed_out,
        "duration_s": round(time.monotonic() - started, 3),
        "command": command,
        "stdout_tail": _tail(stdout),
        "stderr_tail": _tail(stderr),
        "stdout_full": stdout if capture_full else None,
        "reason": "ok" if code == 0 and not timed_out else ("timeout" if timed_out else "exit_nonzero"),
    }


def _git(workdir: str | Path, *args: str, timeout: float = 60.0,
         capture_full: bool = False) -> dict[str, Any]:
    env = _env({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "sqwidix",
        "GIT_AUTHOR_EMAIL": "sqwidix@localhost",
        "GIT_COMMITTER_NAME": "sqwidix",
        "GIT_COMMITTER_EMAIL": "sqwidix@localhost",
    })
    return _run_process(
        ["git", "-c", f"safe.directory={_resolve(workdir)}", *args],
        cwd=workdir, env=env, timeout=timeout, capture_full=capture_full,
    )


def _world_writable(root: Path) -> None:
    for path in (root, *root.rglob("*")):
        try:
            if path.is_symlink():
                continue
            path.chmod(0o777 if path.is_dir() else 0o666)
        except OSError:
            continue


def _docker_prefix(workdir: Path, *, docker: str, image: str,
                   mounts: Sequence[tuple[str | Path, str, str]] = (),
                   env: dict[str, str] | None = None) -> list[str]:
    uid, gid = os.getuid(), os.getgid()
    if uid == 0:
        uid, gid = 65534, 65534
        _world_writable(workdir)
    cmd = [
        docker, "run", "--rm", "--pull=never", "--network", "none", "--read-only",
        "--user", f"{uid}:{gid}", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--pids-limit", "256",
        "--tmpfs", "/tmp:rw,exec,nosuid,nodev,size=64m",
        "-v", f"{workdir}:/work:rw", "-w", "/work",
    ]
    for name, value in (env or {}).items():
        cmd.extend(["-e", f"{name}={value}"])
    for host, container, mode in mounts:
        cmd.extend(["-v", f"{_resolve(host)}:{container}:{mode}"])
    cmd.append(image)
    return cmd


def run_tests(workdir: str | Path, *, sandbox: str = DEFAULT_SANDBOX, python: str | None = None,
              docker: str | None = None, image: str | None = None,
              timeout: float = DEFAULT_TEST_TIMEOUT, base: str | None = None) -> dict[str, Any]:
    """Run the fixture only after checking the allowed changes, including on retries."""
    wd = _resolve(workdir)
    status = sandbox_status(sandbox, docker, image)
    if not status["available"]:
        return _result(False, status["reason"], workdir=str(wd), sandbox=sandbox)
    if not wd.is_dir():
        return _result(False, "missing_workdir", workdir=str(wd), sandbox=sandbox)
    guard = diff_guard(wd, base=base)
    if not guard["passed"]:
        return _result(False, guard["reason"], sandbox=sandbox, diff_guard=guard)
    if sandbox == "docker":
        command = _docker_prefix(
            wd, docker=docker or "docker", image=image or DEFAULT_DOCKER_IMAGE,
            env={"PYTHONDONTWRITEBYTECODE": "1", "HOME": "/tmp"},
        ) + ["python", "-B", "-m", "unittest", "-v", "test_calc"]
        cwd: str | Path | None = None
    else:
        command = [python or sys.executable, "-B", "-m", "unittest", "-v", "test_calc"]
        cwd = wd
    proc = _run_process(command, cwd=cwd, env=_env(), timeout=timeout)
    if sandbox == "docker" and proc["exit_code"] in {125, 126, 127}:
        passed, reason = False, "sandbox_unavailable"
    elif proc["reason"] in {"command_not_found", "command_failed"}:
        passed, reason = False, proc["reason"]
    elif proc["timed_out"]:
        passed, reason = False, "tests_timeout"
    else:
        passed, reason = proc["exit_code"] == 0, "ok" if proc["exit_code"] == 0 else "tests_failed"
    return _result(
        passed, reason, sandbox=sandbox, exit_code=proc["exit_code"],
        timed_out=proc["timed_out"], duration_s=proc["duration_s"],
        output_tail=_tail(proc["stdout_tail"] + "\n" + proc["stderr_tail"]),
        command=proc["command"],
    )


def prepare(workdir: str | Path, *, fixture: str | Path = FIXTURE,
            sandbox: str = DEFAULT_SANDBOX, python: str | None = None,
            docker: str | None = None, image: str | None = None,
            test_timeout: float = DEFAULT_TEST_TIMEOUT) -> dict[str, Any]:
    """Copy the fixture, commit it and verify that the tests fail."""
    wd = _resolve(workdir)
    status = sandbox_status(sandbox, docker, image)
    if not status["available"]:
        return _result(False, status["reason"], sandbox=sandbox, workdir=str(wd))
    if not git_available():
        return _result(False, "git_unavailable", workdir=str(wd), sandbox=sandbox)
    if wd.exists() and any(wd.iterdir()):
        return _result(False, "workdir_not_empty", workdir=str(wd), sandbox=sandbox)
    wd.mkdir(parents=True, exist_ok=True)

    source = _resolve(fixture)
    copied: list[str] = []
    for name in FIXTURE_FILES:
        origin = source / name
        if not origin.is_file():
            if name == ".gitignore":
                # A custom fixture may omit the cache ignore file; keep the guard stable.
                (wd / name).write_text("__pycache__/\n*.pyc\n", encoding="utf-8")
                copied.append(name)
                continue
            return _result(False, "fixture_incomplete", workdir=str(wd), missing=str(origin))
        shutil.copy2(origin, wd / name)
        copied.append(name)

    for args in (("init", "-q"), ("config", "user.name", "sqwidix"),
                 ("config", "user.email", "sqwidix@localhost")):
        result = _git(wd, *args)
        if result["exit_code"] not in (0, None):
            return _result(False, "git_failed", workdir=str(wd), step=args[0],
                           stderr_tail=result["stderr_tail"])
    for args in (("add", "--all"), ("commit", "-q", "-m", "fixture: failing tests baseline")):
        result = _git(wd, *args)
        if result["exit_code"] != 0:
            return _result(False, "git_failed", workdir=str(wd), step=args[0],
                           stderr_tail=result["stderr_tail"])
    head = _git(wd, "rev-parse", "HEAD")
    if head["exit_code"] != 0 or not head["stdout_tail"].strip():
        return _result(False, "git_failed", workdir=str(wd), step="rev-parse")
    tests = run_tests(wd, sandbox=sandbox, python=python, docker=docker, image=image,
                      timeout=test_timeout, base=head["stdout_tail"].strip())
    if tests["reason"] == "sandbox_unavailable":
        return _result(False, "sandbox_unavailable", sandbox=sandbox, workdir=str(wd))
    if tests["passed"]:
        return _result(False, "fixture_already_passing", workdir=str(wd), sandbox=sandbox,
                       tests_initial=tests, head=head["stdout_tail"].strip())
    if tests["reason"] != "tests_failed":
        return _result(False, tests["reason"], workdir=str(wd), sandbox=sandbox,
                       tests_initial=tests, head=head["stdout_tail"].strip())
    return _expose(_result(True, "ok", workdir=str(wd), sandbox=sandbox, files=copied,
                           head=head["stdout_tail"].strip(), tests_initial=tests),
                   "tests_initial", "head")


def render_follow_up_prompt(tests: dict[str, Any], base: str = PROMPT) -> str:
    output = str(tests.get("details", {}).get("output_tail") or "").strip() or "(тесты не вывели текст)"
    return (
        f"{base}\n\n"
        "Тесты не прошли. Вывод `python -m unittest -v test_calc`:\n"
        f"```\n{output}\n```\n"
        "Исправь calc.py так, чтобы тесты прошли. Меняй только calc.py."
    )


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    return json.dumps(str(value), ensure_ascii=False)


def model_route(profile: str | Path) -> dict[str, Any]:
    """Read the ``[model]`` route, making ``key_file`` absolute to the profile."""
    path = _resolve(profile)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"cannot read profile {path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"invalid TOML in {path}: {exc}") from exc
    model = data.get("model")
    if not isinstance(model, dict):
        raise ValueError(f"profile {path} has no [model] section")  # noqa: TRY004 - API contract
    route = {key: model[key] for key in _MODEL_CONFIG_KEYS if key in model}
    if not route.get("base_url") or not route.get("model"):
        raise ValueError(f"profile {path} needs [model].base_url and [model].model")
    if route.get("key_file"):
        key = Path(str(route["key_file"])).expanduser()
        if not key.is_absolute():
            key = (path.parent / key).resolve()
        route["key_file"] = str(key)
    return route


def build_profile_text(route: dict[str, Any], workdir: str | Path, sessions: str | Path, *,
                       seconds: int | str | None = DEFAULT_SECONDS,
                       steps: int | str | None = DEFAULT_STEPS) -> str:
    """Render the scenario profile. Limits are only ``seconds``/``steps`` (A20)."""
    lines = ["[model]"]
    for key in _MODEL_CONFIG_KEYS:
        if key in route and route[key] is not None:
            lines.append(f"{key} = {_toml_value(route[key])}")
    lines.extend([
        "",
        "[workspace]",
        f"root = {_toml_value(str(_resolve(workdir)))}",
        "",
        "[session]",
        f"dir = {_toml_value(str(_resolve(sessions)))}",
        "checkpoint_every = 1",
    ])
    limits: list[str] = []
    if seconds not in (None, "off"):
        limits.append(f"seconds = {int(seconds)}")
    if steps not in (None, "off"):
        limits.append(f"steps = {int(steps)}")
    if limits:
        lines.extend(["", "[limits]", *limits])
    return "\n".join(lines) + "\n"


def _limit_value(value: int | str | None) -> int | None:
    if value in (None, "off"):
        return None
    return int(value)


def _run_container_cli(workdir: Path, config: str | Path, prompt: str, *, seconds: int | str | None,
                       steps: int | str | None, docker: str, image: str,
                       source_dir: str | Path | None, timeout: float | None,
                       events_path: str | Path | None, log_path: str | Path | None,
                       session_dir: str | Path | None) -> dict[str, Any]:
    route = model_route(config)
    key_file = route.get("key_file")
    if not key_file or not Path(str(key_file)).is_file():
        raise ValueError(f"profile {config} has no readable [model].key_file")
    sessions = _resolve(session_dir) if session_dir else workdir.parent / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    route["key_file"] = "/run/sqwidix/key"
    with tempfile.TemporaryDirectory(prefix="sqwidix-edit-docker-") as tmp:
        profile_path = Path(tmp) / "profile.toml"
        profile_path.write_text(
            build_profile_text(route, "/work", "/sessions", seconds=seconds, steps=steps),
            encoding="utf-8",
        )
        mounts = [
            (profile_path, "/run/sqwidix/profile.toml", "ro"),
            (str(key_file), "/run/sqwidix/key", "ro"),
            (sessions, "/sessions", "rw"),
        ]
        env = {"PYTHONPATH": "/opt/sqwidix/src", "PYTHONDONTWRITEBYTECODE": "1", "HOME": "/tmp"}
        source = _resolve(source_dir) if source_dir else ROOT
        mounts.append((source / "harness" / "src", "/opt/sqwidix/src", "ro"))
        command = _docker_prefix(workdir, docker=docker, image=image, mounts=mounts, env=env)
        command += [
            "python", "-m", "harness.cli", "run", "--offline", "--non-interactive",
            "--json", "--mode", "ultra", "--wait-window", "0",
            "--workdir", "/work", "--config", "/run/sqwidix/profile.toml", prompt,
        ]
        return _run_process(command, cwd=None, env=_env(), timeout=timeout,
                            stdout_path=events_path, stderr_path=log_path)


def run(workdir: str | Path, *, config: str | Path | None = None,
        command: Sequence[str] | None = None, prompt: str = PROMPT,
        seconds: int | str | None = DEFAULT_SECONDS, steps: int | str | None = DEFAULT_STEPS,
        sandbox: str = DEFAULT_SANDBOX, python: str | None = None,
        docker: str | None = None, image: str | None = None,
        timeout: float | None = None, source_dir: str | Path | None = None,
        events_path: str | Path | None = None, log_path: str | Path | None = None,
        session_dir: str | Path | None = None) -> dict[str, Any]:
    """Call the harness CLI for one attempt (local process or Docker container)."""
    wd = _resolve(workdir)
    status = sandbox_status(sandbox, docker, image)
    if not status["available"]:
        return _result(False, status["reason"], workdir=str(wd), sandbox=sandbox)
    if not wd.is_dir():
        return _result(False, "missing_workdir", workdir=str(wd), sandbox=sandbox)
    if timeout is None:
        timeout = (float(seconds) + 60.0) if seconds not in (None, "off") else 3600.0
    image = image or DEFAULT_DOCKER_IMAGE
    if sandbox == "docker":
        if command is not None:
            return _result(False, "docker_command_unsupported", sandbox=sandbox)
        if config is None:
            return _result(False, "config_invalid", sandbox=sandbox,
                           error="docker sandbox needs a [model] profile")
        try:
            proc = _run_container_cli(
                wd, config, prompt, seconds=seconds, steps=steps, docker=docker or "docker",
                image=image, source_dir=source_dir, timeout=timeout, events_path=events_path,
                log_path=log_path, session_dir=session_dir,
            )
        except ValueError as exc:
            return _result(False, "config_invalid", sandbox=sandbox, error=str(exc))
    else:
        base = list(command) if command is not None else [python or sys.executable, "-m", "harness.cli"]
        args = [
            "run", "--offline", "--non-interactive", "--json", "--mode", "ultra",
            "--wait-window", "0", "--workdir", str(wd),
        ]
        if config is not None:
            args.extend(["--config", str(_resolve(config))])
        args.append(prompt)
        env = _env(_pythonpath_env(source_dir))
        proc = _run_process(base + args, cwd=wd, env=env, timeout=timeout,
                            stdout_path=events_path, stderr_path=log_path)
    if sandbox == "docker" and proc["exit_code"] in {125, 126, 127}:
        passed, reason = False, "sandbox_unavailable"
    elif proc["reason"] in {"command_not_found", "command_failed"}:
        passed, reason = False, proc["reason"]
    elif proc["timed_out"]:
        passed, reason = False, "cli_timeout"
    else:
        passed, reason = proc["exit_code"] == 0, "ok" if proc["exit_code"] == 0 else "cli_error"
    return _expose(_result(
        passed, reason, sandbox=sandbox, exit_code=proc["exit_code"],
        timed_out=proc["timed_out"], duration_s=proc["duration_s"],
        command=proc["command"], stdout_tail=proc["stdout_tail"],
        stderr_tail=proc["stderr_tail"], events_path=str(events_path) if events_path else None,
        log_path=str(log_path) if log_path else None,
    ), "exit_code", "timed_out", "duration_s", "stdout_tail", "stderr_tail")


def _summary(value: dict[str, Any] | None) -> dict[str, Any] | None:
    if value is None:
        return None
    details = value.get("details", {})
    return {
        "passed": value.get("passed"),
        "reason": value.get("reason"),
        "exit_code": details.get("exit_code"),
        "timed_out": details.get("timed_out"),
        "duration_s": details.get("duration_s"),
    }


def evaluate(workdir: str | Path, *, second_chance: bool = True,
             config: str | Path | None = None, command: Sequence[str] | None = None,
             prompt: str = PROMPT, seconds: int | str | None = DEFAULT_SECONDS,
             steps: int | str | None = DEFAULT_STEPS, sandbox: str = DEFAULT_SANDBOX,
             python: str | None = None, docker: str | None = None, image: str | None = None,
             timeout: float | None = None, test_timeout: float = DEFAULT_TEST_TIMEOUT,
             source_dir: str | Path | None = None, session_dir: str | Path | None = None,
             follow_events_path: str | Path | None = None,
             follow_log_path: str | Path | None = None, base: str | None = None) -> dict[str, Any]:
    """Run the tests; on failure give the CLI one more attempt with the output."""
    wd = _resolve(workdir)
    tests_initial = run_tests(wd, sandbox=sandbox, python=python, docker=docker,
                              image=image, timeout=test_timeout, base=base)
    attempts = 1
    tests_final = tests_initial
    follow_up: dict[str, Any] | None = None
    if tests_initial["passed"]:
        return _expose(_result(
            True, "ok", sandbox=sandbox, attempts=attempts, tests_initial=tests_initial,
            tests_final=tests_final, follow_up=None, second_chance=False,
        ), "attempts", "tests_initial", "tests_final", "follow_up")
    if tests_initial["reason"] != "tests_failed" or not second_chance:
        return _expose(_result(
            False, tests_initial["reason"], sandbox=sandbox, attempts=attempts,
            tests_initial=tests_initial, tests_final=tests_final, follow_up=None,
            second_chance=False,
        ), "attempts", "tests_initial", "tests_final", "follow_up")
    if config is None and command is None:
        return _expose(_result(
            False, "second_chance_unavailable", sandbox=sandbox, attempts=attempts,
            tests_initial=tests_initial, tests_final=tests_final, follow_up=None,
            second_chance=True,
        ), "attempts", "tests_initial", "tests_final", "follow_up")

    # The first test process may itself have changed the fixture.
    guard = diff_guard(wd, base=base)
    if not guard["passed"]:
        return _expose(_result(
            False, guard["reason"], sandbox=sandbox, attempts=attempts, diff_guard=guard,
            tests_initial=tests_initial, tests_final=tests_final, follow_up=None, second_chance=False,
        ), "attempts", "tests_initial", "tests_final", "follow_up", "diff_guard")
    follow_prompt = render_follow_up_prompt(tests_initial, prompt)
    follow_up = run(
        wd, config=config, command=command, prompt=follow_prompt, seconds=seconds, steps=steps,
        sandbox=sandbox, python=python, docker=docker, image=image, timeout=timeout,
        source_dir=source_dir, events_path=follow_events_path, log_path=follow_log_path,
        session_dir=session_dir,
    )
    attempts = 2
    if follow_up["reason"] == "sandbox_unavailable":
        tests_final = _result(False, "sandbox_unavailable", sandbox=sandbox)
    else:
        tests_final = run_tests(wd, sandbox=sandbox, python=python, docker=docker,
                                image=image, timeout=test_timeout, base=base)
    passed = bool(tests_final["passed"])
    if passed:
        reason = "ok"
    elif tests_final["reason"] not in {"ok", "tests_failed"}:
        reason = tests_final["reason"]
    else:
        reason = "tests_failed"
    return _expose(_result(
        passed, reason, sandbox=sandbox, attempts=attempts, tests_initial=tests_initial,
        tests_final=tests_final, follow_up=follow_up,
        follow_up_prompt_sha256=_sha256(follow_prompt), second_chance=True,
    ), "attempts", "tests_initial", "tests_final", "follow_up")


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _generated_path(name: str) -> bool:
    parts = Path(name).parts
    return any(part in _GENERATED_PARTS for part in parts) or name.endswith(".pyc")


def diff_guard(workdir: str | Path, *, allowed: Sequence[str] = ALLOWED_CHANGES,
               base: str | None = None) -> dict[str, Any]:
    """Accept changes to the allow-list only; generated caches are ignored.

    ``base`` is the baseline commit recorded by ``prepare``; comparing to it
    instead of ``HEAD`` keeps a model from hiding test edits in a commit.
    """
    wd = _resolve(workdir)
    if not git_available():
        return _result(False, "git_unavailable", workdir=str(wd))
    if not (wd / ".git").exists():
        return _result(False, "git_unavailable", workdir=str(wd), error="not a git worktree")
    # Standalone prepare/evaluate has no case metadata. Use the fixture's
    # original commit, never the latest edited HEAD, and reject ambiguous roots.
    if base is None:
        history = _git(wd, "rev-list", "--max-parents=0", "HEAD")
        roots = history["stdout_tail"].splitlines()
        if history["exit_code"] != 0 or len(roots) != 1:
            return _result(False, "git_failed", workdir=str(wd), step="rev-list")
        base = roots[0]
    tracked = _git(wd, "diff", "--name-only", "-z", base, capture_full=True)
    if tracked["exit_code"] != 0:
        return _result(False, "git_failed", workdir=str(wd), base=base,
                       stderr_tail=tracked["stderr_tail"])
    untracked = _git(wd, "ls-files", "--others", "--exclude-standard", "-z", capture_full=True)
    if untracked["exit_code"] != 0:
        return _result(False, "git_failed", workdir=str(wd), stderr_tail=untracked["stderr_tail"])
    raw = (tracked["stdout_full"] or "").split("\0") + (untracked["stdout_full"] or "").split("\0")
    names = [part for part in raw if part]
    changed = sorted({name for name in names if not _generated_path(name)})
    unexpected = sorted(name for name in changed
                        if name not in allowed or (wd / name).is_symlink() or not (wd / name).is_file())
    return _expose(_result(
        not unexpected, "ok" if not unexpected else "unexpected_changes",
        workdir=str(wd), base=base, changed=changed, unexpected=unexpected, allowed=list(allowed),
    ), "changed", "unexpected")


def check_case(case_dir: str | Path, *, sandbox: str | None = None,
               python: str | None = None, docker: str | None = None,
               image: str | None = None,
               test_timeout: float = DEFAULT_TEST_TIMEOUT) -> dict[str, Any]:
    """Fresh artifact check used by ``checks/corpus.py report`` for EDIT-01."""
    case = _resolve(case_dir)
    workdir = case / "work"
    meta = _read_json(case / "code_edit.json")
    kind = sandbox or str(meta.get("sandbox") or DEFAULT_SANDBOX)
    if not workdir.is_dir():
        return _result(False, "missing_workdir", workdir=str(workdir), sandbox=kind)
    if meta.get("reason") in {"sandbox_unavailable", "unknown_sandbox"}:
        return _result(False, meta["reason"], sandbox=kind, attempts=meta.get("attempts"),
                       tests_initial=meta.get("tests_initial"), tests_final=meta.get("tests_final"),
                       diff_guard=None)
    prepared = meta.get("prepared") if isinstance(meta.get("prepared"), dict) else {}
    base = meta.get("baseline") or prepared.get("details", {}).get("head") or None
    tests = run_tests(workdir, sandbox=kind, python=python, docker=docker, image=image,
                      timeout=test_timeout, base=base)
    if tests["reason"] in {"sandbox_unavailable", "unknown_sandbox"}:
        return _result(False, tests["reason"], sandbox=kind, attempts=meta.get("attempts"),
                       tests_initial=meta.get("tests_initial"), tests_final=tests,
                       diff_guard=None)
    guard = tests["details"].get("diff_guard") or diff_guard(workdir, base=base)
    passed = bool(tests["passed"] and guard["passed"])
    if passed:
        reason = "ok"
    elif not tests["passed"]:
        reason = tests["reason"] if tests["reason"] not in {"ok", "tests_failed"} else "tests_failed"
    else:
        reason = guard["reason"]
    return _expose(_result(
        passed, reason, sandbox=kind, attempts=meta.get("attempts"),
        tests_initial=meta.get("tests_initial"), tests_final=tests, diff_guard=guard,
        prepared=meta.get("prepared"), follow_up=meta.get("follow_up"),
    ), "attempts", "tests_initial", "tests_final", "diff_guard")


def _version(source_dir: str | Path) -> str:
    init = _resolve(source_dir) / "harness" / "src" / "harness" / "__init__.py"
    try:
        match = re.search(r'__version__\s*=\s*"([^"]+)"', init.read_text(encoding="utf-8"))
    except OSError:
        return "unknown"
    return match.group(1) if match else "unknown"


def _sha_of(source_dir: str | Path) -> str:
    pinned = os.environ.get("SQWIDIX_CAN_SHA", "").strip()
    if pinned:
        return pinned
    try:
        proc = subprocess.run(
            ["git", "-C", str(_resolve(source_dir)), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "uncommitted"
    value = proc.stdout.strip()
    return value if proc.returncode == 0 and value else "uncommitted"


def _write_report(case_dir: Path) -> dict[str, Any]:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        from checks import corpus  # type: ignore[import-not-found]
        result = corpus.collect_case(case_dir, SCENARIO)
    except Exception as exc:  # noqa: BLE001 - reported, never silently dropped
        return {"error": f"{type(exc).__name__}: {exc}"}
    target = case_dir / "result.json"
    target.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


def _finalize(case: Path, meta: dict[str, Any], value: dict[str, Any]) -> dict[str, Any]:
    """Write code_edit.json + result.json; a broken report is an explicit failure."""
    (case / "code_edit.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report = _write_report(case)
    if isinstance(report, dict) and report.get("error"):
        value["details"]["report_error"] = report["error"]
        value["passed"] = False
        value["reason"] = "report_failed"
    return value


def run_case(case_dir: str | Path, *, profile: str | Path,
             seconds: int | str | None = DEFAULT_SECONDS,
             steps: int | str | None = DEFAULT_STEPS,
             sandbox: str = DEFAULT_SANDBOX, source_dir: str | Path = ROOT,
             fixture: str | Path = FIXTURE, python: str | None = None,
             docker: str | None = None, image: str | None = None,
             model_timeout: float = 230.0, test_timeout: float = DEFAULT_TEST_TIMEOUT,
             prompt: str = PROMPT, command: Sequence[str] | None = None) -> dict[str, Any]:
    """Prepare, run the model once, evaluate with one second chance, report."""
    started = time.monotonic()
    case = _resolve(case_dir)
    workdir = case / "work"
    sessions = case / "sessions"
    workdir.mkdir(parents=True, exist_ok=True)
    sessions.mkdir(parents=True, exist_ok=True)
    (case / "prompt.txt").write_text(prompt, encoding="utf-8")
    meta: dict[str, Any] = {
        "schema": 1, "scenario": SCENARIO, "sandbox": sandbox,
        "prompt_sha256": _sha256(prompt), "limits": {"seconds": _limit_value(seconds),
                                                    "steps": _limit_value(steps)},
        "started_at": _now(),
    }
    status = sandbox_status(sandbox, docker, image)
    if not status["available"]:
        meta.update(passed=False, reason=status["reason"])
        return _finalize(case, meta, _result(False, status["reason"], case=str(case), sandbox=sandbox))

    try:
        route = model_route(profile)
    except ValueError as exc:
        meta.update(passed=False, reason="config_invalid", error=str(exc))
        return _finalize(case, meta, _result(False, "config_invalid", case=str(case),
                                            error=str(exc), sandbox=sandbox))

    route.setdefault("timeout", model_timeout)
    profile_path = case / "profile.toml"
    profile_path.write_text(
        build_profile_text(route, workdir, sessions, seconds=seconds, steps=steps),
        encoding="utf-8",
    )
    (case / "run.json").write_text(json.dumps({
        "captured_at": meta["started_at"],
        "sha": _sha_of(source_dir),
        "version": _version(source_dir),
        "scenario": SCENARIO,
        "profile": "model",
        "variant": "canonical",
        "flags": ["run", "--offline", "--non-interactive", "--mode", "ultra", "--wait-window", "0",
                  "--json"],
        "limits": meta["limits"],
        "sandbox": sandbox,
        "prompt_sha256": meta["prompt_sha256"],
    }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    prepared = prepare(workdir, fixture=fixture, sandbox=sandbox, python=python,
                       docker=docker, image=image, test_timeout=test_timeout)
    meta["prepared"] = prepared
    baseline = str(prepared.get("details", {}).get("head") or "HEAD")
    meta["baseline"] = baseline
    if not prepared["passed"]:
        meta.update(passed=False, reason=prepared["reason"], duration_s=round(time.monotonic() - started, 3))
        return _finalize(case, meta, _result(False, prepared["reason"], case=str(case),
                                            sandbox=sandbox))

    first = run(
        workdir, config=profile_path, command=command, prompt=prompt, seconds=seconds, steps=steps,
        sandbox=sandbox, python=python, docker=docker, image=image,
        timeout=(float(seconds) + 60.0) if seconds not in (None, "off") else None,
        source_dir=source_dir, events_path=case / "events.jsonl", log_path=case / "cli.log",
        session_dir=sessions,
    )
    if first["reason"] == "sandbox_unavailable":
        meta.update(passed=False, reason=first["reason"], first_attempt=_summary(first), attempts=1)
        return _finalize(case, meta, _result(False, first["reason"], case=str(case), sandbox=sandbox))
    evaluation = evaluate(
        workdir, second_chance=True, config=profile_path, command=command, prompt=prompt, base=baseline,
        seconds=seconds, steps=steps, sandbox=sandbox, python=python, docker=docker, image=image,
        timeout=(float(seconds) + 60.0) if seconds not in (None, "off") else None,
        test_timeout=test_timeout, source_dir=source_dir, session_dir=sessions,
        follow_events_path=case / "events.attempt2.jsonl", follow_log_path=case / "cli.attempt2.log",
    )
    guard = diff_guard(workdir, base=baseline)
    details = evaluation["details"]
    passed = bool(evaluation["passed"] and guard["passed"])
    if passed:
        reason = "ok"
    elif not evaluation["passed"]:
        reason = evaluation["reason"]
    else:
        reason = guard["reason"]
    meta.update({
        "attempts": details.get("attempts"),
        "tests_initial": details.get("tests_initial"),
        "tests_final": details.get("tests_final"),
        "follow_up": _summary(details.get("follow_up")),
        "first_attempt": _summary(first),
        "diff_guard": guard,
        "passed": passed,
        "reason": reason,
        "duration_s": round(time.monotonic() - started, 3),
        "model_timeout_s": model_timeout,
    })
    (case / "outcome.txt").write_text(
        f"{meta['started_at']} START model {SCENARIO}\n"
        f"{_now()} END {SCENARIO} rc={0 if passed else 1} reason={reason} "
        f"attempts={details.get('attempts')}\n",
        encoding="utf-8",
    )
    return _finalize(case, meta, _expose(_result(
        passed, reason, case=str(case), sandbox=sandbox, attempts=details.get("attempts"),
        tests_initial=details.get("tests_initial"), tests_final=details.get("tests_final"),
        diff_guard=guard,
    ), "attempts", "tests_initial", "tests_final", "diff_guard"))


def _print(value: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(value, ensure_ascii=False, indent=2))
        return
    details = value.get("details", {})
    tests = details.get("tests_final") or details.get("tests_initial") or {}
    print(
        f"{value.get('reason')} passed={value.get('passed')} sandbox={details.get('sandbox', '')} "
        f"attempts={details.get('attempts', '')} tests={tests.get('reason', '')}"
    )


def _limit_arg(raw: str) -> int | str:
    if raw == "off":
        return "off"
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a positive integer or 'off': {raw!r}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer or 'off': {raw!r}")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="EDIT-01 code-editing benchmark")
    sub = parser.add_subparsers(dest="command", required=True)

    prepare_p = sub.add_parser("prepare", help="copy the fixture, commit it, verify failing tests")
    prepare_p.add_argument("--workdir", required=True)
    prepare_p.add_argument("--fixture", default=str(FIXTURE))
    prepare_p.add_argument("--sandbox", choices=SANDBOXES, default=DEFAULT_SANDBOX)
    prepare_p.add_argument("--python")
    prepare_p.add_argument("--docker")
    prepare_p.add_argument("--image")
    prepare_p.add_argument("--json", action="store_true")

    evaluate_p = sub.add_parser("evaluate", help="run tests; one second chance when a config is given")
    evaluate_p.add_argument("--workdir", required=True)
    evaluate_p.add_argument("--config")
    evaluate_p.add_argument("--tests-only", action="store_true", help="no follow-up model attempt")
    evaluate_p.add_argument("--sandbox", choices=SANDBOXES, default=DEFAULT_SANDBOX)
    evaluate_p.add_argument("--python")
    evaluate_p.add_argument("--docker")
    evaluate_p.add_argument("--image")
    evaluate_p.add_argument("--seconds", type=_limit_arg, default=DEFAULT_SECONDS)
    evaluate_p.add_argument("--steps", type=_limit_arg, default=DEFAULT_STEPS)
    evaluate_p.add_argument("--json", action="store_true")

    run_p = sub.add_parser("run", help="prepare + one model run + second chance + report")
    run_p.add_argument("--case", required=True)
    run_p.add_argument("--profile", required=True)
    run_p.add_argument("--source", default=str(ROOT))
    run_p.add_argument("--fixture", default=str(FIXTURE))
    run_p.add_argument("--sandbox", choices=SANDBOXES, default=DEFAULT_SANDBOX)
    run_p.add_argument("--seconds", type=_limit_arg, default=DEFAULT_SECONDS)
    run_p.add_argument("--steps", type=_limit_arg, default=DEFAULT_STEPS)
    run_p.add_argument("--python")
    run_p.add_argument("--docker")
    run_p.add_argument("--image")
    run_p.add_argument("--model-timeout", type=float, default=230.0)
    run_p.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "prepare":
        value = prepare(args.workdir, fixture=args.fixture, sandbox=args.sandbox,
                        python=args.python, docker=args.docker, image=args.image)
        _print(value, args.json)
        return 0 if value["passed"] else 1
    if args.command == "evaluate":
        value = evaluate(
            args.workdir, second_chance=not args.tests_only, config=args.config,
            seconds=args.seconds, steps=args.steps, sandbox=args.sandbox,
            python=args.python, docker=args.docker, image=args.image,
        )
        _print(value, args.json)
        return 0 if value["passed"] else 1
    value = run_case(
        args.case, profile=args.profile, seconds=args.seconds, steps=args.steps,
        sandbox=args.sandbox, source_dir=args.source, fixture=args.fixture, python=args.python,
        docker=args.docker, image=args.image, model_timeout=args.model_timeout,
    )
    _print(value, args.json)
    return 0 if value["passed"] else (2 if value["reason"] in {"config_invalid", "unknown_sandbox"} else 1)


if __name__ == "__main__":
    raise SystemExit(main())
