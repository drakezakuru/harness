"""Граница спецификации песочницы: → п. B44."""

from __future__ import annotations

import re
import stat
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from dontdo.guards.base import GuardViolation
from dontdo.guards.paths import safe_relative_name
from dontdo.guards.secrets import assert_no_secrets

_IMAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[0-9a-f]{64}$")
_USER = re.compile(r"^[1-9][0-9]*(?::[1-9][0-9]*)?$")
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{32,256}$")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_NETWORK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_ENV = frozenset({"PATH", "LANG", "LC_ALL", "TZ", "HOME", "SWARMDECK_GATEWAY_URL", "SWARMDECK_RUN_TOKEN"})
_LABELS = frozenset({"swarmdeck.run_id", "swarmdeck.task_id", "swarmdeck.lease"})
_SPEC_FIELDS = frozenset({
    "image_digest", "name", "network", "internal_networks", "user", "memory_bytes", "cpu_millicores",
    "pids_limit", "tmpfs_bytes", "workroot", "mounts", "env", "labels", "argv", "privileged",
    "cap_drop", "cap_add", "read_only_rootfs", "security_opts", "pid_mode", "ipc_mode", "uts_mode",
    "network_mode", "devices", "tmpfs_target",
})
_FORBIDDEN_PATHS = frozenset({"/", "/etc", "/proc", "/sys", "/dev", "/var/run/docker.sock"})
_FORBIDDEN_PARTS = frozenset({".ssh", ".aws", ".docker", ".gnupg", ".kube", ".config", ".session", "secrets"})


def _bad(message: str) -> GuardViolation:
    return GuardViolation("B44", message)


def _check_no_secrets(value: Any, message: str) -> None:
    try:
        assert_no_secrets(value)
    except GuardViolation as exc:
        raise _bad(message) from exc


def _get(spec: Any, name: str, default: Any = None) -> Any:
    if isinstance(spec, Mapping):
        return spec.get(name, default)
    return getattr(spec, name, default)


def _mount_value(mount: Any, name: str, default: Any = None) -> Any:
    return _get(mount, name, default)


