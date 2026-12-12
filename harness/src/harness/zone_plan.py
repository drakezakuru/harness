"""F-01: детерминированный планировщик зон, брифы зон и волны.

Модуль чистый: без модели, сети и git. Вход — markdown-план в формате WORK.md и
необязательный ``zone-map.toml``; выход — зоны с владением файлами, зависимостями,
критериями приёмки, волнами по Кана и самодостаточными брифами.

Инварианты (нарушение — :class:`ZonePlanError` до spawn, fail-closed):

* у каждого пункта есть хотя бы один файл/каталог владения (``unassigned_item``);
* явное владение (``files:``) не пересекается с владением другого пункта
  (``file_overlap``); неявное владение (area/mentions) может сливать пункты в одну зону;
* нет циклов зависимостей (``dependency_cycle``);
* все проверки зон есть в allowlist хоста (``check_unavailable``), если он передан;
* путей с ``..``, абсолютных и секретных путей во владении нет;
* зон не больше ``max_zones``, ``parallel`` — только 2–3 (A20: бюджеты — шаги и секунды,
  никаких токенов/КБ).

Порядок зон и батчей детерминирован: ID пунктов сортируются, union-find даёт
устойчивые группы, ``plan_sha256`` не зависит от порядка строк плана.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from .instructions import normalize_rel, path_mentions
from .safety import redact
from .secret_paths import is_secret_path

ZONE_ROLES: frozenset[str] = frozenset({"implementer"})
PARALLEL_MIN = 2
PARALLEL_MAX = 3
MAX_ZONES_MIN = 1
MAX_ZONES_MAX = 32
MATCHER = "explicit+zone_map+path_mentions"
REQUIRED_BRIEF_SECTIONS: tuple[str, ...] = (
    "## Цель",
    "## Пункты",
    "## Владение файлами",
    "## База и ветка",
    "## Запреты",
    "## Правила",
    "## Проверки",
    "## Критерии приёмки",
    "## Отчёт",
    "## Коммит",
)
_ITEM_RE = re.compile(
    r"^\s*[-*+]\s+\[(?P<state>[ xX])\]\s+\*\*(?P<id>S\d{3}-\d{2})\*\*\s*(?P<rest>.*)$"
)
_HEADING_RE = re.compile(r"^\s{0,3}(?P<marks>#{1,6})\s+(?P<title>.+?)\s*$")
_FIELD_RE = re.compile(r"^\s{2,}(?P<key>[a-z][a-z0-9_]*)\s*:\s*(?P<value>.*)$")
_ID_RE = re.compile(r"S\d{3}-\d{2}")
_RISK_PREFIX_RE = re.compile(r"^(?:риск|risk)\s+", re.IGNORECASE)
_KNOWN_ITEM_FIELDS = frozenset({"files", "depends", "checks", "acceptance"})
_URL_SCHEMES = frozenset({"http", "https", "ftp", "file", "mailto", "ssh", "git"})


class ZonePlanError(ValueError):
    """Ошибка планирования зон; ``code`` — машинная причина, ``details`` — факты для журнала."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details)

    def __str__(self) -> str:
        if not self.details:
            return self.message
        facts = ", ".join(f"{key}={value!r}" for key, value in sorted(self.details.items()))
        return f"{self.message} ({facts})"


def _as_tuple(value: Iterable[str]) -> tuple[str, ...]:
    return tuple(str(item) for item in value)


def _unique_sorted(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted({value for value in values if value}))


def _split_list(values: Iterable[str], *, separators: str = ",") -> tuple[str, ...]:
    """Поля пункта: ``a, b`` / ``a; b`` → отдельные значения без пустых хвостов."""
    found: list[str] = []
    for raw in values:
        text = str(raw)
        if ";" in text and ":" not in text.split(";", 1)[0]:
            parts = text.split(";")
        else:
            parts = text.split(separators)
        for part in parts:
            cleaned = part.strip().strip("`").strip()
            if cleaned:
                found.append(cleaned)
    return tuple(dict.fromkeys(found))


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("*", "").replace("`", "")).strip()


# --- пути -----------------------------------------------------------------------------------------------
def normalize_ownership_path(raw: Any) -> str | None:
    """Нормализовать путь владения: posix, относительно workspace, без ``./``/``..``/секретов.

    Каталог хранится без завершающего ``/``; вложенность проверяется по компонентам.
    ``None`` — путь недопустим (абсолютный, выходит за workspace, секретный, пустой).
    """
    cleaned = str(raw).strip().strip("`").strip() if isinstance(raw, str) else ""
    if not cleaned:
        return None
    if is_secret_path(cleaned):
        return None
    normalized = normalize_rel(cleaned)
    if not normalized:
        return None
    return normalized


