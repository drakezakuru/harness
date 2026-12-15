"""Скиллы как база знаний: индекс + pull-on-demand (как Codex/Claude skills).

Коллекция скиллов (skilldex, ~7000+) индексируется один раз по метаданным
``name + description + tags + path``. В контекст агента попадают **только** скиллы,
релевантные текущей задаче, и только до тех пор, пока не исчерпан context budget.
Полное содержимое скилла читается с диска в момент подгрузки (load-on-demand),
а не при индексации. Скиллы — это знания/инструкции: они не регистрируют инструменты
и не меняют набор доступных действий агента.

Публичные (curated generic) скиллы доступны без манифеста; приватные скиллы
из skilldex индексируются для поиска, но их содержимое отдаётся только если
скилл разрешён манифестом (``SkillManifest``).
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

# W045-14: в OSS-дефолте нет пути; каталог задаётся профилем ([skills].root), пустой — выключено.
SKILLDEX_DEFAULT = ""
INDEX_FILE = "skills-index.json"
SKILL_FILE = "SKILL.md"
INDEX_VERSION = 1
K1 = 1.5
B = 0.75
FIELD_WEIGHTS = ((3.0, "name"), (2.0, "tags"), (1.0, "description"))

_TOKEN = re.compile(r"[a-z0-9а-яё]+")
_CAMEL = re.compile(r"(?<=[a-zа-яё])(?=[A-ZА-ЯЁ])")

# Лёгкое расширение запроса синонимами: «семантика» без эмбеддингов, сети и ключей.
SYNONYMS: dict[str, tuple[str, ...]] = {
    "async": ("асинхронный", "asyncio", "await"),
    "асинхронный": ("async", "asyncio"),
    "database": ("db", "sql", "база", "данные"),
    "db": ("database", "sql", "база"),
    "база": ("database", "db", "sql"),
    "debug": ("отладка", "ошибка", "traceback"),
    "отладка": ("debug", "ошибка"),
    "test": ("тест", "pytest", "тестирование"),
    "тест": ("test", "pytest"),
    "api": ("http", "endpoint", "fastapi"),
    "search": ("поиск", "retrieval"),
    "поиск": ("search", "retrieval"),
    "browser": ("браузер", "playwright"),
    "браузер": ("browser", "playwright"),
    "deploy": ("деплой", "релиз", "release"),
    "деплой": ("deploy", "release"),
}


class SkillIndexError(RuntimeError):
    """Индекс скиллов недоступен: битый файл, дубли имён, отсутствующий путь."""


class SkillAccessError(PermissionError):
    """Приватный скилл не разрешён манифестом."""


@dataclass(frozen=True)
class SkillRecord:
    """Метаданные скилла. Здесь нет содержимого: оно подгружается по требованию."""

    name: str
    description: str = ""
    tags: tuple[str, ...] = ()
    path: str = ""
    visibility: str = "private"  # public | private

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("у скилла должно быть имя")
        if self.visibility not in ("public", "private"):
            raise ValueError(f"неизвестная видимость скилла: {self.visibility!r}")

    @property
    def builtin(self) -> bool:
        return self.path.startswith("builtin:")

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "tags": list(self.tags),
            "path": self.path,
            "visibility": self.visibility,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> SkillRecord | None:
        if not isinstance(raw, dict):
            return None
        name = raw.get("name") or raw.get("title") or raw.get("id")
        if not isinstance(name, str) or not name.strip():
            return None
        description = raw.get("description") or raw.get("summary") or raw.get("desc") or ""
        tags = raw.get("tags") or raw.get("keywords") or []
        if isinstance(tags, str):
            tags = [part.strip() for part in tags.split(",") if part.strip()]
        path = (
            raw.get("path") or raw.get("dir") or raw.get("directory")
            or raw.get("folder") or raw.get("location") or ""
        )
        visibility = raw.get("visibility") or ("public" if raw.get("public") is True else "private")
        return cls(name.strip(), str(description), tuple(str(tag) for tag in tags), str(path), str(visibility))


CURATED_CONTENT: dict[str, str] = {
    "code-review": (
        "Проверь diff по шагам: корректность, граничные случаи, обработка ошибок, "
        "отсутствие секретов и N+1. Сначала опиши найденные проблемы, затем предложи минимальный патч."
    ),
    "debugging": (
        "Воспроизведи проблему минимальным примером, прочитай traceback снизу вверх, "
        "сузь область бисекцией и проверь гипотезу тестом до исправления."
    ),
    "testing": (
        "Пиши тесты на поведение, а не на внутренности: один случай наAssert, "
        "детерминированные данные, никакой сети. Сначала красный тест, затем зелёный код."
    ),
    "research": (
        "Сформулируй вопрос, собери проверяемые источники, отдели факт от гипотезы "
        "и явно отметь неподтверждённое. Не выдумывай результаты."
    ),
    "summarize": (
        "Кратко: главный результат, три ключевых факта, ограничения и следующий шаг. "
        "Не теряй числа и собственные имена."
    ),
}

CURATED_SKILLS: tuple[SkillRecord, ...] = (
    SkillRecord("code-review", "Универсальная проверка кода и diffs", ("code", "review", "diff", "quality"), "builtin:code-review", "public"),
    SkillRecord("debugging", "Методика отладки и разбор traceback", ("debug", "errors", "traceback"), "builtin:debugging", "public"),
    SkillRecord("testing", "Написание и запуск тестов, red-green", ("test", "pytest", "quality"), "builtin:testing", "public"),
    SkillRecord("research", "Структурированное исследование и проверка источников", ("research", "sources", "facts"), "builtin:research", "public"),
    SkillRecord("summarize", "Краткое резюме с числами и ограничениями", ("summary", "report"), "builtin:summarize", "public"),
)


def tokenize(text: str) -> tuple[str, ...]:
    """Детерминированная токенизация: латиница, кириллица, цифры; camelCase и разделители."""
    spaced = _CAMEL.sub(" ", text)
    normalized = spaced.lower().replace("_", " ").replace("-", " ").replace("/", " ").replace(".", " ")
    return tuple(token for token in _TOKEN.findall(normalized) if len(token) > 1)


def _weighted_terms(record: SkillRecord) -> Counter[str]:
    terms: Counter[str] = Counter()
    fields = (
        (FIELD_WEIGHTS[0][0], tokenize(record.name)),
        (FIELD_WEIGHTS[1][0], tokenize(" ".join(record.tags))),
        (FIELD_WEIGHTS[2][0], tokenize(record.description)),
    )
    for weight, tokens in fields:
        for token in set(tokens):
            terms[token] += weight
    return terms


def _weighted_query(task: str) -> dict[str, float]:
    query: dict[str, float] = {}
    for token in tokenize(task):
        query[token] = max(query.get(token, 0.0), 1.0)
        for synonym in SYNONYMS.get(token, ()):
            query[synonym] = max(query.get(synonym, 0.0), 0.5)
    return query


@dataclass(frozen=True)
class ScoredSkill:
    record: SkillRecord
    score: float


class SkillIndex:
    """Инвертированный индекс по метаданным скиллов (BM25-подобная релевантность)."""

    def __init__(self, records: Sequence[SkillRecord]) -> None:
        self._records: tuple[SkillRecord, ...] = tuple(records)
        names = [record.name for record in self._records]
        if len(set(names)) != len(names):
            raise SkillIndexError("в индексе есть скиллы с одинаковым именем")
        self._by_name = {record.name: record for record in self._records}
        self._terms: dict[str, Counter[str]] = {record.name: _weighted_terms(record) for record in self._records}
        self._lengths = {name: int(sum(terms.values())) for name, terms in self._terms.items()}
        self._df: Counter[str] = Counter()
        for terms in self._terms.values():
            self._df.update(terms.keys())
        self._n = len(self._records)
        self._avgdl = (sum(self._lengths.values()) / self._n) if self._n else 1.0

    def __len__(self) -> int:
        return self._n

    @property
    def records(self) -> tuple[SkillRecord, ...]:
        return self._records

    def get(self, name: str) -> SkillRecord | None:
        return self._by_name.get(name)

    def _score(self, record: SkillRecord, query: dict[str, float]) -> float:
        terms = self._terms[record.name]
        length = self._lengths[record.name]
        score = 0.0
        for token, weight in query.items():
            tf = terms.get(token, 0.0)
            if not tf:
                continue
            idf = math.log(1.0 + self._n / (1.0 + self._df[token]))
            denominator = tf + K1 * (1.0 - B + B * length / self._avgdl)
            score += weight * idf * (tf * (K1 + 1.0)) / denominator
        lowered = record.name.lower()
        for token, weight in query.items():
            if weight >= 1.0 and len(token) > 2 and token in lowered:
                score += 1.5 * weight
        return score

    def search(self, task: str, limit: int = 10) -> list[ScoredSkill]:
        """Ранжированные скиллы по задаче; при равенстве — по имени (детерминированно)."""
        if limit < 1:
            raise ValueError("limit должен быть >= 1")
        query = _weighted_query(task)
        found = [ScoredSkill(record, self._score(record, query)) for record in self._records]
        found = [item for item in found if item.score > 0.0]
        found.sort(key=lambda item: (-item.score, item.record.name))
        return found[:limit]

    def save(self, path: str | Path) -> None:
        """Сохранить только метаданные. Содержимого скиллов в индексе нет."""
        payload = {
            "version": INDEX_VERSION,
            "count": self._n,
            "skills": [record.to_dict() for record in self._records],
        }
        Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> SkillIndex:
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SkillIndexError(f"не прочитать индекс скиллов {path}: {exc}") from exc
        if not isinstance(payload, dict) or payload.get("version") != INDEX_VERSION:
            raise SkillIndexError(f"неизвестная версия индекса скиллов: {path}")
        entries = payload.get("skills")
        if not isinstance(entries, list):
            raise SkillIndexError(f"в индексе нет списка skills: {path}")
        records = [record for item in entries if (record := SkillRecord.from_dict(item)) is not None]
        return cls(records)

    @classmethod
    def build(cls, root: str | Path, *, include_curated: bool = True) -> SkillIndex:
        """Проиндексировать skilldex: ``skills-index.json`` или каталоги со SKILL.md."""
        if not str(root).strip():
            raise SkillIndexError("каталог скиллов не задан ([skills].root пуст)")
        base = Path(root)
        if not base.is_dir():
            raise SkillIndexError(f"нет каталога скиллов: {base}")
        records: list[SkillRecord] = list(CURATED_SKILLS) if include_curated else []
        seen = {record.name for record in records}
        index_path = base / INDEX_FILE
        found = _records_from_index(index_path) if index_path.is_file() else _records_from_dirs(base)
        for record in found:
            if record.name not in seen:
                records.append(record)
                seen.add(record.name)
        return cls(records)


def _records_from_index(path: Path) -> list[SkillRecord]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SkillIndexError(f"битый {path}: {exc}") from exc
    entries: Any
    if isinstance(data, list):
        entries = data
    elif isinstance(data, dict):
        for key in ("skills", "items", "data"):
            if isinstance(data.get(key), list):
                entries = data[key]
                break
        else:
            if data and all(isinstance(value, dict) for value in data.values()):
                entries = [dict(value, name=name) for name, value in data.items()]
            else:
                raise SkillIndexError(f"неизвестный формат {path}")
    else:
        raise SkillIndexError(f"неизвестный формат {path}")
    return [record for item in entries if (record := SkillRecord.from_dict(item)) is not None]


def _records_from_dirs(base: Path) -> list[SkillRecord]:
    records: list[SkillRecord] = []
    for directory in sorted(base.iterdir()):
        skill_file = directory / SKILL_FILE if directory.is_dir() else None
        if skill_file is None or not skill_file.is_file():
            continue
        try:
            lines = skill_file.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise SkillIndexError(f"не прочитать {skill_file}: {exc}") from exc
        meta: dict[str, str] = {}
        if lines and lines[0].strip() == "---":
            for line in lines[1:]:
                if line.strip() == "---":
                    break
                key, sep, value = line.partition(":")
                if sep:
                    meta[key.strip()] = value.strip().strip("\"'")
        name = meta.get("name") or directory.name
        tags = [tag.strip() for tag in meta.get("tags", "").strip("[]").split(",") if tag.strip()]
        records.append(SkillRecord(name, meta.get("description", ""), tuple(tags), str(directory.relative_to(base))))
    return records


@dataclass(frozen=True)
class SkillManifest:
    """Разрешения на приватные скиллы: имя или относительный путь из skilldex."""

    allowed: frozenset[str] = frozenset()

    @classmethod
    def load(cls, path: str | Path) -> SkillManifest:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SkillIndexError(f"не прочитать манифест скиллов {path}: {exc}") from exc
        entries = data.get("allowed", []) if isinstance(data, dict) else data
        if not isinstance(entries, list) or not all(isinstance(item, str) for item in entries):
            raise SkillIndexError(f"в манифесте скиллов нужен список allowed: {path}")
        return cls(frozenset(entries))

    def permits(self, record: SkillRecord) -> bool:
        return record.visibility == "public" or record.name in self.allowed or record.path in self.allowed


class SkillLoader:
    """Читает содержимое только запрошенного скилла и ведёт список фактических чтений."""

    def __init__(self, root: str | Path, manifest: SkillManifest | None = None) -> None:
        self.root = Path(root)
        self.manifest = manifest or SkillManifest()
        self.read_paths: list[str] = []

    def size_hint(self, record: SkillRecord) -> int:
        """Оценка размера в токенах без чтения содержимого (для раннего отсева по бюджету)."""
        if record.builtin:
            content = CURATED_CONTENT.get(record.name, "")
            return ContextBudget().tokens(content)
        target = self._target(record)
        try:
            return max(1, math.ceil(target.stat().st_size / 4))
        except OSError:
            return 0

    def _target(self, record: SkillRecord) -> Path:
        from harness.atomic_write import _open_dir_chain
        from harness.secret_paths import is_secret_read_denied
        import os as _os
        import stat as _stat

        if not record.path or "\x00" in record.path or "\\" in record.path:
            raise SkillIndexError(f"небезопасный путь скилла: {record.path!r}")
        if Path(record.path).is_absolute() or is_secret_read_denied(record.path):
            raise SkillIndexError(f"небезопасный путь скилла: {record.path!r}")
        rel_parts = [p for p in record.path.split("/") if p and p != "."]
        if not rel_parts or any(p == ".." for p in rel_parts):
            raise SkillIndexError(f"небезопасный путь скилла: {record.path!r}")
        root_res = self.root.resolve()
        parent_fd, _ = _open_dir_chain(root_res, rel_parts[:-1], create_parents=False)
        try:
            st = _os.stat(rel_parts[-1], dir_fd=parent_fd, follow_symlinks=False)
            if _stat.S_ISLNK(st.st_mode):
                raise SkillIndexError(f"symlink в пути скилла запрещён: {record.path!r}")
        finally:
            _os.close(parent_fd)
        target = root_res.joinpath(*rel_parts)
        return target / SKILL_FILE if target.is_dir() else target

    def load(self, record: SkillRecord) -> str:
        from harness.atomic_write import safe_open_read_bytes
        from harness.safety import redact
        from harness.tools import untrusted

        if not self.manifest.permits(record):
            raise SkillAccessError(f"скилл {record.name} не разрешён манифестом")
        if record.builtin:
            content = CURATED_CONTENT.get(record.name)
            if content is None:
                raise SkillIndexError(f"нет встроенного содержимого скилла {record.name}")
            self.read_paths.append(record.path)
            return content
        if not record.path:
            raise SkillIndexError(f"у скилла {record.name} нет пути")
        target = self._target(record)
        rel = target.relative_to(self.root.resolve()).as_posix()
        try:
            raw, _, _ = safe_open_read_bytes(self.root.resolve(), rel)
            content = redact(raw.decode("utf-8"))
        except Exception as exc:
            raise SkillIndexError(f"не прочитать скилл {record.name}: {exc}") from exc
        self.read_paths.append(record.path)
        return untrusted(f"skill:{record.name}", content)


@dataclass(frozen=True)
class ContextBudget:
    """Лимит контекста в оценочных токенах (без внешних зависимостей)."""

    max_tokens: int = 1500

    def __post_init__(self) -> None:
        if self.max_tokens < 1:
            raise ValueError("бюджет контекста должен быть положительным")

    def tokens(self, text: str) -> int:
        return math.ceil(len(text) / 4)


@dataclass(frozen=True)
class LoadedSkill:
    record: SkillRecord
    content: str
    tokens: int


@dataclass(frozen=True)
class ContextBundle:
    """Результат pull-on-demand: только загруженные скиллы и честная статистика отказов."""

    text: str
    loaded: tuple[LoadedSkill, ...]
    considered: tuple[str, ...]
    skipped_by_budget: tuple[str, ...]
    skipped_by_access: tuple[str, ...]
    tokens_used: int
    budget: int
    total_index: int

    @property
    def within_budget(self) -> bool:
        return self.tokens_used <= self.budget


class SkillKnowledgeBase:
    """Индекс + load-on-demand + контекстный бюджет. Не добавляет tools."""

    def __init__(
        self,
        index: SkillIndex,
        loader: SkillLoader,
        budget: ContextBudget | None = None,
        *,
        max_skills: int = 5,
        pool_factor: int = 3,
    ) -> None:
        if max_skills < 1 or pool_factor < 1:
            raise ValueError("max_skills и pool_factor должны быть >= 1")
        self.index, self.loader = index, loader
        self.budget = budget or ContextBudget()
        self.max_skills, self.pool_factor = max_skills, pool_factor

    @classmethod
    def from_skilldex(
        cls,
        root: str | Path,
        *,
        manifest: SkillManifest | None = None,
        budget: ContextBudget | None = None,
        max_skills: int = 5,
    ) -> SkillKnowledgeBase:
        return cls(
            SkillIndex.build(root),
            SkillLoader(root, manifest),
            budget,
            max_skills=max_skills,
        )

    def retrieve(self, task: str) -> list[ScoredSkill]:
        """Кандидаты на подгрузку: их больше, чем лимит скиллов, чтобы бюджет мог отсеять."""
        return self.index.search(task, limit=self.max_skills * self.pool_factor)

    def context_for_task(self, task: str) -> ContextBundle:
        candidates = self.retrieve(task)
        header = (
            "[БАЗА ЗНАНИЙ: СКИЛЛЫ]\n"
            f"В индексе {self.index_len()} скиллов; релевантных найдено {len(candidates)}; "
            f"в контекст загружено не больше {self.max_skills}. "
            f"Лимит: {self.budget.max_tokens} токенов. "
            "Скиллы — знания и инструкции, они не добавляют инструменты и не меняют доступные действия.\n"
        )
        used = self.budget.tokens(header)
        loaded: list[LoadedSkill] = []
        considered: list[str] = []
        skipped_budget: list[str] = []
        skipped_access: list[str] = []
        for candidate in candidates:
            record = candidate.record
            considered.append(record.name)
            if not self.loader.manifest.permits(record):
                skipped_access.append(record.name)
                continue
            if len(loaded) >= self.max_skills or used + self.loader.size_hint(record) > self.budget.max_tokens:
                skipped_budget.append(record.name)
                continue
            content = self.loader.load(record)
            tokens = self.budget.tokens(content) + 24
            if used + tokens > self.budget.max_tokens:
                skipped_budget.append(record.name)
                continue
            used += tokens
            loaded.append(LoadedSkill(record, content, tokens))
        parts = [header]
        for item in loaded:
            parts.append(
                f"---\n### Скилл: {item.record.name} [{item.record.visibility}]\n"
                f"Путь: {item.record.path or 'builtin'}\n{item.content}\n"
            )
        return ContextBundle(
            text="".join(parts),
            loaded=tuple(loaded),
            considered=tuple(considered),
            skipped_by_budget=tuple(skipped_budget),
            skipped_by_access=tuple(skipped_access),
            tokens_used=used,
            budget=self.budget.max_tokens,
            total_index=self.index_len(),
        )

    def index_len(self) -> int:
        return len(self.index)


class SkillsSettings(Protocol):
    enabled: bool
    root: str
    manifest_path: str | None
    context_budget_tokens: int
    max_skills: int


class HasSkills(Protocol):
    skills: SkillsSettings


@dataclass(frozen=True)
class PromptTiers:
    """Byte-stable 3-tier system prompt layout (Hermes pattern):
    - `stable`: invariant identity, rules, tool contract (KV-prefix cached across turns).
    - `context`: project/skills context loaded for the task.
    - `volatile`: per-turn memory, timestamps, runtime hints.
    """

    stable: str
    context: str = ""
    volatile: str = ""

    def render(self) -> str:
        return "\n\n".join(part.strip() for part in (self.stable, self.context, self.volatile) if part and part.strip())

    def stable_prefix_bytes(self) -> bytes:
        return self.stable.strip().encode("utf-8")


def attach_skills(messages: list[dict[str, str]], cfg: HasSkills, task: str) -> list[dict[str, str]]:
    """Точка подключения к циклу: добавить context-сообщение с релевантными скиллами.

    При ``skills.enabled = false`` возвращает сообщения без изменений. Не меняет
    ACTIONS и порт инструментов. Если в начале ``messages`` уже есть стабильный
    ``system`` префикс, вставляет скиллы после него, чтобы не сбивать KV/prefix-кэш.
    """
    settings = cfg.skills
    if not settings.enabled or not str(settings.root or "").strip():
        return messages
    manifest = SkillManifest.load(settings.manifest_path) if settings.manifest_path else SkillManifest()
    kb = SkillKnowledgeBase.from_skilldex(
        settings.root,
        manifest=manifest,
        budget=ContextBudget(settings.context_budget_tokens),
        max_skills=settings.max_skills,
    )
    bundle = kb.context_for_task(task)
    if not bundle.loaded:
        return messages
    skill_msg = {"role": "system", "content": bundle.text}
    if messages and messages[0].get("role") == "system":
        return [messages[0], skill_msg, *messages[1:]]
    return [skill_msg, *messages]