def _is_id(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
        return True
    except ValueError:
        return False


def _safe_work_mount(spec: Any, binds: list[Any]) -> None:
    if len(binds) != 1:
        raise _bad("допускается только bind-каталог одной задачи")
    mount = binds[0]
    try:
        root = Path(_get(spec, "workroot", ""))
        source = Path(_mount_value(mount, "source", ""))
        target = _mount_value(mount, "target")
        if target != "/work" or _mount_value(mount, "read_only", False) is not False:
            raise _bad("bind задачи должен быть доступен только в /work")
        root_raw = root.absolute()
        source_raw = source.absolute()
        root_resolved = root.resolve(strict=True)
        source_resolved = source.resolve(strict=True)
        root_stat = root.lstat()
        source_stat = source.lstat()
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        raise _bad("каталог задачи недоступен") from exc
    if stat.S_ISLNK(root_stat.st_mode) or stat.S_ISLNK(source_stat.st_mode):
        raise _bad("символические ссылки в корне песочницы запрещены")
    if root_raw != root_resolved or source_raw != source_resolved or not stat.S_ISDIR(root_stat.st_mode) or not stat.S_ISDIR(source_stat.st_mode):
        raise _bad("каталог задачи должен быть обычным каталогом")
    if ":" in str(source_resolved) or "," in str(source_resolved):
        raise _bad("путь bind-каталога имеет недопустимый формат")
    _check_no_secrets(str(source_resolved), "секрет в пути bind-каталога")
    forbidden_roots = (Path("/etc"), Path("/proc"), Path("/sys"), Path("/dev"), Path("/var/run"), Path("/home"), Path("/root"))
    if any(source_resolved == path or path in source_resolved.parents for path in forbidden_roots):
        raise _bad("системный или домашний каталог нельзя монтировать")
    try:
        relative = source_resolved.relative_to(root_resolved).as_posix()
    except ValueError as exc:
        raise _bad("каталог задачи выходит за разрешённый корень") from exc
    safe_relative_name(relative)
    if "/" in relative or relative in {"", ".", ".."}:
        raise _bad("каталог задачи должен быть непосредственным потомком корня")
    if any(part.lower() in _FORBIDDEN_PARTS for part in source_resolved.parts):
        raise _bad("каталог задачи не может содержать секретные данные")
    home = Path.home().resolve()
    if source_resolved == home or home in source_resolved.parents:
        raise _bad("домашний каталог нельзя монтировать в песочницу")


def validate_sandbox_spec(spec: Any) -> None:
    """Отклоняет спецификацию, если хотя бы одна граница контейнера не подтверждена."""
    if isinstance(spec, Mapping) and set(spec) - _SPEC_FIELDS:
        raise _bad("спецификация содержит неподдерживаемые поля")
    image = _get(spec, "image_digest")
    if not isinstance(image, str) or not _IMAGE.fullmatch(image):
        raise _bad("образ должен быть закреплён digest SHA-256")
    _check_no_secrets(image, "секрет в имени образа")
    if not isinstance(_get(spec, "name"), str) or not _NAME.fullmatch(_get(spec, "name")):
        raise _bad("имя контейнера недопустимо")
    _check_no_secrets(_get(spec, "name"), "секрет в имени контейнера")
    if _get(spec, "privileged", False) is not False:
        raise _bad("privileged-контейнер запрещён")
    cap_drop = _get(spec, "cap_drop", ())
    cap_add = _get(spec, "cap_add", ())
    if not isinstance(cap_drop, (tuple, list)) or tuple(cap_drop) != ("ALL",):
        raise _bad("контейнер обязан сбрасывать все capabilities")
    if not isinstance(cap_add, (tuple, list)) or cap_add:
        raise _bad("контейнеру нельзя добавлять capabilities")
    if _get(spec, "read_only_rootfs", False) is not True:
        raise _bad("корневая файловая система должна быть read-only")
    if _get(spec, "security_opts", ()) != ("no-new-privileges",):
        raise _bad("разрешён только no-new-privileges")
    if not isinstance(_get(spec, "user"), str) or not _USER.fullmatch(_get(spec, "user")):
        raise _bad("контейнер должен работать под числовым non-root user")
    _check_no_secrets(_get(spec, "user"), "секрет в user контейнера")

    network = _get(spec, "network")
    allowed_networks = _get(spec, "internal_networks", ())
    if not isinstance(network, str):
        raise _bad("сеть должна быть отключена или заранее разрешена")
    if network in {"host", "container", "bridge"}:
        raise _bad("сеть должна быть отключена или заранее разрешена")
    if network != "none" and (not isinstance(allowed_networks, (tuple, list, set, frozenset)) or network not in allowed_networks):
        raise _bad("сеть не входит во внутренний allowlist")
    if network != "none" and not _NETWORK.fullmatch(network):
        raise _bad("имя внутренней сети недопустимо")
    _check_no_secrets(network, "секрет в имени сети")

    for key in ("pid_mode", "ipc_mode", "uts_mode", "network_mode"):
        mode = _get(spec, key)
        if mode is not None:
            raise _bad("host/container namespace запрещён")
    devices = _get(spec, "devices", ())
    if not isinstance(devices, (tuple, list)) or devices:
        raise _bad("устройства и cap-add запрещены")

    for field in ("memory_bytes", "cpu_millicores", "pids_limit", "tmpfs_bytes"):
        value = _get(spec, field)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise _bad("лимиты памяти, CPU, PID и tmpfs обязательны")
    if _get(spec, "tmpfs_target", "/tmp") != "/tmp":
        raise _bad("tmpfs разрешён только для /tmp")

    mounts = _get(spec, "mounts", ())
    if not isinstance(mounts, (tuple, list)):
        raise _bad("недопустимый список монтирований")
    binds, tmpfs = [], []
    for mount in mounts:
        if isinstance(mount, Mapping) and set(mount) - {"kind", "type", "source", "target", "read_only"}:
            raise _bad("монтирование содержит неподдерживаемые поля")
        kind = _mount_value(mount, "kind", _mount_value(mount, "type"))
        target = _mount_value(mount, "target")
        if not isinstance(target, str):
            raise _bad("цель монтирования недопустима")
        if kind == "bind":
            if target in _FORBIDDEN_PATHS or target != "/work":
                raise _bad("системные и произвольные монтирования запрещены")
            binds.append(mount)
        elif kind == "tmpfs":
            if target != "/tmp":
                raise _bad("tmpfs разрешён только для /tmp")
            tmpfs.append(mount)
        else:
            raise _bad("тип монтирования запрещён")
    if len(tmpfs) > 1:
        raise _bad("разрешён только один tmpfs")
    _safe_work_mount(spec, binds)

    env = _get(spec, "env", {})
    if not isinstance(env, Mapping) or set(env) - _ENV:
        raise _bad("имя переменной окружения не входит в allowlist")
    for name, value in env.items():
        if not isinstance(value, str) or not value or len(value) > 4096 or any(c in value for c in "\x00\r\n"):
            raise _bad("недопустимое значение переменной окружения")
        if name == "SWARMDECK_RUN_TOKEN":
            if not _TOKEN.fullmatch(value):
                raise _bad("токен запуска имеет неверный формат")
        else:
            try:
                assert_no_secrets(value)
            except GuardViolation as exc:
                raise _bad("секрет в переменной окружения") from exc
    labels = _get(spec, "labels", {})
    if not isinstance(labels, Mapping) or set(labels) != _LABELS or not all(_is_id(value) for value in labels.values()):
        raise _bad("обязательные метки запуска отсутствуют или повреждены")
    try:
        assert_no_secrets(dict(labels))
    except GuardViolation as exc:
        raise _bad("секрет в метках контейнера") from exc
    args = _get(spec, "argv", ())
    if not isinstance(args, (tuple, list)) or not args or any(
        not isinstance(arg, str) or not arg or any(c in arg for c in "\x00\r\n") for arg in args
    ):
        raise _bad("команда контейнера недопустима")
    _check_no_secrets(list(args), "секрет в аргументах контейнера")

