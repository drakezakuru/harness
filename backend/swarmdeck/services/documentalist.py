"""Документалист (documentalist; РОЛИ-2026-10-17, Тир 4): контроль битых ссылок и дрейфа доков против кода.

Механика — кодом, без модели и без сети (ПД-1):
- битые ссылки в docs/: `[текст](цель)` и `[текст](цель#якорь)` — цель обязана существовать, якорь —
  быть среди `<a id="…">` целевого файла или GitHub-слагом его заголовка; внешние URL (http/https/
  mailto/tg) офлайн не проверяются — считаются отдельно, в находки не попадают;
- дрейф команд: упомянутые в код-фрагментах доков пути, привязанные к корням репозитория (`deploy/…`,
  `docs/…`, `backend/…`, …), обязаны существовать; `python -m swarmdeck.x.y` — модуль на месте;
  `pnpm <script>` / `npm run <script>` — скрипт есть в panel/package.json; `pytest` и `alembic`
  держатся на backend/pyproject.toml и backend/alembic.ini. Пути чужих проектов и рантайма VPS
  (`data/…`, `~/…`, `/srv/…`) против кода не проверимы и в находки не идут.

Сервис только читает файлы, ничего не правит и не ходит в сеть: дрейф уходит в ведомость
(`format_report`), правит документы роль documentalist по решению владельца
(сид — `agents/prompts/role__documentalist.md`). README/гайды обновляются по диффам сборок —
этот сервис даёт роли факт «что именно разошлось», а не домысел (B40).
"""

from __future__ import annotations

import json
import logging
import re
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

log = logging.getLogger("swarmdeck.documentalist")

# Корень репозитория по умолчанию: backend/swarmdeck/services/documentalist.py → parents[3].
REPO_ROOT = Path(__file__).resolve().parents[3]
DOCS_SUBDIR = "docs"
MAX_FILE_BYTES = 4 * 1024 * 1024  # больше не читаем; усечение честно помечается (B22)
ISSUES_IN_REPORT = 50  # сверх — счётчик, ведомость не распухает

# Виды находок.
BROKEN_LINK = "broken_link"  # файл-цель ссылки не существует
BROKEN_ANCHOR = "broken_anchor"  # файл есть, якоря в нём нет
MISSING_PATH = "missing_path"  # упомянутый в код-фрагменте путь не существует
MISSING_COMMAND = "missing_command"  # упомянутая команда больше не работает

# --- Регулярки ------------------------------------------------------------------------------------------------