def _declared_path(raw: Any, *, where: str) -> str:
    """Строгий путь из ``files:``/``zone_map``: ошибка вместо молчаливого выброса."""
    cleaned = str(raw).strip().strip("`").strip() if isinstance(raw, str) else ""
    if is_secret_path(cleaned):
        raise ZonePlanError("secret_path", f"{where}: секретный путь запрещён", path=cleaned)
    path = normalize_ownership_path(cleaned)
    if path is None:
        raise ZonePlanError(
            "invalid_path",
            f"{where}: путь должен быть относительным posix-путём без '..'",
            path=cleaned,
        )
    return path


def _has_glob(path: str) -> bool:
    return any(char in path for char in "*?[")


def _component_prefix(left: str, right: str) -> bool:
    """Один путь — каталог-префикс другого по границе компонента."""
    return left == right or right.startswith(left + "/") or left.startswith(right + "/")


def _segment_may_overlap(left: str, right: str) -> bool:
    if left == right:
        return True
    left_glob, right_glob = _has_glob(left), _has_glob(right)
    if not left_glob and not right_glob:
        return False
    if left_glob and right_glob:
        # Два шаблона в одном сегменте потенциально пересекаются: сомнение — конфликт.
        return True
    if left_glob:
        return fnmatchcase(right, left)
    return fnmatchcase(left, right)


def _segments_overlap(
    left: tuple[str, ...], right: tuple[str, ...], seen: dict[tuple[int, int], bool] | None = None
) -> bool:
    """Существует ли путь, подходящий обоим шаблонам (сегментный ``**``)."""
    memo: dict[tuple[int, int], bool] = {} if seen is None else seen

    def walk(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == len(left) and j == len(right):
            result = True
        elif i == len(left):
            result = all(segment == "**" for segment in right[j:])
        elif j == len(right):
            result = all(segment == "**" for segment in left[i:])
        elif left[i] == "**":
            result = walk(i + 1, j) or walk(i, j + 1)
        elif right[j] == "**":
            result = walk(i, j + 1) or walk(i + 1, j)
        else:
            result = _segment_may_overlap(left[i], right[j]) and walk(i + 1, j + 1)
        memo[key] = result
        return result

    return walk(0, 0)


def paths_overlap(left: str, right: str) -> bool:
    """Консервативное пересечение владения: равенство, каталог-префикс, glob-шаблоны."""
    if left == right:
        return True
    if _has_glob(left) or _has_glob(right):
        return _segments_overlap(tuple(left.split("/")), tuple(right.split("/")))
    return _component_prefix(left, right)


def ownership_covers(path: str, owned: Sequence[str]) -> bool:
    """Входит ли конкретный путь в манифест владения (каталог покрывает файлы под ним)."""
    for owner in owned:
        if not owner:
            continue
        if not _has_glob(owner):
            if path == owner or path.startswith(owner + "/"):
                return True
        elif _segments_overlap(tuple(owner.split("/")), tuple(path.split("/"))):
            return True
    return False


# --- разбор плана ---------------------------------------------------------------------------------------
@dataclass(frozen=True)
class PlanItem:
    """Один пункт WORK-подобного плана."""

    id: str
    section: str
    title: str
    area: str
    risk: str
    license: str
    source: str
    body: str
    files: tuple[str, ...]
    depends: tuple[str, ...]
    checks: tuple[str, ...]
    acceptance: tuple[str, ...]
    path_mentions: tuple[str, ...]
    line: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "section": self.section,
            "title": self.title,
            "area": self.area,
            "risk": self.risk,
            "license": self.license,
            "source": self.source,
            "body": self.body,
            "files": list(self.files),
            "depends": list(self.depends),
            "checks": list(self.checks),
            "acceptance": list(self.acceptance),
            "path_mentions": list(self.path_mentions),
            "line": self.line,
        }


@dataclass
class _ItemBuilder:
    id: str
    line: int
    section: str
    area: str = ""
    risk: str = ""
    license: str = ""
    source: str = ""
    body: list[str] = field(default_factory=list)
    fields: dict[str, list[str]] = field(default_factory=dict)


