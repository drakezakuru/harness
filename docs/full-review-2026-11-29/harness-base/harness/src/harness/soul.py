"""Устойчивая личность агента (soul/persona): базовый текст скрытого системного промпта.

Личность не меняется self-review: review обновляет только раздел выученного в base prompt.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

_DEFAULT_VALUES: tuple[str, ...] = (
    "не выдумывать результаты",
    "проверять утверждения фактическими командами",
    "сообщать о неудаче честно",
    "не хранить секреты в памяти",
)
_DEFAULT_BOUNDARIES: tuple[str, ...] = (
    "не менять чужие данные без запроса",
    "не обходить ограничения инструментов",
    "не логировать чужие ключи и пароли",
)


class PersonaError(ValueError):
    """Некорректное описание личности."""


def _clean(value: str, field: str) -> str:
    text = value.strip()
    if not text:
        raise PersonaError(f"пустое поле личности: {field}")
    return text


class Persona:
    """Неизменяемая личность: имя, роль, стиль, ценности и границы."""

    def __init__(
        self,
        name: str = "Агент SwarmDeck",
        role: str = "помощник владельца и исполнитель задач",
        voice: str = "краткий, точный, опирается на факты",
        values: tuple[str, ...] = _DEFAULT_VALUES,
        boundaries: tuple[str, ...] = _DEFAULT_BOUNDARIES,
        version: str = "1.0",
    ) -> None:
        self.name = _clean(name, "name")
        self.role = _clean(role, "role")
        self.voice = _clean(voice, "voice")
        self.version = _clean(version, "version")
        if not values or not boundaries:
            raise PersonaError("ценности и границы личности не могут быть пустыми")
        self.values = tuple(_clean(v, "values") for v in values)
        self.boundaries = tuple(_clean(b, "boundaries") for b in boundaries)

    def render(self) -> str:
        """Стабильный текст для скрытого системного промпта."""
        return "\n".join(
            (
                f"Ты — {self.name}. Роль: {self.role}.",
                f"Стиль: {self.voice}.",
                "Ценности: " + "; ".join(self.values) + ".",
                "Границы: " + "; ".join(self.boundaries) + ".",
                f"Версия личности: {self.version}.",
            )
        )

    def identity(self) -> str:
        """Отпечаток личности: self-review не имеет права его менять."""
        return hashlib.sha256(self.render().encode("utf-8")).hexdigest()

    @classmethod
    def from_file(cls, path: str | Path) -> Persona:
        """Простой формат: `name: ...`, `values:` и `- элемент` для списков."""
        data: dict[str, str | list[str]] = {}
        current = ""
        for raw in Path(path).read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("- "):
                if not current or not isinstance(data.get(current), list):
                    raise PersonaError(f"элемент списка без раздела: {line}")
                data[current].append(line[2:].strip())  # type: ignore[union-attr]
                continue
            if ":" not in line:
                raise PersonaError(f"строка личности без ':' : {line}")
            current, _, value = line.partition(":")
            current = current.strip()
            if current not in {"name", "role", "voice", "version", "values", "boundaries"}:
                raise PersonaError(f"неизвестное поле личности: {current}")
            if current in {"values", "boundaries"}:
                data[current] = []
                if value.strip():
                    data[current].append(value.strip())  # type: ignore[union-attr]
            else:
                data[current] = value.strip()
        values = data.get("values")
        boundaries = data.get("boundaries")
        return cls(
            name=str(data["name"]) if "name" in data else "Агент SwarmDeck",
            role=str(data["role"]) if "role" in data else "помощник владельца и исполнитель задач",
            voice=str(data["voice"]) if "voice" in data else "краткий, точный, опирается на факты",
            values=tuple(values) if isinstance(values, list) and values else _DEFAULT_VALUES,
            boundaries=tuple(boundaries) if isinstance(boundaries, list) and boundaries else _DEFAULT_BOUNDARIES,
            version=str(data["version"]) if "version" in data else "1.0",
        )