_MD_LINK_RE = re.compile(r"!?\[[^\]\n]*\]\(\s*(<[^>]*>|[^\s)]+)(?:\s+[\"'][^\"')]*[\"'])?\s*\)")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")  # http:, mailto:, tg: — внешнее, офлайн не проверяем
_HEADER_RE = re.compile(r"^#{1,6}\s+(.*?)\s*#*$")
_HTML_ANCHOR_RE = re.compile(r"""<a\s+[^>]*(?:id|name)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_FENCE_RE = re.compile(r"^(```+|~~~+)\s*([\w+-]*)\s*$")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_LINE_ANCHOR_RE = re.compile(r"^L\d+(?:-L\d+)?$")  # GitHub-якоря строк: file.py#L10 — проверяем только файл

# Пути с расширением (docs/…/x.md, backend/swarmdeck/serve.py) и исполняемые ссылки без расширения
# (deploy/roy, deploy/swarmdeck-ops, scripts/pg_test_cluster.sh).
_PATH_TOKEN_RE = re.compile(
    r"(?<![\w@/.~-])((?:\./)?[\w@+~-]+(?:/[\w@+~.-]+)+?"
    r"\.(?:md|markdown|py|pyi|sh|bash|toml|sql|json|jsonl|ini|cfg|conf|yaml|yml|txt|service|timer|example))(?![\w/.-])",
    re.IGNORECASE,
)
_EXEC_TOKEN_RE = re.compile(r"(?<![\w@/.~-])((?:deploy|scripts)/[\w@+~.-]+(?:/[\w@+~.-]+)*)")
_PYMODULE_RE = re.compile(r"\bpython3?\s+-m\s+(swarmdeck(?:\.[\w-]+)+)")
_PNPM_RE = re.compile(r"\bpnpm\s+(?:run\s+)?([a-z][\w-]*)")
_NPM_RUN_RE = re.compile(r"\bnpm\s+run\s+([a-zA-Z][\w-]*)")
_PYTEST_RE = re.compile(r"(?<![\w/-])(?:uv\s+run\s+)?pytest\b")
_ALEMBIC_RE = re.compile(r"\balembic\s+(?:upgrade|downgrade|revision|heads|current|history|stamp)\b")
_TRAILING_PUNCT = ",;:).]}»"

# Языки fenced-блоков, внутри которых ищем команды и пути; прочее (text-деревья, диаграммы) пропускаем.
_CODE_LANGS = frozenset({"", "bash", "sh", "shell", "console", "zsh", "fish"})
# pnpm-команды, которые не обязаны быть script'ом в package.json.
_PNPM_BUILTINS = frozenset({
    "install", "i", "add", "remove", "rm", "uninstall", "up", "update", "dlx", "create", "init",
    "exec", "run", "start", "config", "env", "link", "unlink", "publish", "pack", "store", "rebuild",
    "audit", "outdated", "fetch", "patch", "prune", "dedupe", "why", "ls", "list", "info", "view",
    "login", "logout", "whoami", "ping", "doctor", "help", "setup", "import", "root", "bin",
})
# Проверяются только пути, привязанные к корням ЭТОГО репозитория: чужие проекты (`bridges2api/…`),
# рантайм-пути VPS (`data/…`, `~/…`, `/srv/…`) против кода не проверимы — не выдаём их за дрейф (B40).
_REPO_ANCHORS = frozenset({
    "docs", "deploy", "backend", "panel", "dontdo", "scripts", "researchers", "tools",
    "архитектура", "archive", "design-variants", "idealswarm",
})
# Шаблонные плейсхолдеры в путях (`docs/NN-часть/…`, `РЕВЬЮ-2026-10-XX.md`) — не пути, не проверяем.
_PLACEHOLDER_RE = re.compile(r"XX|NN|YYYY|MM|DD|[*<>…]")


@dataclass(frozen=True)
class DocIssue:
    """Одна находка дрейфа: документ, строка, что упомянуто и в чём расхождение."""

    kind: str  # BROKEN_LINK | BROKEN_ANCHOR | MISSING_PATH | MISSING_COMMAND
    doc: str  # путь документа относительно корня репозитория
    line: int
    reference: str  # дословно упомянутое: ссылка, путь или команда
    detail: str  # пояснение: «файл не существует», «нет скрипта в panel/package.json», …


@dataclass
class DriftReport:
    """Итог прохода; сводка для ведомости роли (единый формат)."""

    docs_scanned: int = 0
    links_checked: int = 0
    external_links: int = 0  # http/https/mailto/tg: офлайн не проверяются (B40 — не выдаём за «рабочие»)
    commands_checked: int = 0
    truncated: list[str] = field(default_factory=list)  # файлы прочитаны не целиком — честная пометка
    issues: list[DocIssue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.issues

    def by_kind(self, kind: str) -> list[DocIssue]:
        return [i for i in self.issues if i.kind == kind]

    def summary(self) -> str:
        """Одна строка для журнала джоба (как у соседних сервисов)."""
        return (
            f"документов {self.docs_scanned}, ссылок {self.links_checked} (внешних {self.external_links}), "
            f"команд {self.commands_checked}, проблем {len(self.issues)} "
            f"(ссылки {len(self.by_kind(BROKEN_LINK))}, якоря {len(self.by_kind(BROKEN_ANCHOR))}, "
            f"пути {len(self.by_kind(MISSING_PATH))}, команды {len(self.by_kind(MISSING_COMMAND))})"
        )


def format_report(report: DriftReport) -> str:
    """Ведомость единого формата: что проверено / находки / действия / предложения."""
    lines = [
        "Документалист · контроль дрейфа доков против кода",
        "",
        f"Проверено: {report.summary()}.",
    ]
    if report.truncated:
        lines.append(f"Прочитаны не целиком (> {MAX_FILE_BYTES} байт): {len(report.truncated)} — "
                     + ", ".join(report.truncated[:5]))
    if report.issues:
        lines.append("")
        lines.append(f"Находки ({len(report.issues)}):")
        for issue in report.issues[:ISSUES_IN_REPORT]:
            lines.append(f"- [{issue.kind}] {issue.doc}:{issue.line} — {issue.reference} ({issue.detail})")
        if len(report.issues) > ISSUES_IN_REPORT:
            lines.append(f"…и ещё {len(report.issues) - ISSUES_IN_REPORT} — полный список в DriftReport.issues.")
    else:
        lines.append("Находок нет: ссылки и команды соответствуют коду.")
    lines.append("")
    lines.append("Действия: правки не вносятся — сервис только фиксирует дрейф; документы правит роль "
                 "documentalist по диффам сборок и этой ведомости.")
    if report.issues:
        lines.append("Предложения владельцу: принять правки документов по списку находок "
                     "или пометить отдельные упоминания как исторические (архив).")
    return "\n".join(lines)


# --- Текстовая разметка ------------------------------------------------------------------------------------------


def _line_starts(text: str) -> list[int]:
    starts = [0]
    for match in re.finditer("\n", text):
        starts.append(match.end())
    return starts


def _line_no(starts: list[int], pos: int) -> int:
    return bisect_right(starts, pos)


def _mask_fences(text: str) -> str:
    """Содержимое fenced-блоков заменяется пробелами (позиции сохраняются): ссылки и заголовки
    внутри ``` — не markdown-разметка, а примеры; сканировать их как разметку — ложные находки."""
    out = list(text)
    open_end: int | None = None
    pos = 0
    for line in text.splitlines(keepends=True):
        if _FENCE_RE.match(line.rstrip("\n")):
            if open_end is None:
                open_end = pos + len(line)
            else:
                for i in range(open_end, pos):
                    if out[i] != "\n":
                        out[i] = " "
                open_end = None
        pos += len(line)
    if open_end is not None:  # незакрытый блок — маскируем до конца файла
        for i in range(open_end, len(out)):
            if out[i] != "\n":
                out[i] = " "
    return "".join(out)


def _code_segments(text: str) -> Iterator[tuple[int, str]]:
    """(номер строки, фрагмент кода) из fenced-блоков разрешённых языков и из inline-`code`.

    Fenced-блоки прочих языков (json, python, tree-диаграммы) внутрь не заходят: там токены —
    данные примеров, а не команды; inline-`code` вне блоков сканируется всегда.
    """
    starts = _line_starts(text)
    in_fence = False
    lang_ok = False
    pos = 0
    for line in text.splitlines(keepends=True):
        lineno = _line_no(starts, pos)
        fence = _FENCE_RE.match(line.rstrip("\n"))
        if fence:
            if not in_fence:
                in_fence = True
                lang_ok = fence.group(2).lower() in _CODE_LANGS
            else:
                in_fence, lang_ok = False, False
            pos += len(line)
            continue
        if in_fence:
            if lang_ok:
                yield lineno, line.rstrip("\n")
        else:
            for match in _INLINE_CODE_RE.finditer(line):
                yield lineno, match.group(1)
        pos += len(line)


def github_slug(header: str) -> str:
    """GitHub-слаг заголовка: нижний регистр, пунктуация выбрасывается, пробелы → дефисы.

    Unicode-aware: кириллица сохраняется (`## 11. Безопасность (план)` → `11-безопасность-план`).
    """
    header = re.sub(r"<[^>]*>", "", header)  # html внутри заголовка в слаг не попадает
    out: list[str] = []
    for ch in header.strip().lower().replace("`", ""):
        if ch.isalnum() or ch in "-_":
            out.append(ch)
        elif ch.isspace():
            out.append("-")
    return "".join(out)


def collect_anchors(text: str) -> set[str]:
    """Якоря документа: явные `<a id="…">` + GitHub-слаги заголовков (дубли получают -1, -2, …)."""
    anchors = {m.group(1) for m in _HTML_ANCHOR_RE.finditer(text)}
    masked = _mask_fences(text)
    seen: dict[str, int] = {}
    for line in masked.splitlines():
        header = _HEADER_RE.match(line)
        if not header:
            continue
        slug = github_slug(header.group(1))
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        anchors.add(slug if count == 0 else f"{slug}-{count}")
    return anchors


# --- Проверка ссылок --------------------------------------------------------------------------------------------


def _split_target(raw: str) -> tuple[str, str]:
    """(путь, якорь) из цели ссылки; путь может быть пустым (`#якорь` — ссылка внутрь документа)."""
    target = raw.strip()
    if target.startswith("<") and target.endswith(">"):
        target = target[1:-1]
    target = unquote(target)
    path, _, frag = target.partition("#")
    return path.strip(), frag.strip()


def _resolve_link(doc: Path, link_path: str, repo_root: Path) -> Path | None:
    """Цель ссылки: относительно документа; выход за корень репозитория — не резолвим (None)."""
    try:
        resolved = (doc.parent / link_path).resolve()
        resolved.relative_to(repo_root.resolve())
    except (OSError, ValueError):
        return None
    return resolved


def _rel(doc: Path, repo_root: Path) -> str:
    try:
        return str(doc.relative_to(repo_root))
    except ValueError:
        return str(doc)


def _check_links(doc: Path, text: str, repo_root: Path, anchors_cache: dict[Path, set[str]],
                 report: DriftReport) -> None:
    rel_doc = _rel(doc, repo_root)
    masked = _mask_fences(text)
    starts = _line_starts(text)
    for match in _MD_LINK_RE.finditer(masked):
        raw = match.group(1)
        path_part, frag = _split_target(raw)
        if _SCHEME_RE.match(path_part):
            report.external_links += 1
            continue
        report.links_checked += 1
        lineno = _line_no(starts, match.start())
        if not path_part:  # #якорь внутри того же документа
            target = doc
        else:
            resolved = _resolve_link(doc, path_part, repo_root)
            if resolved is None:
                report.issues.append(DocIssue(BROKEN_LINK, rel_doc, lineno, raw[:200],
                                              "цель выходит за корень репозитория"))
                continue
            target = resolved
            if not target.exists():
                report.issues.append(DocIssue(BROKEN_LINK, rel_doc, lineno, raw[:200],
                                              "файл или каталог не существует"))
                continue
        if not frag or _LINE_ANCHOR_RE.fullmatch(frag):
            continue  # без якоря либо якорь-строка (#L10): проверяем только существование файла
        if target.is_dir():
            readme = target / "README.md"  # ссылка на каталог с якорем — на его README
            if not readme.is_file():
                continue
            target = readme
        if target not in anchors_cache:
            anchors_cache[target] = collect_anchors(target.read_text("utf-8", errors="replace"))
        anchors = anchors_cache[target]
        lowered = {a.lower() for a in anchors}
        if frag not in anchors and frag.lower() not in lowered:
            report.issues.append(DocIssue(BROKEN_ANCHOR, rel_doc, lineno, raw[:200],
                                          f"в файле нет якоря «{frag[:80]}»"))


# --- Проверка команд и путей -------------------------------------------------------------------------------------


def _checkable_token(token: str) -> str:
    """Токен нормализуется к проверяемому пути репозитория или «» (проверять нечего)."""
    cleaned = token.strip().strip(_TRAILING_PUNCT)
    if not cleaned or cleaned.startswith(("/", "~/")):  # абсолютные и home-пути — не репозиторий
        return ""
    if _PLACEHOLDER_RE.search(cleaned):
        return ""
    if cleaned.split("/", 1)[0] not in _REPO_ANCHORS:
        return ""
    return cleaned


def _resolve_path_token(token: str, repo_root: Path, doc_dir: Path) -> bool:
    """Путь из код-фрагмента существует? Пробуем папку документа (ссылки в инлайн-коде), корень,
    затем backend/ и backend/swarmdeck/ — документы пишут пути и «от backend» (`services/postman.py`)."""
    candidates = [doc_dir / token, repo_root / token]
    if token.startswith("scripts/"):
        candidates.append(repo_root / "backend" / token)
    candidates += [repo_root / "backend" / token, repo_root / "backend" / "swarmdeck" / token]
    return any(c.exists() for c in candidates)


def _module_exists(module: str, repo_root: Path) -> bool:
    """`python -m swarmdeck.x.y` → backend/swarmdeck/x/y.py или пакет x/y/__init__.py."""
    parts = module.split(".")
    base = repo_root / "backend"
    module_file = base.joinpath(*parts).with_suffix(".py")
    package = base.joinpath(*parts) / "__init__.py"
    return module_file.is_file() or package.is_file()


def _load_pnpm_scripts(repo_root: Path) -> set[str] | None:
    """Скрипты panel/package.json; None — файла нет вовсе (тогда любой pnpm <script> — дрейф)."""
    pkg = repo_root / "panel" / "package.json"
    try:
        data = json.loads(pkg.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    scripts = data.get("scripts")
    return set(scripts) if isinstance(scripts, dict) else set()


def _pytest_configured(repo_root: Path) -> bool:
    pyproject = repo_root / "backend" / "pyproject.toml"
    try:
        return "[tool.pytest.ini_options]" in pyproject.read_text("utf-8")
    except OSError:
        return False


def _check_commands(doc: Path, text: str, repo_root: Path, report: DriftReport, *,
                    scripts: set[str] | None, pytest_ok: bool, alembic_ok: bool) -> None:
    rel_doc = _rel(doc, repo_root)
    seen_paths: set[str] = set()
    seen_commands: set[str] = set()

    def missing(kind: str, lineno: int, ref: str, detail: str, dedup: set[str]) -> None:
        if ref in dedup:  # одна и та же команда в документе — одна находка
            return
        dedup.add(ref)
        report.issues.append(DocIssue(kind, rel_doc, lineno, ref[:200], detail))

    for lineno, segment in _code_segments(text):
        tokens = {_checkable_token(t) for t in
                  [*_PATH_TOKEN_RE.findall(segment), *_EXEC_TOKEN_RE.findall(segment)]} - {""}
        for token in sorted(tokens):
            report.commands_checked += 1
            if not _resolve_path_token(token, repo_root, doc.parent):
                missing(MISSING_PATH, lineno, token, "путь не существует", seen_paths)
        for match in _PYMODULE_RE.finditer(segment):
            module = match.group(1)
            report.commands_checked += 1
            if not _module_exists(module, repo_root):
                missing(MISSING_COMMAND, lineno, f"python -m {module}",
                        "модуля нет в backend/", seen_commands)
        for regex, prefix in ((_PNPM_RE, "pnpm"), (_NPM_RUN_RE, "npm run")):
            for match in regex.finditer(segment):
                name = match.group(1)
                if regex is _PNPM_RE and name in _PNPM_BUILTINS:
                    continue
                report.commands_checked += 1
                if scripts is None:
                    missing(MISSING_COMMAND, lineno, f"{prefix} {name}",
                            "panel/package.json не найден или не разобран", seen_commands)
                elif name not in scripts:
                    missing(MISSING_COMMAND, lineno, f"{prefix} {name}",
                            "нет такого скрипта в panel/package.json", seen_commands)
        if _PYTEST_RE.search(segment):
            report.commands_checked += 1
            if not pytest_ok:
                missing(MISSING_COMMAND, lineno, "pytest",
                        "нет [tool.pytest.ini_options] в backend/pyproject.toml", seen_commands)
        if _ALEMBIC_RE.search(segment):
            report.commands_checked += 1
            if not alembic_ok:
                missing(MISSING_COMMAND, lineno, "alembic", "нет backend/alembic.ini", seen_commands)


# --- Проход целиком ----------------------------------------------------------------------------------------------


def iter_docs(docs_root: Path, *, exclude_dirs: frozenset[str] = frozenset()) -> Iterator[Path]:
    """Markdown-файлы docs/ (симлинки пропускаются, скрытые каталоги не заходят).

    `exclude_dirs` — имена подкаталогов docs/, которые не сканируем: по умолчанию вызывающий
    исключает `архив/` (исторические документы, дрейф там ожидаем и не actionable — docs/README).
    """
    if not docs_root.is_dir():
        return
    for path in sorted(docs_root.rglob("*.md")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(docs_root)
        if any(part.startswith(".") for part in rel.parts):
            continue
        if rel.parts and rel.parts[0] in exclude_dirs:
            continue
        yield path


def scan_tree(repo_root: str | Path, *, docs_subdir: str = DOCS_SUBDIR,
              extra_docs: Iterable[str | Path] = (),
              exclude_dirs: Iterable[str] = ("архив",)) -> DriftReport:
    """Один проход сторожа: все *.md в `<root>/docs/` (+ extra_docs явными путями). Только чтение."""
    root = Path(repo_root)
    report = DriftReport()
    anchors_cache: dict[Path, set[str]] = {}
    scripts = _load_pnpm_scripts(root)
    pytest_ok = _pytest_configured(root)
    alembic_ok = (root / "backend" / "alembic.ini").is_file()
    docs = list(iter_docs(root / docs_subdir, exclude_dirs=frozenset(exclude_dirs)))
    docs += [Path(p) for p in extra_docs if Path(p).is_file()]
    for doc in docs:
        try:
            raw = doc.read_bytes()
        except OSError as exc:
            log.warning("documentalist: не читается %s (%s)", doc, type(exc).__name__)
            continue
        report.docs_scanned += 1
        if len(raw) > MAX_FILE_BYTES:
            report.truncated.append(_rel(doc, root))
            raw = raw[:MAX_FILE_BYTES]
        text = raw.decode("utf-8", errors="replace")
        _check_links(doc, text, root, anchors_cache, report)
        _check_commands(doc, text, root, report, scripts=scripts, pytest_ok=pytest_ok, alembic_ok=alembic_ok)
    return report


def scan_repo() -> DriftReport:
    """Проход по текущему репозиторию (корень выводится из положения модуля)."""
    return scan_tree(REPO_ROOT)