def _finish_item(builder: _ItemBuilder) -> PlanItem:
    body_lines = [line.strip() for line in builder.body if line.strip()]
    body = "\n".join(body_lines)
    title = ""
    for line in body_lines:
        candidate = _plain(line)
        if candidate and not candidate.lower().startswith("решение:"):
            title = candidate
            break
    if not title and body_lines:
        title = _plain(body_lines[0])
    if not title:
        title = builder.area or builder.id
    raw_files = _split_list(builder.fields.get("files", ()))
    explicit_depends = _split_list(builder.fields.get("depends", ()))
    mentions = tuple(
        sorted(
            {
                normalized
                for mention in path_mentions(body)
                if (normalized := normalize_ownership_path(mention)) is not None
            }
        )
    )
    referenced = set(_ID_RE.findall(body))
    for value in explicit_depends:
        referenced.update(_ID_RE.findall(value))
    referenced.discard(builder.id)
    checks = _split_list(builder.fields.get("checks", ()))
    acceptance = _split_list(builder.fields.get("acceptance", ()))
    return PlanItem(
        id=builder.id,
        section=builder.section,
        title=title,
        area=builder.area,
        risk=builder.risk,
        license=builder.license,
        source=builder.source,
        body=body,
        files=raw_files,
        depends=tuple(sorted(referenced)),
        checks=checks,
        acceptance=acceptance,
        path_mentions=mentions,
        line=builder.line,
    )


def _meta(rest: str) -> tuple[str, str, str, str]:
    """``area · risk · license · source``; источник может содержать ``·``."""
    cleaned = rest.strip().strip("·").strip()
    parts = [part.strip() for part in cleaned.split("·")] if "·" in cleaned else [
        part.strip() for part in cleaned.split("|")
    ]
    while len(parts) < 4:
        parts.append("")
    area, risk, license_part = parts[0], parts[1], parts[2]
    source = " · ".join(parts[3:]).strip().strip("`").strip()
    risk = _RISK_PREFIX_RE.sub("", risk).strip()
    return (
        area.strip("`"),
        risk,
        license_part.strip("`"),
        source,
    )


def parse_plan_items(text: str) -> tuple[PlanItem, ...]:
    """Разобрать WORK-подобный markdown; неизвестное поле — ``unknown_item_field``."""
    if not isinstance(text, str):
        raise ZonePlanError("invalid_plan", "план должен быть строкой")
    items: list[PlanItem] = []
    seen_ids: set[str] = set()
    section = ""
    current: _ItemBuilder | None = None

    def flush() -> None:
        nonlocal current
        if current is not None:
            if current.id in seen_ids:
                raise ZonePlanError(
                    "duplicate_item_id", f"пункт {current.id} встречается дважды", item=current.id
                )
            seen_ids.add(current.id)
            items.append(_finish_item(current))
            current = None

    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip()
        heading = _HEADING_RE.match(line)
        if heading:
            flush()
            section = heading.group("title").strip()
            continue
        item = _ITEM_RE.match(line)
        if item:
            flush()
            area, risk, license_part, source = _meta(item.group("rest"))
            current = _ItemBuilder(
                id=item.group("id"),
                line=lineno,
                section=section,
                area=area,
                risk=risk,
                license=license_part,
                source=source,
            )
            continue
        if current is None:
            continue
        field_match = _FIELD_RE.match(line)
        if field_match:
            key = field_match.group("key")
            value = field_match.group("value")
            if key in _KNOWN_ITEM_FIELDS:
                current.fields.setdefault(key, []).append(value)
                continue
            if key in _URL_SCHEMES and value.lstrip().startswith("//"):
                current.body.append(line.strip())
                continue
            raise ZonePlanError(
                "unknown_item_field",
                f"пункт {current.id}: неизвестное поле `{key}` (строка {lineno})",
                item=current.id,
                field=key,
                line=lineno,
            )
        if line.strip():
            current.body.append(line.strip())
    flush()
    if not items:
        raise ZonePlanError("empty_plan", "в плане нет ни одного пункта формата `- [ ] **Sxxx-xx**`")
    return tuple(items)


# --- zone-map.toml --------------------------------------------------------------------------------------
@dataclass(frozen=True)
class ZoneMap:
    """Явная карта владения: area → пути и точечные переопределения по ID пункта."""

    areas: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    items: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    @classmethod
    def empty(cls) -> ZoneMap:
        return cls({}, {})


def _zone_map_paths(values: Any, *, where: str) -> tuple[str, ...]:
    if not isinstance(values, list):
        raise ZonePlanError("invalid_zone_map", f"{where}: ожидался массив путей")
    paths: list[str] = []
    for raw in values:
        if not isinstance(raw, str):
            raise ZonePlanError("invalid_zone_map", f"{where}: пути должны быть строками")
        paths.append(_declared_path(raw, where=where))
    return _unique_sorted(paths)


