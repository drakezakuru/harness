"""Секреты ACP-клиента — только в памяти (`S134-25`, образец `GOOSE_CLIENT_SECRET_*`).

Значения приходят из окружения процесса (`SQWIDIX_ACP_CLIENT_SECRET_<NAME>`)
или из параметров `session/new` (заголовки HTTP MCP-серверов) и живут в
`ClientSecretStore`. Ни диск, ни журнал, ни печать их не получают: наружу
отдаются только имена, `repr`/`str` значения скрывают, а любой текст,
уходящий клиенту или в файл, проходит через `redact_text`.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from typing import Mapping

ENV_PREFIX = "SQWIDIX_ACP_CLIENT_SECRET_"
MAX_SECRETS = 32
MAX_SECRET_CHARS = 8192
MAX_NAME_CHARS = 64


class ClientSecretError(ValueError):
    """Некорректное имя или значение секрета клиента."""


@dataclass(frozen=True)
class ClientSecret:
    """Именованный секрет; `repr` и `str` никогда не показывают значение."""

    name: str
    _value: str = field(repr=False, compare=False)

    def value(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return f"ClientSecret(name={self.name!r}, value=[redacted])"

    def __str__(self) -> str:
        return f"ClientSecret(name={self.name!r}, value=[redacted])"


def _valid_name(name: str) -> bool:
    return (isinstance(name, str) and 0 < len(name) <= MAX_NAME_CHARS
            and name[0].isalpha() and all(char.isalnum() or char in "_-" for char in name)
            and name.upper() == name)


class ClientSecretStore:
    """Потокобезопасное хранилище секретов ACP-клиента; на диск ничего не пишется."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[str, ClientSecret] = {}

    def add(self, name: str, value: str) -> None:
        if not _valid_name(name):
            raise ClientSecretError("имя секрета ACP-клиента: A-Z, цифры, '_' и '-'")
        if not isinstance(value, str) or not value or len(value) > MAX_SECRET_CHARS:
            raise ClientSecretError("значение секрета ACP-клиента пустое или слишком длинное")
        with self._lock:
            if len(self._values) >= MAX_SECRETS and name not in self._values:
                raise ClientSecretError("слишком много секретов ACP-клиента")
            self._values[name] = ClientSecret(name, value)

    def get(self, name: str) -> str | None:
        with self._lock:
            secret = self._values.get(name)
            return None if secret is None else secret.value()

    def names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._values))

    def __len__(self) -> int:
        with self._lock:
            return len(self._values)

    def public_view(self) -> dict[str, object]:
        """Наружу — только имена; значений здесь нет по построению."""
        return {"names": list(self.names()), "count": len(self)}

    def redact_text(self, text: str) -> str:
        """Вырезать известные значения из текста, уходящего клиенту или в файл."""
        if not isinstance(text, str):
            return text
        out = text
        with self._lock:
            values = [secret.value() for secret in self._values.values()]
        for value in sorted(values, key=len, reverse=True):
            if value:
                out = out.replace(value, "[секрет вырезан]")
        return out

    @classmethod
    def from_environ(cls, environ: Mapping[str, str] | None = None, *, prefix: str = ENV_PREFIX) -> ClientSecretStore:
        """Прочитать `PREFIX<NAME>=...` из окружения; файлы не читаются и не создаются."""
        env = os.environ if environ is None else environ
        store = cls()
        for key in sorted(env):
            if not key.startswith(prefix):
                continue
            name = key[len(prefix):]
            store.add(name, env[key])
        return store
