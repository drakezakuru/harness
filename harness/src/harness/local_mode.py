"""Local-first mode: a full standalone runtime on the user's PC, no server and no cloud keys.

This is the second deployment mode of the single ``harness`` binary (the first is
``harness.self_install``). Local mode never contacts or enrolls with a control plane:
it writes a strict TOML profile with no ``[server]``/``[owner]`` sections and no
credential material, then runs the ordinary offline loop against loopback model/JEV
endpoints. Cloud auto-provisioning is explicitly not part of v1.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from harness.config import Config
from harness.safety import redact
from harness.tui import DoctorCheck, DoctorReport

MODE_LOCAL = "local"
MODE_SELF_INSTALL = "server-self-install"
DEFAULT_CONFIG_NAME = "harness-local.toml"
_DEFAULT_MODEL = "local"
_DEFAULT_MODEL_URL = "http://127.0.0.1:12040/v1"
_DEFAULT_JEV_URL = "http://127.0.0.1:12043"


def contains_cloud_key(text: str) -> bool:
    """True when text carries a recognisable cloud provider credential."""
    return redact(text) != text


class LocalModeError(RuntimeError):
    """Fail-closed local-mode error; never carries secret material."""


def _toml_string(value: str) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)


@dataclass(frozen=True)
class LocalInitResult:
    status: str  # "created" | "unchanged" | "replaced" | "conflict"
    config_path: str
    workspace: str
    sessions: str
    mode: str = MODE_LOCAL

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "status": self.status,
            "config": self.config_path,
            "workspace": self.workspace,
            "sessions": self.sessions,
        }


def local_config_text(
    *,
    workspace: str,
    sessions: str,
    model: str = _DEFAULT_MODEL,
    model_url: str = _DEFAULT_MODEL_URL,
    jev_url: str = _DEFAULT_JEV_URL,
) -> str:
    """Render a self-contained local profile. Deliberately has no server/owner/key sections."""
    values = (workspace, sessions, model, model_url, jev_url)
    for value in values:
        if not isinstance(value, str) or not value.strip():
            raise LocalModeError("local profile fields must be non-empty strings")
    text = (
        "# harness local-first profile: no server, no owner, no cloud keys.\n"
        "[workspace]\n"
        f"root = {_toml_string(workspace)}\n"
        "[session]\n"
        f"dir = {_toml_string(sessions)}\n"
        "[model]\n"
        f"base_url = {_toml_string(model_url)}\n"
        f"model = {_toml_string(model)}\n"
        "[jev]\n"
        f"url = {_toml_string(jev_url)}\n"
    )
    if contains_cloud_key(text):
        raise LocalModeError("local profile would carry a cloud credential; refusing")
    return text


def _private_dir(path: Path) -> None:
    """Сузить права уже существующего каталога до 0700 без следования по симлинку."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return
    try:
        st = os.fstat(fd)
        if st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) & 0o077:
            os.fchmod(fd, stat.S_IMODE(st.st_mode) & 0o700)
    except OSError:
        pass
    finally:
        os.close(fd)


def init_local(
    *,
    config_path: str | os.PathLike[str],
    workspace: str,
    sessions: str,
    model: str = _DEFAULT_MODEL,
    model_url: str = _DEFAULT_MODEL_URL,
    jev_url: str = _DEFAULT_JEV_URL,
    force: bool = False,
    mkdir: bool = True,
) -> LocalInitResult:
    """Create (or leave intact) a standalone local profile. Idempotent and non-destructive."""
    text = local_config_text(workspace=workspace, sessions=sessions, model=model, model_url=model_url, jev_url=jev_url)
    path = Path(config_path)
    if path.exists() and not path.is_file():
        raise LocalModeError("local config path is not a regular file")
    if path.is_file():
        current = path.read_text(encoding="utf-8")
        if current == text:
            status = "unchanged"
        elif force:
            status = "replaced"
        else:
            return LocalInitResult("conflict", str(path), workspace, sessions)
    else:
        status = "created"
    if mkdir:
        for directory in (workspace, sessions):
            target = Path(directory)
            if target.exists() and not target.is_dir():
                raise LocalModeError(f"local directory path is not a directory: {directory}")
        Path(workspace).mkdir(parents=True, exist_ok=True)
        # W045-03: каталог сессий хранит журналы и транскрипты — только владельцу (0700).
        Path(sessions).mkdir(parents=True, exist_ok=True, mode=0o700)
        _private_dir(Path(sessions))
    if status in {"created", "replaced"}:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return LocalInitResult(status, str(path), workspace, sessions)


def local_doctor(cfg: Config, *, cloud_env: Mapping[str, str] | None = None) -> DoctorReport:
    """Readiness checks for pure local mode. A server/owner section or a cloud key is a hard failure."""
    report = DoctorReport()

    external = cloud_env if cloud_env is not None else os.environ
    leaked = sorted(name for name in external if name.startswith((
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AZURE_OPENAI_KEY", "GOOGLE_API_KEY", "AWS_SECRET_ACCESS_KEY"
    )) and external.get(name))
    report.checks.append(DoctorCheck(
        "local.no_cloud_keys",
        not leaked,
        "переменные облачных ключей не заданы" if not leaked else "заданы облачные ключи: " + ", ".join(leaked),
    ))

    server_mode = cfg.server is not None or cfg.owner is not None
    report.checks.append(DoctorCheck(
        "local.mode",
        not server_mode,
        "server/owner не настроены — автономный локальный режим" if not server_mode
        else "присутствует [server] или [owner] — это не локальный режим",
    ))

    for name, section in (("model", cfg.model), ("jev", cfg.jev)):
        blob = " ".join(str(getattr(section, f.name)) for f in fields(section) if isinstance(getattr(section, f.name), str))
        clean = not contains_cloud_key(blob)
        report.checks.append(DoctorCheck(
            f"local.{name}.no_credentials",
            clean,
            "без ключей облачных провайдеров" if clean else "обнаружен облачный ключ",
        ))

    work = Path(os.path.abspath(cfg.workspace.root))
    sess = Path(os.path.abspath(cfg.session.dir))
    separate = work != sess and sess not in work.parents and work not in sess.parents
    report.checks.append(DoctorCheck(
        "local.workspace",
        separate,
        f"workspace={cfg.workspace.root}, sessions={cfg.session.dir}" if separate
        else "каталог сессий пересекается с рабочей папкой",
    ))
    for name, directory in (("local.workspace.exists", work), ("local.sessions.exists", sess)):
        ok = directory.is_dir()
        report.checks.append(DoctorCheck(name, ok, f"каталог {'найден' if ok else 'не найден'}: {directory}"))

    is_local_url = cfg.model.base_url.startswith(("http://127.0.0.1", "http://localhost", "http://[::1]"))
    report.checks.append(DoctorCheck(
        "local.transport",
        is_local_url,
        f"model={cfg.model.base_url}, jev={cfg.jev.url} (loopback)"
        if is_local_url else f"модель вне loopback: {cfg.model.base_url}",
    ))
    return report


def mode_of(cfg: Config) -> str:
    """Describe which of the two binary modes a config selects."""
    return MODE_SELF_INSTALL if cfg.server is not None and cfg.owner is not None else MODE_LOCAL