def parse_zone_map(text: str) -> ZoneMap:
    """Строгий разбор ``zone-map.toml``: только ``[areas]`` и ``[items.<ID>]``."""
    if not isinstance(text, str):
        raise ZonePlanError("invalid_zone_map", "zone-map должен быть строкой")
    if not text.strip():
        return ZoneMap.empty()
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ZonePlanError("invalid_zone_map", f"zone-map.toml: {exc}") from exc
    unknown = set(data) - {"areas", "items"}
    if unknown:
        raise ZonePlanError(
            "unknown_zone_map_key",
            "zone-map.toml: неизвестные секции",
            keys=tuple(sorted(unknown)),
        )
    areas: dict[str, tuple[str, ...]] = {}
    for area, values in (data.get("areas") or {}).items():
        if not isinstance(area, str) or not area.strip():
            raise ZonePlanError("invalid_zone_map", "[areas]: имя area должно быть непустой строкой")
        if not isinstance(values, list) or not values:
            raise ZonePlanError(
                "invalid_zone_map", f"[areas.{area}]: ожидался непустой массив путей"
            )
        areas[area] = _zone_map_paths(values, where=f"areas.{area}")
    items: dict[str, tuple[str, ...]] = {}
    for item_id, table in (data.get("items") or {}).items():
        if not _ID_RE.fullmatch(str(item_id)):
            raise ZonePlanError(
                "invalid_zone_map", f"[items.{item_id}]: ID должен выглядеть как S123-45"
            )
        if not isinstance(table, dict):
            raise ZonePlanError("invalid_zone_map", f"[items.{item_id}]: ожидалась таблица")
        unknown_item = set(table) - {"files"}
        if unknown_item:
            raise ZonePlanError(
                "unknown_zone_map_key",
                f"[items.{item_id}]: неизвестные ключи",
                keys=tuple(sorted(unknown_item)),
            )
        values = table.get("files", [])
        if not isinstance(values, list) or not values:
            raise ZonePlanError(
                "invalid_zone_map", f"[items.{item_id}].files: ожидался непустой массив путей"
            )
        items[str(item_id)] = _zone_map_paths(values, where=f"items.{item_id}.files")
    return ZoneMap(areas=areas, items=items)


def load_zone_map(path: Path) -> ZoneMap:
    return parse_zone_map(Path(path).read_text(encoding="utf-8"))


# --- владение и зоны ------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Ownership:
    """Владение одного пункта: явное, выведенное и полный список."""

    item_id: str
    explicit: tuple[str, ...]
    inferred: tuple[str, ...]
    files: tuple[str, ...]


@dataclass(frozen=True)
class ZoneGroup:
    """Связная группа пунктов — заготовка зоны."""

    id: str
    item_ids: tuple[str, ...]
    files: tuple[str, ...]


@dataclass(frozen=True)
class OwnershipPlan:
    assignments: tuple[Ownership, ...]
    groups: tuple[ZoneGroup, ...]
    manifest: Mapping[str, tuple[str, ...]]
    matcher: str = MATCHER


def _normalized_declared(values: Iterable[str], *, where: str) -> tuple[str, ...]:
    return _unique_sorted(_declared_path(value, where=where) for value in values)


