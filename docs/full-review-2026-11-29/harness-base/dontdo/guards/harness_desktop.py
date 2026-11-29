"""A3/B1/B3/B10/B17/B18/B24/B27/B40/B44: границы десктопного моста harness (Electron) к установленному CLI.

Guard получает обычные данные (str/list/dict), не импортирует ни swarmdeck, ни harness и ничего не пишет и не запускает.
Он отвечает на вопросы «можно ли исполнить эту операцию моста», «можно ли принять этот шаблон argv», «можно ли
выбрать эту папку», «какие переменные окружения доходят до CLI» и «можно ли показать это значение в интерфейсе».
Источник шаблонов — `harness-app/src/shared/bridge-contract.json`; renderer называет только имя операции и DTO-параметры.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any

from dontdo.guards.base import GuardViolation
from dontdo.guards.paths import safe_relative_name

# Единственные подкоманды CLI, которые мост вправе вызвать. `parity` — типизированный каталог действий владельца
# (harness.parity_client): фиксированные method+path строки, произвольных путей и raw HTTP там нет.
CLI_SUBCOMMANDS = frozenset({"doctor", "sessions", "run", "sync", "server", "desktop-resources", "execution-policy", "parity"})
# Ключи, которыми argv мог бы превратить CLI в произвольный исполнитель/локальный режим.
FORBIDDEN_FLAGS = frozenset({"--exec", "--shell", "--eval", "--command", "--argv", "--cwd", "--offline", "--live", "--env"})
PLACEHOLDER = re.compile(r"\{(\w+)(\*)?\}")
FIXED_PLACEHOLDERS = frozenset({"config", "keyFile", "knownHosts"})
ALLOWED_PRESETS = frozenset({"pytest", "typecheck", "test", "build", "git-status", "git-diff"})
WORKER_ACTIONS = frozenset({"start", "stop", "restart"})
ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{1,63}")
# Хуки загрузчика и рантайма: не передаются дочернему процессу ни при каких настройках.
DENIED_ENV_PREFIXES = ("LD_", "DYLD_", "NODE_", "ELECTRON_", "NPM_")
DENIED_ENV_NAMES = frozenset({"PYTHONSTARTUP", "PYTHONINSPECT", "BASH_ENV", "ENV", "IFS"})
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_REVISION = re.compile(r"[1-9][0-9]{0,18}")
_AGENT = re.compile(r"root|root\.[0-9]{1,3}|" + _UUID.pattern)
# Позиционные значения, которые check_param гарантирует как идентификаторы (не могут начинаться с «-»),
# поэтому им не нужен предшествующий флаг или «--»: сейчас это только имя действия каталога `parity run <action>`.
NAME_TYPED_PARAMS = frozenset({"parityAction"})
MAX_PARAMS_JSON = 32 * 1024
GRANTS = frozenset({"preview", "diff", "apply"})
SYSTEM_ROOTS = frozenset({"bin", "boot", "dev", "etc", "lib", "lib64", "proc", "root", "run", "sbin", "sys", "usr", "var"})
MAX_TEXT = 20_000
MAX_FILES = 500
_SECRET_FIELDS = re.compile(r"password|cookie|csrf|token|secret|passwd", re.IGNORECASE)


def _fail(rule: str, message: str, *, code: str = "forbidden") -> GuardViolation:
    return GuardViolation(rule, message, code=code)


def check_template(name: str, spec: Mapping[str, Any]) -> list[str]:
    """Шаблон операции: фиксированная подкоманда, без запрещённых флагов, плейсхолдеры только из параметров операции."""
    argv = spec.get("argv")
    if not isinstance(name, str) or not name or not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise _fail("B3", "шаблон операции должен быть списком строк", code="validation_error")
    if argv[0] not in CLI_SUBCOMMANDS:
        raise _fail("B3", "шаблон начинается не с подкоманды harness")
    if any(a in FORBIDDEN_FLAGS or a.startswith(tuple(f + "=" for f in FORBIDDEN_FLAGS)) for a in argv):
        raise _fail("B3", "шаблон содержит флаг произвольного исполнения или локального режима")
    params = set(spec.get("params") or [])
    for token in argv:
        m = PLACEHOLDER.fullmatch(token)
        if m is None:
            if "{" in token or "}" in token:
                raise _fail("B3", "плейсхолдер должен занимать весь элемент argv", code="validation_error")
            continue
        if m.group(1) not in FIXED_PLACEHOLDERS and m.group(1) not in params:
            raise _fail("B3", "плейсхолдер не объявлен параметром операции", code="validation_error")
    free = [i for i, t in enumerate(argv) if (m := PLACEHOLDER.fullmatch(t)) and m.group(1) not in FIXED_PLACEHOLDERS and m.group(1) != spec.get("stdin")]
    if free and spec.get("stdin") is None:
        # Свободный текст/идентификаторы не должны стать опцией: перед первым значением параметра стоит `--`
        # (кроме значений за собственным флагом, где значение — отдельный элемент после фиксированного ключа).
        for i in free:
            m = PLACEHOLDER.fullmatch(argv[i])
            if m and m.group(1) in NAME_TYPED_PARAMS:
                continue
            previous = argv[i - 1] if i else ""
            if not (previous.startswith("--") or previous == "-" or "--" in argv[:i] or argv[0] == "server"):
                raise _fail("B3", "значение параметра могло бы стать опцией CLI")
    return list(argv)


def check_operation(name: Any, contract: Mapping[str, Any]) -> Mapping[str, Any]:
    """Имя операции — только из контракта моста (никаких argv/команд от renderer)."""
    operations = contract.get("operations") if isinstance(contract, Mapping) else None
    if not isinstance(name, str) or not isinstance(operations, Mapping) or name not in operations:
        raise _fail("B3", "операция не входит в список разрешённых")
    return operations[name]


def check_params(spec: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    """Параметры строго по списку операции; значения проверяются по типу параметра."""
    wanted = list(spec.get("params") or [])
    extra = set(params) - set(wanted)
    if extra:
        raise _fail("B3", "параметр не принимается этой операцией", code="validation_error")
    out: dict[str, Any] = {}
    for key in wanted:
        out[key] = check_param(key, params.get(key))
    return out


def check_param(key: str, value: Any) -> Any:
    if key in {"taskId", "commandId", "overrideId", "runId"}:
        if not isinstance(value, str) or not _UUID.fullmatch(value):
            raise _fail("B10", "ожидался UUID", code="validation_error")
        return value
    if key in {"stagingId", "rollbackId"}:
        if not isinstance(value, str) or not _NAME.fullmatch(value):
            raise _fail("B10", "ожидался идентификатор", code="validation_error")
        return value
    if key == "parityAction":
        if not isinstance(value, str) or not _NAME.fullmatch(value):
            raise _fail("B10", "ожидалось имя действия каталога", code="validation_error")
        return value
    if key == "paramsJson":
        if not isinstance(value, str) or not value or len(value) > MAX_PARAMS_JSON or "\x00" in value:
            raise _fail("B10", "ожидался JSON-объект ограниченной длины", code="validation_error")
        try:
            parsed = json.loads(value)
        except ValueError:
            raise _fail("B10", "ожидался JSON-объект", code="validation_error") from None
        if not isinstance(parsed, dict):
            raise _fail("B10", "ожидался JSON-объект", code="validation_error")
        return value
    if key == "revision":
        if not isinstance(value, str) or not _REVISION.fullmatch(value) or int(value) > 9223372036854775807:
            raise _fail("B10", "ожидалась десятичная ревизия", code="validation_error")
        return value
    if key == "agent":
        if not isinstance(value, str) or not _AGENT.fullmatch(value):
            raise _fail("B10", "ожидался root, root.N или UUID задачи", code="validation_error")
        return value
    if key in {"text", "prompt"}:
        if not isinstance(value, str) or not value.strip() or len(value) > MAX_TEXT or "\x00" in value:
            raise _fail("B10", "ожидался непустой текст ограниченной длины", code="validation_error")
        return value
    if key == "action":
        if value not in WORKER_ACTIONS:
            raise _fail("B3", "действие worker не разрешено")
        return value
    if key == "preset":
        if value not in ALLOWED_PRESETS:
            raise _fail("B3", "пресет проверки не разрешён")
        return value
    if key == "files":
        if not isinstance(value, Sequence) or isinstance(value, str) or not 0 < len(value) <= MAX_FILES:
            raise _fail("B10", "ожидался непустой список файлов", code="validation_error")
        for item in value:
            safe_relative_name(item)
            if item.startswith("-"):
                raise _fail("B10", "имя файла похоже на опцию", code="validation_error")
        return list(value)
    raise _fail("B3", "неизвестный параметр", code="validation_error")


def check_folder(path: Any) -> str:
    """Выбранная нативным диалогом папка: абсолютный нормализованный путь, не корень и не системный каталог."""
    if not isinstance(path, str) or not path.startswith("/") or "\x00" in path or "\\" in path or "//" in path:
        raise _fail("B10", "рабочая папка должна быть абсолютным путём")
    pure = PurePosixPath(path)
    if ".." in pure.parts or "." in pure.parts or str(pure) != path:
        raise _fail("B10", "рабочая папка должна быть нормализованным путём")
    if pure == PurePosixPath("/") or (len(pure.parts) == 2 and pure.parts[1] in SYSTEM_ROOTS):
        raise _fail("B10", "системный каталог нельзя выбрать рабочей папкой")
    return str(pure)


def check_grant(kind: Any, *, granted: Mapping[str, Any] | None, folder_id: str | None, staging_id: str | None = None) -> None:
    """Операция, меняющая файлы или сервер, требует шага-основания именно для этой папки (и staging, где он есть)."""
    if kind is None:
        return
    if kind not in GRANTS:
        raise _fail("B24", "неизвестный вид основания операции", code="validation_error")
    if folder_id is None:
        raise _fail("B24", "операция требует выбранной папки")
    if not granted or granted.get("folder_id") != folder_id or (kind != "preview" and granted.get("staging_id") != staging_id):
        raise _fail("B24", "нет основания: сначала шаг, который показывает владельцу этот эффект")


def check_environment(names: Sequence[str]) -> list[str]:
    """Дополнительные переменные окружения дочернего CLI (задаёт оператор, не renderer)."""
    out = []
    for name in names:
        if not isinstance(name, str) or not ENV_NAME.fullmatch(name) or name in DENIED_ENV_NAMES or name.startswith(DENIED_ENV_PREFIXES):
            raise _fail("B17", "переменная окружения не может быть передана CLI")
        out.append(name)
    return out


def check_ipc_payload_keys(keys: Sequence[str]) -> None:
    """Ответ renderer не содержит полей с секретами (пароль/cookie/CSRF/токен)."""
    bad = [k for k in keys if isinstance(k, str) and _SECRET_FIELDS.search(k)]
    if bad:
        raise _fail("B1", "в ответ интерфейсу попало секретное поле")


def check_contract(contract: Mapping[str, Any]) -> int:
    """Весь контракт моста разом. Возвращает число операций."""
    operations = contract.get("operations")
    if not isinstance(operations, Mapping) or not operations:
        raise _fail("B3", "контракт моста пуст", code="validation_error")
    for name, spec in operations.items():
        check_template(name, spec)
        grant = spec.get("grant")
        if grant is not None and grant not in GRANTS:
            raise _fail("B24", "неизвестный вид основания операции", code="validation_error")
        if spec.get("ssh") and not spec.get("workspace"):
            raise _fail("B24", "операция с SSH обязана быть привязана к папке")
    return len(operations)
