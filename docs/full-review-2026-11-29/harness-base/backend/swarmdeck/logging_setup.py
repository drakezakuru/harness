"""Журнал процесса: уровень из окружения и вырезание секретов из всего, что попадает в вывод (сообщение и трассировка).

Код и так не пишет секреты в журнал; это вторая линия: если секрет всё же оказался в тексте исключения или чужой библиотеки
(адрес с токеном, заголовок), в вывод он не уйдёт (→ п. B2). Формат — одна строка на запись, время в UTC.
"""

from __future__ import annotations

import logging
import sys
import time
from typing import TextIO

from dontdo.guards.secrets import redact_text

DEFAULT_LEVEL = "INFO"
_FORMAT = "%(asctime)sZ %(levelname)s %(name)s: %(message)s"


class RedactingFormatter(logging.Formatter):
    converter = time.gmtime

    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record))[0]


def configure(level: str | None = None, *, stream: TextIO | None = None) -> logging.Handler:
    """Один обработчик на корневой журнал (повторный вызов заменяет прежний). Неверный уровень — `INFO`, а не отказ запуска."""
    name = (level or DEFAULT_LEVEL).strip().upper()
    resolved = logging.getLevelName(name)
    if not isinstance(resolved, int):
        resolved = logging.INFO
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(RedactingFormatter(_FORMAT, datefmt="%Y-%m-%dT%H:%M:%S"))
    handler.set_name("swarmdeck")
    root = logging.getLogger()
    root.handlers = [h for h in root.handlers if h.get_name() != "swarmdeck"] + [handler]
    root.setLevel(resolved)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # адреса запросов, в том числе с токеном бота, не пишем даже на INFO
    return handler