def assign_ownership(
    items: Sequence[PlanItem], zone_map: ZoneMap | None = None
) -> OwnershipPlan:
    """Владение файлами и union-find по пересечениям; ошибки — до spawn.

    Явное ``files:`` — эксклюзивное владение: пересечение с любым владением другого
    пункта (явным или выведенным) — ``file_overlap``. Неявные пересечения
    (``zone_map``/упоминания путей) объединяют пункты в одну зону.
    """
    mapping = zone_map or ZoneMap.empty()
    ordered = sorted(items, key=lambda item: item.id)
    by_id = {item.id: item for item in ordered}
    if len(by_id) != len(ordered):
        raise ZonePlanError("duplicate_item_id", "дублирующиеся ID пунктов плана")
    unknown_items = sorted(set(mapping.items) - set(by_id))
    if unknown_items:
        raise ZonePlanError(
            "unknown_zone_map_item",
            "zone-map.toml ссылается на пункты, которых нет в плане",
            items=tuple(unknown_items),
        )
    assignments: list[Ownership] = []
    for item in ordered:
        explicit = _normalized_declared(item.files, where=f"files:{item.id}")
        mapped = tuple(mapping.items.get(item.id, ())) + tuple(mapping.areas.get(item.area, ()))
        inferred_paths = list(mapped) + list(item.path_mentions)
        inferred = _unique_sorted(
            path for raw in inferred_paths if (path := normalize_ownership_path(raw)) is not None
        )
        inferred = tuple(path for path in inferred if path not in explicit)
        files = _unique_sorted((*explicit, *inferred))
        if not files:
            raise ZonePlanError(
                "unassigned_item",
                f"пункт {item.id}: нет владения — добавьте `files:` или запись в zone-map.toml",
                item=item.id,
            )
        assignments.append(Ownership(item.id, explicit, inferred, files))

    # Явное владение эксклюзивно: пересечение с любым владением соседа — ошибка планирования.
    for index, left in enumerate(assignments):
        for right in assignments[index + 1:]:
            for left_path in left.explicit:
                for right_path in right.files:
                    if paths_overlap(left_path, right_path):
                        raise ZonePlanError(
                            "file_overlap",
                            f"пункты {left.item_id} и {right.item_id} претендуют на один путь",
                            items=(left.item_id, right.item_id),
                            paths=(left_path, right_path),
                        )
            for right_path in right.explicit:
                for left_path in left.files:
                    if paths_overlap(right_path, left_path):
                        raise ZonePlanError(
                            "file_overlap",
                            f"пункты {left.item_id} и {right.item_id} претендуют на один путь",
                            items=(left.item_id, right.item_id),
                            paths=(right_path, left_path),
                        )

    parent = list(range(len(assignments)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(first: int, second: int) -> None:
        root_a, root_b = find(first), find(second)
        if root_a != root_b:
            parent[max(root_a, root_b)] = min(root_a, root_b)

    for left_index, left in enumerate(assignments):
        for right_index in range(left_index + 1, len(assignments)):
            right = assignments[right_index]
            if any(
                paths_overlap(left_path, right_path)
                for left_path in left.files
                for right_path in right.files
            ):
                union(left_index, right_index)

    buckets: dict[int, list[int]] = {}
    for index in range(len(assignments)):
        buckets.setdefault(find(index), []).append(index)

    groups: list[ZoneGroup] = []
    used_ids: set[str] = set()
    for members in buckets.values():
        item_ids = tuple(sorted(assignments[index].item_id for index in members))
        files = _unique_sorted(
            path for index in members for path in assignments[index].files
        )
        base = "z-" + item_ids[0].lower()
        zone_id = base
        suffix = 2
        while zone_id in used_ids:
            zone_id = f"{base}-{suffix}"
            suffix += 1
        used_ids.add(zone_id)
        groups.append(ZoneGroup(zone_id, item_ids, files))
    groups.sort(key=lambda group: group.id)

    # Защита от ошибки в сравнении: разные зоны не должны владеть одним путём.
    for index, left in enumerate(groups):
        for right in groups[index + 1:]:
            for left_path in left.files:
                for right_path in right.files:
                    if paths_overlap(left_path, right_path):
                        raise ZonePlanError(
                            "file_overlap",
                            f"зоны {left.id} и {right.id} пересекаются по владению",
                            zones=(left.id, right.id),
                            paths=(left_path, right_path),
                        )

    manifest = {group.id: group.files for group in groups}
    return OwnershipPlan(tuple(assignments), tuple(groups), manifest)


@dataclass(frozen=True)
class AcceptanceSpec:
    """Критерий приёмки пункта, перенесённый в бриф зоны."""

    id: str
    item_id: str
    index: int
    text: str
    kind: str
    required: bool = True
    check_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "item_id": self.item_id,
            "index": self.index,
            "text": self.text,
            "kind": self.kind,
            "required": self.required,
            "check_id": self.check_id,
        }


def acceptance_kind(text: str) -> str:
    """Вид критерия по префиксу: ``manual:``, ``tool:``/``action:``, иначе check."""
    lowered = text.strip().lower()
    if lowered.startswith(("manual:", "manual ")):
        return "manual"
    if lowered.startswith(("tool:", "tool_result:", "action:")):
        return "tool_result"
    return "check"


def acceptance_check_id(text: str) -> str | None:
    """check_id критерия вида ``check:<id>`` или первого токена текста."""
    raw = text.strip()
    lowered = raw.lower()
    for prefix in ("check:", "tool:", "tool_result:", "action:", "manual:"):
        if lowered.startswith(prefix):
            raw = raw[len(prefix):].strip()
            if prefix in ("tool:", "tool_result:", "action:", "manual:"):
                return None
            break
    token = re.split(r"[\s,;]+", raw, maxsplit=1)[0].strip() if raw else ""
    return token or None


def _acceptance_specs(item: PlanItem) -> tuple[AcceptanceSpec, ...]:
    specs: list[AcceptanceSpec] = []
    for index, text in enumerate(item.acceptance, start=1):
        kind = acceptance_kind(text)
        specs.append(
            AcceptanceSpec(
                id=f"{item.id}/{index}",
                item_id=item.id,
                index=index,
                text=text,
                kind=kind,
                required=True,
                check_id=acceptance_check_id(text) if kind == "check" else None,
            )
        )
    return tuple(specs)


def _zone_title(members: Sequence[PlanItem]) -> str:
    first = members[0]
    return first.title or first.id


@dataclass(frozen=True)
class Zone:
    """Зона реализации: пункты, владение, зависимости, проверки и критерии."""

    id: str
    title: str
    items: tuple[str, ...]
    files: tuple[str, ...]
    depends: tuple[str, ...]
    checks: tuple[str, ...]
    acceptance: tuple[AcceptanceSpec, ...]
    role: str = "implementer"
    wave: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "items": list(self.items),
            "files": list(self.files),
            "depends": list(self.depends),
            "checks": list(self.checks),
            "acceptance": [spec.to_dict() for spec in self.acceptance],
            "role": self.role,
            "wave": self.wave,
        }


@dataclass(frozen=True)
class Wave:
    """Уровень Кана: зоны одного уровня, порезанные на батчи не больше ``parallel``."""

    index: int
    batches: tuple[tuple[str, ...], ...]

    def to_dict(self) -> dict[str, Any]:
        return {"index": self.index, "batches": [list(batch) for batch in self.batches]}


@dataclass(frozen=True)
class ZonePlan:
    """Результат планирования: пункты, зоны, волны и манифест владения."""

    items: tuple[PlanItem, ...]
    zones: tuple[Zone, ...]
    waves: tuple[Wave, ...]
    ownership: Mapping[str, tuple[str, ...]]
    plan_sha256: str
    parallel: int = 3
    matcher: str = MATCHER

    def item(self, item_id: str) -> PlanItem:
        for item in self.items:
            if item.id == item_id:
                return item
        raise KeyError(item_id)

    def zone(self, zone_id: str) -> Zone:
        for zone in self.zones:
            if zone.id == zone_id:
                return zone
        raise KeyError(zone_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": 1,
            "matcher": self.matcher,
            "plan_sha256": self.plan_sha256,
            "parallel": self.parallel,
            "items": [item.id for item in self.items],
            "zones": [zone.to_dict() for zone in self.zones],
            "waves": [wave.to_dict() for wave in self.waves],
            "ownership": {zone_id: list(paths) for zone_id, paths in sorted(self.ownership.items())},
        }


def validate_zone_role(role: str) -> str:
    if role not in ZONE_ROLES:
        raise ZonePlanError(
            "unsupported_zone_role",
            f"роль зоны `{role}` не поддерживается; разрешено: {sorted(ZONE_ROLES)}",
            role=role,
        )
    return role


def _validate_parallel(parallel: int) -> int:
    if isinstance(parallel, bool) or not isinstance(parallel, int) or not PARALLEL_MIN <= parallel <= PARALLEL_MAX:
        raise ZonePlanError(
            "invalid_parallel",
            f"parallel должен быть целым числом {PARALLEL_MIN}–{PARALLEL_MAX}",
            parallel=parallel,
        )
    return parallel


def _validate_max_zones(max_zones: int) -> int:
    if (
        isinstance(max_zones, bool)
        or not isinstance(max_zones, int)
        or not MAX_ZONES_MIN <= max_zones <= MAX_ZONES_MAX
    ):
        raise ZonePlanError(
            "invalid_max_zones",
            f"max_zones должен быть целым числом {MAX_ZONES_MIN}–{MAX_ZONES_MAX}",
            max_zones=max_zones,
        )
    return max_zones


def _waves(zones: Sequence[Zone], parallel: int) -> tuple[Wave, ...]:
    remaining = {zone.id: set(zone.depends) for zone in zones}
    resolved: set[str] = set()
    waves: list[Wave] = []
    while remaining:
        ready = sorted(zone_id for zone_id, deps in remaining.items() if deps <= resolved)
        if not ready:
            raise ZonePlanError(
                "dependency_cycle",
                "цикл зависимостей между зонами",
                zones=tuple(sorted(remaining)),
                items=tuple(
                    sorted(item for zone in zones if zone.id in remaining for item in zone.items)
                ),
            )
        batches = tuple(
            tuple(ready[index:index + parallel]) for index in range(0, len(ready), parallel)
        )
        waves.append(Wave(index=len(waves), batches=batches))
        resolved.update(ready)
        for zone_id in ready:
            remaining.pop(zone_id)
    return tuple(waves)


def _plan_digest(items: Sequence[PlanItem]) -> str:
    canonical = {
        "schema": 1,
        "matcher": MATCHER,
        "items": [item.to_dict() for item in sorted(items, key=lambda item: item.id)],
    }
    payload = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_zone_plan(
    items: Sequence[PlanItem],
    zone_map: ZoneMap | None = None,
    *,
    parallel: int = 3,
    max_zones: int = 12,
    allowlist: Mapping[str, Any] | Iterable[str] | None = None,
) -> ZonePlan:
    """Собрать зоны, зависимости и волны; всё недетерминированное исключено."""
    _validate_parallel(parallel)
    _validate_max_zones(max_zones)
    ordered = tuple(sorted(items, key=lambda item: item.id))
    if not ordered:
        raise ZonePlanError("empty_plan", "план пуст")
    ownership = assign_ownership(ordered, zone_map)
    if len(ownership.groups) > max_zones:
        raise ZonePlanError(
            "max_zones",
            f"зон больше max_zones={max_zones}",
            zones=len(ownership.groups),
            max_zones=max_zones,
        )
    by_id = {item.id: item for item in ordered}
    item_zone: dict[str, str] = {}
    for group in ownership.groups:
        for item_id in group.item_ids:
            item_zone[item_id] = group.id

    zones: list[Zone] = []
    for group in ownership.groups:
        members = [by_id[item_id] for item_id in group.item_ids]
        checks = _unique_sorted(check for member in members for check in member.checks)
        acceptance = tuple(spec for member in members for spec in _acceptance_specs(member))
        zones.append(
            Zone(
                id=group.id,
                title=_zone_title(members),
                items=group.item_ids,
                files=group.files,
                depends=(),
                checks=checks,
                acceptance=acceptance,
                role=validate_zone_role("implementer"),
            )
        )

    resolved: list[Zone] = []
    for zone in zones:
        depends: set[str] = set()
        for item_id in zone.items:
            item = by_id[item_id]
            for dependency in item.depends:
                if dependency == item_id:
                    continue
                if dependency not in by_id:
                    raise ZonePlanError(
                        "unknown_dependency",
                        f"пункт {item_id} зависит от отсутствующего {dependency}",
                        item=item_id,
                        dependency=dependency,
                    )
                target_zone = item_zone[dependency]
                if target_zone != zone.id:
                    depends.add(target_zone)
        resolved.append(replace(zone, depends=tuple(sorted(depends))))
    zones = sorted(resolved, key=lambda zone: zone.id)

    if allowlist is not None:
        available = set(allowlist.keys()) if isinstance(allowlist, Mapping) else set(allowlist)
        missing = _unique_sorted(
            check for zone in zones for check in zone.checks if check not in available
        )
        if missing:
            raise ZonePlanError(
                "check_unavailable",
                "проверки зон отсутствуют в [verification].allowlist хоста",
                checks=missing,
            )

    waves = _waves(zones, parallel)
    zone_wave = {
        zone_id: wave.index for wave in waves for batch in wave.batches for zone_id in batch
    }
    zones = [replace(zone, wave=zone_wave[zone.id]) for zone in zones]
    return ZonePlan(
        items=ordered,
        zones=tuple(zones),
        waves=waves,
        ownership=dict(ownership.manifest),
        plan_sha256=_plan_digest(ordered),
        parallel=parallel,
        matcher=MATCHER,
    )


# --- бриф зоны ------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class BriefContext:
    """Хост-факты, без которых бриф не самодостаточен."""

    base_sha: str
    branch: str
    worktree: str
    run_id: str
    checks: Mapping[str, Any]
    integration_branch: str | None = None
    revision: int = 0


def _command_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (tuple, list)):
        return " ".join(str(part) for part in value)
    return str(value)


def _evidence_for(spec: AcceptanceSpec) -> str:
    if spec.kind == "tool_result":
        return "успешный вызов инструмента в текущей ревизии"
    if spec.kind == "manual":
        return "подтверждение владельца"
    text = spec.text.strip()
    if text.lower().startswith("contains:"):
        return f"успешная проверка {spec.check_id or 'check'} и маркер {text.split(':', 1)[1].strip()!r}"
    return f"успешный VerificationRunner с check_id={spec.check_id or spec.text!r} в текущей ревизии"


def render_brief(zone: Zone, plan: ZonePlan, context: BriefContext) -> str:
    """Самодостаточный бриф зоны; одинаковые входы дают одинаковый sha256."""
    validate_zone_role(zone.role)
    for check in zone.checks:
        if check not in context.checks:
            raise ZonePlanError(
                "check_unavailable",
                f"для проверки {check} нет команды в контексте брифа",
                checks=(check,),
                zone=zone.id,
            )
    lines: list[str] = [f"# Бриф зоны {zone.id}", "", "## Цель", ""]
    lines.append(
        f"Реализовать зону {zone.id} ({_plain(zone.title)}) по пунктам "
        f"{', '.join(zone.items)}; всё остальное — вне владения зоны."
    )
    lines.extend(["", "## Пункты", ""])
    for item_id in zone.items:
        item = plan.item(item_id)
        lines.append(f"### {item.id} — {_plain(item.title)}")
        lines.append(
            f"risk: {item.risk or 'n/a'} · license: {item.license or 'n/a'} · "
            f"source: {item.source or 'n/a'}"
        )
        if item.body:
            lines.append("")
            lines.append(item.body)
        lines.append("")
    lines.extend(["", "## Владение файлами", ""])
    for path in zone.files:
        lines.append(f"- `{path}`")
    lines.append("")
    lines.append("Всё остальное менять нельзя; чужие файлы — `ownership_violation`.")
    lines.extend(["", "## База и ветка", ""])
    lines.append(f"- base_sha: `{context.base_sha}`")
    lines.append(f"- branch: `{context.branch}`")
    lines.append(f"- worktree: `{context.worktree}`")
    lines.append(f"- run_id: `{context.run_id}`")
    if context.integration_branch:
        lines.append(f"- integration_branch: `{context.integration_branch}`")
    lines.extend(["", "## Запреты", ""])
    lines.extend(
        [
            "- не пушить и не создавать теги;",
            "- не трогать другие зоны и их файлы;",
            "- не менять версию проекта и `roles/`;",
            "- не логировать секреты и содержимое ключей;",
            "- не добавлять лимиты по токенам или КБ (A20);",
            "- не писать в общую папку вместо своего worktree.",
        ]
    )
    lines.extend(["", "## Правила", ""])
    lines.extend(
        [
            "- A20: бюджеты зоны — только шаги и секунды; других лимитов нет;",
            "- код — только MIT/Apache-2.0/BSD; AGPL/FSL — чтение UX без копирования;",
            "- секреты хранятся только вне git с правами 0600 и не попадают в отчёт;",
            "- чужие файлы не менять; коммит делает только харнесс после `finish`.",
        ]
    )
    lines.extend(["", "## Проверки", ""])
    for check in zone.checks:
        lines.append(f"- `{check}`: `{_command_text(context.checks[check])}`")
    lines.append("- полный сьют запускается только на гейте, не в зоне.")
    lines.extend(["", "## Критерии приёмки", ""])
    if zone.acceptance:
        for spec in zone.acceptance:
            state = "обязательный" if spec.required else "необязательный"
            lines.append(
                f"- `{spec.id}` ({state}, kind={spec.kind}, ревизия {context.revision}): "
                f"{_plain(spec.text)}; доказательство — {_evidence_for(spec)}."
            )
    else:
        lines.append("- отдельных критериев нет: приёмка по проверкам зоны.")
    lines.extend(["", "## Отчёт", ""])
    lines.append(
        "Вернуть JSON зоны: `status`, `commit_sha`, `branch`, `worktree`, `changed_files[]`, "
        "`checks[] {id,status}`, `acceptance[] {id,status,evidence}`, `blockers[]`, "
        "`report`."
    )
    lines.append("`finish.report` обязателен: без машинного отчёта зона не `completed`.")
    lines.extend(["", "## Коммит", ""])
    lines.append(f"Сообщение: `zone {zone.id}: {_plain(zone.title)}`")
    lines.append("")
    lines.append("```text")
    lines.append(f"zone {zone.id}: {_plain(zone.title)}")
    lines.append("")
    lines.append(f"Zone: {zone.id}")
    lines.append(f"Run: {context.run_id}")
    lines.append(f"Base-Sha: {context.base_sha}")
    lines.append("```")
    lines.append("")
    return redact("\n".join(lines))


def brief_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
