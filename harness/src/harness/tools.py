"""Реальный порт инструментов: файлы, браузер, сеть, порождение. Без `shell` (T-32).

Браузер и сеть — подключаемые драйверы; содержимое страниц и файлов — недоверенные данные.
Записи в workspace атомарные (dir_fd + O_NOFOLLOW + O_EXCL + fsync + rename); секретные и VCS/CLI
пути запрещены каноническим `secret_paths` (B2 / N1 / N2 / N5).
"""

from __future__ import annotations

import ast
import fnmatch
import ipaddress
import json
import os
import re
import socket
import stat
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from .commands import ProjectCommand
    from .config import Config
    from .project_memory import ProjectMemoryStore
    from .skills_progressive import SkillsProgressiveIndex
    from .subagent_registry import SubagentRegistry

from .atomic_write import WriteTransaction, atomic_write_bytes, safe_open_read_bytes
from .actions import ProtocolError, validate
from .background import (
    AUTO_BACKGROUND_NEVER_ACTIONS,
    AutoBackgroundResult,
    BackgroundTasks,
    DEFAULT_AUTO_BACKGROUND_TIMEOUT_MS,
    format_auto_background_response,
    validate_auto_background_timeout_ms,
)
from .children import ChildManager
from .code_search import ReadTracker
from .code_map import MAX_MAP_TOP, build_code_map
from .edit_blocks import (
    EditProtocolError,
    HashlineMismatchError,
    SearchReplaceError,
    apply_hashline_edits,
    apply_search_replace,
    format_edit_error,
    format_hashlines,
    line_anchor,
    line_hash,
    normalize_edit_blocks,
)
from .file_claims import FileClaimStore
from .git_guard import check_git_command
from .shell_hints import (
    NativeToolAntipattern,
    classify_native_tool_antipattern,
    detect_native_tool_antipattern,
    detect_shell_mismatch_hint,
    shell_observation_hints,
)
from .images import (
    MAX_IMAGE_BYTES,
    ImageInfo,
    ImageRegistry,
    human_size,
    image_observation,
    sniff_image,
    within_limits,
)
from .limits import parse_physical_limits
from .network_gate import NetworkDeniedError, NetworkGate, fetch_pinned_public_bytes, resolve_and_validate_public_ip
from .plugins import PluginRegistry
from .port import ToolError, ToolPort
from .safety import redact
from .secret_paths import assert_write_path_allowed, is_secret_read_denied, is_vcs_or_config_path
from .session import Session
from .subagent_registry import WorkerLiveness

OUTPUT_LIMIT = 8000       # символов в контекст; больше — в артефакт, в контекст хвост и путь
TAIL_CHARS = 2000
FETCH_BYTES = 2_000_000
_UNTRUSTED_CLOSE_RE = re.compile(r"</\s*untrusted_content\s*>", re.IGNORECASE)
# S132-13: маркеры усечения распознаются только в начале наблюдения (или сразу после открывающего
# тега `untrusted`): содержимое страницы не может подделать метаданные журнала.
_UNTRUSTED_OPEN_RE = re.compile(r'<untrusted_content [^<>\n]*>\n')
_OFFLOADED_RE = re.compile(r"\[вывод (\d+) символов вынесен в артефакт: ([^\]\n]+)\]")
_CUT_RE = re.compile(r"\[вывод усечён, (\d+) символов\]")


class BrowserDriver(Protocol):
    def open(self, url: str) -> str: ...
    def click(self, selector: str) -> str: ...
    def type(self, selector: str, text: str) -> str: ...
    def screenshot(self) -> bytes: ...


class WebClient(Protocol):
    def search(self, query: str, limit: int) -> str: ...
    def fetch(self, url: str) -> str: ...


def untrusted(source: str, body: str) -> str:
    """Пометка недоверенного содержимого с экранированием вложенных закрывающих тегов."""
    safe_source = source.replace('"', "'").replace("\n", " ").replace("\r", " ")
    safe_body = _UNTRUSTED_CLOSE_RE.sub("&lt;/untrusted_content&gt;", body)
    return f'<untrusted_content source="{safe_source}">\n{safe_body}\n</untrusted_content>'


def _redact_file(text: str) -> str:
    try:
        from dontdo.guards.secrets import redact_text
    except ImportError:
        return redact(text)
    return redact(redact_text(text)[0])


def truncation_of(observation: str, *, artifacts_dir: Path | str | None = None) -> dict[str, Any] | None:
    """S132-13: что `_budget` усёк в этом наблюдении; `None` — текст полный.

    Наблюдение может быть обёрнуто в `untrusted(...)`, поэтому маркер ищется в начале текста
    или сразу после открывающего тега, а не по всей строке. ``artifacts_dir`` — каталог артефактов
    этой сессии: путь «вынесенного» файла принимается, только если он внутри него, иначе маркер
    подделан содержимым страницы и не считается. Маркер «усечён» без артефакта бывает лишь у порта
    без сессии, поэтому в цикле (``artifacts_dir`` задан) он не принимается.
    """
    opened = _UNTRUSTED_OPEN_RE.match(observation)
    start = opened.end() if opened is not None else 0
    match = _OFFLOADED_RE.match(observation, start)
    if match is not None:
        artifact = match.group(2)
        if artifacts_dir is not None and not _under_dir(artifact, artifacts_dir):
            return None
        return {"original_chars": int(match.group(1)), "artifact": artifact}
    if artifacts_dir is None:
        match = _CUT_RE.match(observation, start)
        if match is not None:
            return {"original_chars": int(match.group(1)), "artifact": None}
    return None


def _under_dir(path: str, root: Path | str) -> bool:
    try:
        base = os.path.abspath(os.fspath(root))
        return os.path.commonpath([os.path.abspath(path), base]) == base
    except ValueError:  # разные диски
        return False


def python_syntax_note(path: str, data: bytes) -> str:
    """S136-09: результат `ast.parse` для записанного файла `.py` — наблюдение, а не запрет.

    Проверка идёт после записи и никогда её не блокирует: сбой самой проверки — «не проверен».
    Грамматика берётся у интерпретатора харнесса; её версия указана в ошибке.
    """
    if not str(path).replace("\\", "/").lower().endswith(".py"):
        return ""
    version = f"py{sys.version_info.major}.{sys.version_info.minor}"
    try:
        ast.parse(data, filename=path)
    except SyntaxError as exc:
        return "синтаксис: ОШИБКА " + _syntax_error_text(exc, version)
    except (ValueError, RecursionError) as exc:  # нулевой байт в источнике, слишком глубокая вложенность
        return f"синтаксис: ОШИБКА [{version}] {exc.__class__.__name__}: {exc}"
    except Exception as exc:  # noqa: BLE001 — проверка не должна ронять уже успешную запись
        return f"синтаксис: не проверен ({exc.__class__.__name__})"
    return "синтаксис: ok"


def _syntax_error_text(exc: SyntaxError, version: str) -> str:
    line, column = exc.lineno or 0, exc.offset or 1
    where = f"{line}:{column}: " if exc.lineno else ""
    text = f"[{version}] {where}{exc.msg}"
    source_line = (exc.text or "").rstrip("\n")
    if source_line and exc.lineno:
        shown = source_line[:200]
        text += f"\n    {shown}\n    " + " " * min(max(column - 1, 0), len(shown)) + "^"
    return text


def _public_http(url: str) -> str:
    _, ip = resolve_and_validate_public_ip(url)
    return ip


class UrllibWebClient:
    """Чтение страниц по HTTP(S) через network_gate + pinned-IP без редиректного SSRF."""

    def __init__(self, search_url: str | None = None, timeout: float = 20.0, *, gate: NetworkGate | None = None) -> None:
        self._search_url, self._timeout = search_url, timeout
        self._gate = gate

    def fetch(self, url: str) -> str:
        raw, _ = fetch_pinned_public_bytes(url, timeout=self._timeout, max_bytes=FETCH_BYTES, gate=self._gate)
        return raw.decode("utf-8", errors="replace")

    def search(self, query: str, limit: int) -> str:
        if not self._search_url:
            raise ToolError("поиск не настроен: задайте [web].search_url")
        url = self._search_url + ("&" if "?" in self._search_url else "?") + urllib.parse.urlencode({"q": query, "format": "json"})
        text = self.fetch(url)
        try:
            items = json.loads(text).get("results", [])[:limit]
        except (ValueError, AttributeError) as exc:
            raise ToolError("поиск ответил не по форме") from exc
        return "\n".join(f"{i.get('title', '')} — {i.get('url', '')}\n{i.get('content', '')}" for i in items if isinstance(i, dict))


class PlaywrightBrowser:
    """Браузер через Playwright с service_workers='block' и route-проверкой N5."""

    def __init__(self, *, gate: NetworkGate | None = None) -> None:
        try:
            from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ToolError("браузер недоступен: не установлен playwright") from exc
        self._gate = gate
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(
            args=["--disable-webrtc", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]
        )
        self._context = self._browser.new_context(service_workers="block")
        self._context.route("**/*", self._route_guard)
        self._page = self._context.new_page()

    def _route_guard(self, route: object) -> None:
        req = getattr(route, "request", None)
        url = str(getattr(req, "url", ""))
        parts = urllib.parse.urlsplit(url)
        if parts.scheme in ("ws", "wss"):
            try:
                resolve_and_validate_public_ip(url.replace("ws://", "http://", 1).replace("wss://", "https://", 1))
            except NetworkDeniedError:
                route.abort()  # type: ignore[attr-defined]
                return
        if parts.scheme in ("http", "https"):
            try:
                if self._gate is not None:
                    self._gate.authorize(url, action="browser_open")
                else:
                    resolve_and_validate_public_ip(url)
            except NetworkDeniedError:
                route.abort()  # type: ignore[attr-defined]
                return
        route.continue_()  # type: ignore[attr-defined]

    def open(self, url: str) -> str:
        if self._gate is not None:
            self._gate.authorize(url, action="browser_open")
        else:
            _public_http(url)
        self._page.goto(url, timeout=30000)
        return self._page.inner_text("body")

    def click(self, selector: str) -> str:
        self._page.click(selector, timeout=10000)
        return "клик выполнен"

    def type(self, selector: str, text: str) -> str:
        self._page.fill(selector, text, timeout=10000)
        return "текст введён"

    def screenshot(self) -> bytes:
        return self._page.screenshot()


class LazyBrowser:
    """Браузер поднимается при первом использовании: задачам без браузера Playwright не нужен."""

    def __init__(self, *, gate: NetworkGate | None = None) -> None:
        self._real: PlaywrightBrowser | None = None
        self._gate = gate

    def _get(self) -> PlaywrightBrowser:
        if self._real is None:
            self._real = PlaywrightBrowser(gate=self._gate)
        return self._real

    def open(self, url: str) -> str:
        return self._get().open(url)

    def click(self, selector: str) -> str:
        return self._get().click(selector)

    def type(self, selector: str, text: str) -> str:
        return self._get().type(selector, text)

    def screenshot(self) -> bytes:
        return self._get().screenshot()


def _snapshot_active_workers(children: Any) -> list[dict[str, Any]]:
    """Best-effort non-blocking snapshot of active child workers for progress events."""
    if children is None:
        return []
    provider = getattr(children, "active_workers", None)
    if callable(provider):
        try:
            items = provider()
            if isinstance(items, list):
                return [dict(item) if isinstance(item, dict) else {"worker_id": str(item)} for item in items]
        except Exception:  # noqa: BLE001 — progress snapshot must never fail wait_children
            return []
    workers: list[dict[str, Any]] = []
    lock = getattr(children, "_lock", None)
    try:
        if lock is not None:
            acquired = lock.acquire(blocking=False)
            if not acquired:
                return [{"worker_id": "unknown", "liveness": WorkerLiveness().as_dict()}]
        else:
            acquired = False
        try:
            live_ids = sorted(getattr(children, "_live", ()) or ())
            bg_threads = getattr(children, "_background_threads", None) or {}
            seen: set[str] = set()
            for cid in live_ids:
                seen.add(cid)
                thread = bg_threads.get(cid)
                alive = thread.is_alive() if thread is not None else None
                liveness = WorkerLiveness(
                    session="active" if alive is True else "not_verified",
                    activity="running" if alive is True else "not_verified",
                    resumability="not_verified",
                )
                workers.append({"worker_id": cid, "liveness": liveness.as_dict()})
            for cid, thread in sorted(bg_threads.items()):
                if cid in seen:
                    continue
                if thread is not None and thread.is_alive():
                    liveness = WorkerLiveness(
                        session="active",
                        activity="running",
                        resumability="not_verified",
                    )
                    workers.append({"worker_id": cid, "liveness": liveness.as_dict()})
        finally:
            if lock is not None and acquired:
                lock.release()
    except Exception:  # noqa: BLE001 — progress snapshot must never fail wait_children
        return []
    return workers


class _WaitProgressNotifier:
    """Periodic non-blocking progress emitter during long `wait_children` calls."""

    def __init__(
        self,
        callback: Callable[[dict[str, Any]], None],
        *,
        interval_s: float,
        children: Any,
        child_id: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._callback = callback
        self._interval_s = max(0.01, float(interval_s))
        self._children = children
        self._child_id = child_id
        self._clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        started = self._clock()

        def _loop() -> None:
            while not self._stop.wait(self._interval_s):
                active = _snapshot_active_workers(self._children)
                event = {
                    "type": "wait_children_progress",
                    "elapsed_s": round(max(0.0, self._clock() - started), 3),
                    "child_id": self._child_id,
                    "active_workers": active,
                    "active_count": len(active),
                }
                try:
                    self._callback(event)
                except Exception:  # noqa: BLE001 — progress callback error must not break wait
                    pass

        self._thread = threading.Thread(target=_loop, name="sqwidix-wait-progress", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)


class LocalPort(ToolPort):
    def __init__(
        self, workspace: Path, session: Session | None = None, *, browser: BrowserDriver | None = None,
        web: WebClient | None = None, children: ChildManager | None = None, protected: tuple[Path, ...] = (),
        read_tracker: ReadTracker | None = None, agent_id: str = "default", context_epoch: int = 0,
        vision: bool = False, skill_roots: tuple[Path, ...] = (),
        background_tasks: BackgroundTasks | None = None,
        auto_background_timeout_ms: int = DEFAULT_AUTO_BACKGROUND_TIMEOUT_MS,
        wait_progress_callback: Callable[[dict[str, Any]], None] | None = None,
        wait_progress_interval_s: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
        file_claims: FileClaimStore | None = None,
        worker_id: str | None = None,
        tab_id: str | None = None,
    ) -> None:
        self._file_claims = file_claims
        self._worker_id = worker_id or agent_id
        self._tab_id = tab_id or self._worker_id
        self._ws = Path(workspace).resolve()
        self._session, self._browser, self._web, self._children = session, browser, web, children
        self._protected = tuple(p.resolve() for p in protected)
        # S139-17: read-only roots of installed skills; skill_view names the base directory,
        # and read resolves it here instead of rejecting the path as "outside the workspace".
        self._skill_roots = tuple(Path(os.path.realpath(p)) for p in skill_roots if Path(p).is_dir())
        self._read_tracker = read_tracker
        self._agent_id = agent_id
        self._context_epoch = context_epoch
        # S139-04: маршрут с явным [model] vision = true принимает изображения в контекст.
        self._vision = vision
        self.images = ImageRegistry()
        self._clock = clock
        self._auto_background_timeout_ms = validate_auto_background_timeout_ms(auto_background_timeout_ms)
        self._background_tasks = background_tasks
        self._wait_progress_callback = wait_progress_callback
        self._wait_progress_interval_s = max(0.0, float(wait_progress_interval_s))

    def claim_warning(self, path: str) -> str:
        """Local edit coordination is advisory; warnings do not prevent edits."""
        if self._file_claims is None:
            return ""
        rel = self.write_path(path)
        claim = self._file_claims.check(self._ws / rel, self._worker_id, self._tab_id)
        return f"File claim: {rel} is being edited by {claim.worker_id}." if claim else ""

    def begin_claimed_write(self, path: str) -> bool:
        if self._file_claims is None:
            return False
        rel = self.write_path(path)
        self._file_claims.begin_step(self._worker_id, self._tab_id, self._ws)
        try:
            self._file_claims.claim(self._ws / rel, self._worker_id, self._tab_id)
        except (OSError, ValueError):
            self._file_claims.end_step(self._worker_id)
            raise
        return True

    def end_claimed_write(self) -> None:
        if self._file_claims is not None:
            self._file_claims.end_step(self._worker_id)

    def guard_git(self, argv: list[str]) -> None:
        """Check an already-parsed argv at a local Git execution boundary."""
        if self._file_claims is not None:
            decision = check_git_command(self._file_claims, argv, self._ws, self._worker_id)
            if not decision.allowed:
                raise ToolError(decision.reason)

    @staticmethod
    def with_shell_hints(command: str, observation: str, *, stderr: str = "", exit_code: int = 0) -> str:
        hints = shell_observation_hints(command, stderr, exit_code)
        return "\n".join((observation, *hints))

    @property
    def auto_background_timeout_ms(self) -> int:
        return self._auto_background_timeout_ms

    @auto_background_timeout_ms.setter
    def auto_background_timeout_ms(self, value: int) -> None:
        self._auto_background_timeout_ms = validate_auto_background_timeout_ms(value)
        if self._background_tasks is not None:
            self._background_tasks.auto_background_timeout_ms = self._auto_background_timeout_ms

    @property
    def background_tasks(self) -> BackgroundTasks:
        if self._background_tasks is None:
            self._background_tasks = BackgroundTasks(
                clock=self._clock,
                auto_background_timeout_ms=self._auto_background_timeout_ms,
            )
        return self._background_tasks

    def call_with_auto_background(
        self,
        action: str,
        params: dict[str, Any],
        invoke: Callable[[], str],
        *,
        timeout_ms: int | None = None,
    ) -> AutoBackgroundResult:
        """H08-S06-04: run `invoke` with auto-backgrounding; never auto-backgrounds `wait_children`."""
        effective_ms = self._auto_background_timeout_ms if timeout_ms is None else timeout_ms
        return self.background_tasks.run_with_auto_background(action, params, invoke, timeout_ms=effective_ms)

    def _check_raw_input(self, path: str) -> str:
        if not isinstance(path, str) or not path:
            raise ToolError("недопустимый пустой путь")
        for ch in path:
            if ord(ch) < 0x20:
                raise ToolError("путь содержит недопустимый управляющий символ")
        norm = unicodedata.normalize("NFKC", path)
        check_colon = norm[2:] if (len(norm) >= 2 and norm[0].isalpha() and norm[1] == ":") else norm
        if ":" in check_colon:
            raise ToolError("путь содержит недопустимый символ ':'")
        return norm

    def _to_rel_and_root(self, path: str, *, allow_artifacts: bool,
                         allow_skills: bool = False) -> tuple[Path, str]:
        """Compute `(root_dir, rel_path)` using lexical path normalization BEFORE opening symlinks."""
        norm = self._check_raw_input(path).replace("\\", "/")
        p = Path(norm)
        if not p.is_absolute():
            parts = [part for part in p.parts if part != "."]
            if not parts or any(part == ".." for part in parts):
                # Check if lexical join goes outside workspace
                cand = Path(os.path.normpath(self._ws / p))
                if cand != self._ws and self._ws not in cand.parents:
                    raise ToolError("путь вне рабочей папки")
                rel = cand.relative_to(self._ws).as_posix()
                return self._ws, rel
            return self._ws, "/".join(parts)

        cand = Path(os.path.normpath(p))
        if allow_artifacts and self._session is not None:
            art_root = self._session.artifacts.resolve()
            if cand == art_root or art_root in cand.parents:
                return art_root, cand.relative_to(art_root).as_posix()
        if cand == self._ws or self._ws in cand.parents:
            return self._ws, cand.relative_to(self._ws).as_posix()
        if allow_skills:
            for skill_root in self._skill_roots:
                if cand == skill_root or skill_root in cand.parents:
                    return skill_root, cand.relative_to(skill_root).as_posix()
        # Allow checking protected paths specifically to return the expected protected-dir message
        for prot in self._protected:
            if cand == prot or prot in cand.parents:
                raise ToolError("служебный каталог сессии недоступен")
        raise ToolError("путь вне рабочей папки")

    def _budget(self, label: str, text: str) -> str:
        """Большой вывод — в артефакт; в контекст хвост и ссылка."""
        if len(text) <= OUTPUT_LIMIT:
            return text
        if self._session is None:
            return f"[вывод усечён, {len(text)} символов]\n…{text[-TAIL_CHARS:]}"
        art = self._session.save_artifact(label, text)
        return f"[вывод {len(text)} символов вынесен в артефакт: {art}]\n…{text[-TAIL_CHARS:]}"

    def _is_protected(self, target: Path) -> bool:
        return any(target == p or p in target.parents for p in self._protected)

    def read(self, path: str, offset: int = 0, limit: int | None = None, *,
             start_line: int | None = None, end_line: int | None = None) -> str:
        by_line = start_line is not None or end_line is not None
        if by_line:
            if offset != 0 or limit is not None:
                raise ToolError("параметры строк нельзя совмещать с offset/limit")
            for bound in (start_line, end_line):
                if bound is not None and (type(bound) is not int or bound < 1):
                    raise ToolError("номер строки должен быть целым числом от 1")
            if end_line is not None and end_line < (start_line or 1):
                raise ToolError("end_line меньше start_line")
        root_dir, rel = self._to_rel_and_root(path, allow_artifacts=True, allow_skills=True)
        in_artifacts = self._session is not None and root_dir == self._session.artifacts.resolve()
        in_skills = not in_artifacts and root_dir != self._ws
        if not in_artifacts:
            # Check protected against the actual root (workspace, skill or artifact dir)
            cand = Path(os.path.normpath(root_dir / rel))
            if self._is_protected(cand):
                raise ToolError("служебный каталог сессии недоступен")
            if is_secret_read_denied(rel):
                raise ToolError("файл с секретами читать нельзя")
            if in_skills and is_vcs_or_config_path(rel):
                raise ToolError("служебный путь навыка недоступен")

        raw_bytes, _, _ = safe_open_read_bytes(root_dir, rel, max_bytes=10 * 1024 * 1024)
        image = sniff_image(raw_bytes)
        if image is not None:
            # S139-04: изображение — не текст; offset/limit/строки к нему неприменимы.
            if by_line or offset != 0 or limit is not None:
                raise ToolError("параметры offset/limit/строк неприменимы к изображению")
            return self._read_image(root_dir, rel, raw_bytes, image)
        text = _redact_file(raw_bytes.decode("utf-8", errors="replace"))
        if by_line:
            start, end = (start_line or 1) - 1, end_line
            lines = text.splitlines(keepends=True)
            chunk = "".join(lines[start:end])
            size = len(lines)
        else:
            start = max(offset, 0)
            end = None if limit is None else start + limit
            chunk = text[start:end]
            size = len(text)
        if self._read_tracker is not None and not in_artifacts:
            full_read = start == 0 and (end is None or end >= size) and len(text) <= OUTPUT_LIMIT
            cached, digest = self._read_tracker.check_or_record_slice(
                root_dir / rel,
                text,
                chunk,
                offset=start,
                limit=None if end is None else end - start,
                unit="lines" if by_line else "chars",
                raw_bytes=raw_bytes,
                agent_id=self._agent_id,
                context_epoch=self._context_epoch,
                full_read=full_read,
            )
            if cached:
                return (
                    f"[read cache hit: {path} ({'lines' if by_line else 'chars'} {start}:{end}) "
                    f"не изменился (sha256={digest[:12]}, {len(chunk)} символов), уже в контексте]"
                )
        return untrusted(f"skill:{rel}" if in_skills else f"file:{rel}", self._budget("read", chunk))

    def _read_image(self, root_dir: Path, rel: str, raw: bytes, info: ImageInfo) -> str:
        """S139-04: изображение в контекст — только при явном vision и в пределах механики.

        Байты не попадают в текст наблюдения: registry отдаёт их модели отдельной image-частью
        (loop.py собирает копию запроса); журнал/чекпоинт видят только метку.
        """
        if not self._vision:
            return image_observation(
                rel, info,
                reason="маршрут модели без vision — включите явный opt-in [model] vision = true",
            )
        if not within_limits(info):
            return image_observation(
                rel, info,
                reason=(
                    f"файл {human_size(info.size)} или размеры {info.width}x{info.height} "
                    f"выходят за механический предел ({human_size(MAX_IMAGE_BYTES)} и лимит пикселей)"
                ),
            )
        token = self.images.record(root_dir, rel, raw, info)
        return image_observation(rel, info, token=token)

    def write_path(self, path: str) -> str:
        root, rel = self._to_rel_and_root(path, allow_artifacts=False)
        if self._is_protected(root / rel):
            raise ToolError("служебный каталог сессии недоступен для записи")
        assert_write_path_allowed(rel)
        return rel

    def write(self, path: str, content: str) -> str:
        return self._write(path, content, None, False)

    def write_checked(self, path: str, content: str, expected_digest: str | None) -> str:
        return self._write(path, content, expected_digest, expected_digest is None)

    def write_journaled(self, path: str, content: str, transaction: WriteTransaction, *,
                        check_expected: bool = False, expected: str | None = None) -> str:
        return self._write(path, content, expected, check_expected and expected is None, transaction)

    def _write(self, path: str, content: str, expected: str | None, expect_missing: bool,
               transaction: WriteTransaction | None = None) -> str:
        rel = self.write_path(path)
        root_dir = self._ws
        if not isinstance(content, str):
            raise ToolError("write content must be text")
        receipt = atomic_write_bytes(
            root_dir / rel,
            content.encode("utf-8"),
            workspace=root_dir,
            expected_base_sha256=expected,
            expect_missing=expect_missing,
            create_parents=True,
            transaction=transaction,
        )
        if self._read_tracker is not None:
            self._read_tracker.invalidate(
                self._ws / rel,
                agent_id=self._agent_id,
                context_epoch=self._context_epoch,
                new_digest=receipt.result_sha256,
            )
        # S136-09: синтаксис `.py` проверяется после записи и возвращается в наблюдение; запись не блокируется.
        note = python_syntax_note(rel, content.encode("utf-8"))
        return f"записано {len(content)} символов в {path}" + (f"\n{note}" if note else "")

    def _search_base(self, path: str) -> Path:
        norm = self._check_raw_input(path).replace("\\", "/")
        if norm in ("", "."):
            base = self._ws
            rel_base = ""
        else:
            root_dir, rel_base = self._to_rel_and_root(path, allow_artifacts=False)
            base = root_dir / rel_base
        try:
            st = os.lstat(base)
        except OSError as exc:
            raise ToolError(f"нет каталога {path}") from exc
        if stat.S_ISLNK(st.st_mode) or base.resolve() != base:
            raise ToolError(f"недопустимый путь поиска: {path}")
        if self._is_protected(base.resolve()):
            raise ToolError("служебный каталог сессии недоступен")
        if rel_base and (is_secret_read_denied(rel_base) or is_vcs_or_config_path(rel_base)):
            raise ToolError("каталог с секретами недоступен")

        return base

    def _search_candidates(self, base: Path) -> Iterator[Path]:
        ws_dev = os.lstat(self._ws).st_dev
        if not base.is_dir():
            yield base
            return
        for root, dirs, files in os.walk(base, followlinks=False):
            cur = Path(root)
            kept_dirs: list[str] = []
            for d in sorted(dirs):
                if d.startswith(".") or d == ".harness":
                    continue
                dp = cur / d
                try:
                    dst = os.lstat(dp)
                except OSError:
                    continue
                if stat.S_ISLNK(dst.st_mode) or dst.st_dev != ws_dev:
                    continue
                if self._is_protected(dp.resolve()):
                    continue
                rel_d = dp.relative_to(self._ws).as_posix()
                if is_secret_read_denied(rel_d) or is_vcs_or_config_path(rel_d):
                    continue
                kept_dirs.append(d)
            dirs[:] = kept_dirs

            for name in sorted(files):
                fp = cur / name
                try:
                    fst = os.lstat(fp)
                except OSError:
                    continue
                if stat.S_ISLNK(fst.st_mode) or not stat.S_ISREG(fst.st_mode) or fst.st_dev != ws_dev or fst.st_nlink != 1:
                    continue
                rel_ws = fp.relative_to(self._ws).as_posix()
                if is_secret_read_denied(rel_ws) or is_vcs_or_config_path(rel_ws):
                    continue
                if not self._is_protected(fp):
                    yield fp

    def search_files(self, pattern: str, path: str = ".") -> str:
        base = self._search_base(path)
        if not base.is_dir():
            raise ToolError(f"нет каталога {path}")
        hits = []
        for file in self._search_candidates(base):
            if fnmatch.fnmatch(file.name, pattern):
                hits.append(file.relative_to(base).as_posix())
            if len(hits) >= 500:
                break
        body = redact("\n".join(sorted(hits)) or "ничего не найдено")
        return untrusted("search_files", self._budget("search", body))

    def grep(self, pattern: str, path: str = ".") -> str:
        if not isinstance(pattern, str) or not pattern or "\n" in pattern or "\r" in pattern:
            raise ToolError("нужна непустая подстрока в пределах одной строки")
        base = self._search_base(path)
        hits: list[str] = []
        scanned_bytes = 0
        for file in self._search_candidates(base):
            rel = file.relative_to(self._ws).as_posix()
            try:
                raw, _, _ = safe_open_read_bytes(self._ws, rel, max_bytes=1024 * 1024)
            except ToolError:
                continue
            scanned_bytes += len(raw)
            if b"\0" not in raw:
                text = _redact_file(raw.decode("utf-8", errors="replace"))
                for number, line in enumerate(text.splitlines(), 1):
                    pos = line.find(pattern)
                    if pos >= 0:
                        preview = line[max(0, pos - 120):pos + min(len(pattern), 300) + 120]
                        hits.append(f"{rel}:{number}:{preview}")
                    if len(hits) >= 100:
                        break
            if len(hits) >= 100 or scanned_bytes >= 32 * 1024 * 1024:
                hits.append("[достигнут предел поиска]")
                break
        body = redact("\n".join(hits) or "ничего не найдено")
        return untrusted("grep", self._budget("grep", body))

    def code_map(self, query: str = "", path: str = ".", top: int = 20) -> str:
        """S135-01: ranked read-only map of symbols and file references (PageRank)."""
        if not isinstance(query, str):
            raise ToolError("code_map: query должен быть строкой")
        if type(top) is not int or not 1 <= top <= MAX_MAP_TOP:
            raise ToolError(f"code_map: top должен быть целым 1..{MAX_MAP_TOP}")
        base = self._search_base(path)
        try:
            cmap = build_code_map(self._ws, base=base, query=query, top=top)
        except ValueError as exc:
            raise ToolError(f"code_map: {exc}") from None
        return untrusted("code_map", self._budget("code_map", cmap.render()))

    def edit(self, path: str, search: str = "", replace: str = "",
             blocks: list[dict[str, str]] | None = None, *,
             hashline_edits: list[dict[str, Any]] | None = None) -> str:
        """S135-02: apply SEARCH/REPLACE blocks atomically (no journal; the loop uses write_journaled)."""
        if hashline_edits is not None:
            if blocks is not None or search or replace:
                raise ToolError("edit: hashline and SEARCH/REPLACE modes are mutually exclusive")
            return self.edit_hashlines(path, hashline_edits)
        rel = self.write_path(path)
        block_params: dict[str, object] = {"search": search, "replace": replace}
        if blocks is not None:
            block_params["blocks"] = blocks
        try:
            block_list = normalize_edit_blocks(block_params)
        except EditProtocolError as exc:
            raise ToolError(str(exc)) from None
        raw, digest, _ = safe_open_read_bytes(self._ws, rel, max_bytes=10 * 1024 * 1024)
        if b"\0" in raw:
            raise ToolError("edit: бинарный файл не редактируется")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError("edit: файл не в UTF-8") from None
        try:
            new_text = apply_search_replace(text, block_list)
        except SearchReplaceError as exc:
            raise ToolError(format_edit_error(exc)) from None
        data = new_text.encode("utf-8")
        receipt = atomic_write_bytes(
            self._ws / rel,
            data,
            workspace=self._ws,
            expected_base_sha256=digest,
            create_parents=False,
        )
        if self._read_tracker is not None:
            self._read_tracker.invalidate(
                self._ws / rel,
                agent_id=self._agent_id,
                context_epoch=self._context_epoch,
                new_digest=receipt.result_sha256,
            )
        note = python_syntax_note(rel, data)
        return (f"edit: применено блоков {len(block_list)} в {rel} "
                f"({len(text)} -> {len(new_text)} символов)"
                + (f"\n{note}" if note else ""))

    def read_hashlines(
        self,
        path: str,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        """H08-S05-05: read a text file formatted with deterministic `L<num>:<hash>| <line>` anchors."""
        for bound in (start_line, end_line):
            if bound is not None and (type(bound) is not int or bound < 1):
                raise ToolError("номер строки должен быть целым числом от 1")
        if end_line is not None and end_line < (start_line or 1):
            raise ToolError("end_line меньше start_line")
        root_dir, rel = self._to_rel_and_root(path, allow_artifacts=True, allow_skills=True)
        in_artifacts = self._session is not None and root_dir == self._session.artifacts.resolve()
        in_skills = not in_artifacts and root_dir != self._ws
        if not in_artifacts:
            cand = Path(os.path.normpath(root_dir / rel))
            if self._is_protected(cand):
                raise ToolError("служебный каталог сессии недоступен")
            if is_secret_read_denied(rel):
                raise ToolError("файл с секретами читать нельзя")
            if in_skills and is_vcs_or_config_path(rel):
                raise ToolError("служебный путь навыка недоступен")
        raw_bytes, _, _ = safe_open_read_bytes(root_dir, rel, max_bytes=10 * 1024 * 1024)
        if b"\0" in raw_bytes:
            raise ToolError("read_hashlines: бинарный файл не поддерживается")
        text = _redact_file(raw_bytes.decode("utf-8", errors="replace"))
        start = (start_line or 1) - 1
        lines = text.splitlines(keepends=True)
        chunk = "".join(lines[start:end_line])
        formatted = format_hashlines(chunk, start_line=start_line or 1)
        return untrusted(f"skill:{rel}" if in_skills else f"file:{rel}", self._budget("read", formatted))

    def edit_hashlines(self, path: str, edits: list[dict[str, Any]]) -> str:
        """H08-S05-05: apply hashline edits atomically with strict hash-mismatch refusal."""
        rel = self.write_path(path)
        raw, digest, _ = safe_open_read_bytes(self._ws, rel, max_bytes=10 * 1024 * 1024)
        if b"\0" in raw:
            raise ToolError("edit_hashlines: бинарный файл не редактируется")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError("edit_hashlines: файл не в UTF-8") from None
        try:
            new_text = apply_hashline_edits(text, edits)
        except (EditProtocolError, HashlineMismatchError, SearchReplaceError) as exc:
            raise ToolError(str(exc)) from None
        data = new_text.encode("utf-8")
        receipt = atomic_write_bytes(
            self._ws / rel,
            data,
            workspace=self._ws,
            expected_base_sha256=digest,
            create_parents=False,
        )
        if self._read_tracker is not None:
            self._read_tracker.invalidate(
                self._ws / rel,
                agent_id=self._agent_id,
                context_epoch=self._context_epoch,
                new_digest=receipt.result_sha256,
            )
        note = python_syntax_note(rel, data)
        return (
            f"edit_hashlines: применено правок {len(edits)} в {rel} "
            f"({len(text)} -> {len(new_text)} символов)"
            + (f"\n{note}" if note else "")
        )

    # --- браузер ---
    def _driver(self) -> BrowserDriver:
        if self._browser is None:
            raise ToolError("браузер не подключён")
        return self._browser

    def browser_open(self, url: str) -> str:
        return untrusted(url, self._budget("page", self._driver().open(url)))

    def browser_click(self, selector: str, label: str = "") -> str:
        return untrusted("browser", self._budget("click", self._driver().click(selector)))

    def browser_type(self, selector: str, text: str) -> str:
        return untrusted("browser", self._budget("type", self._driver().type(selector, text)))

    def browser_screenshot(self) -> str:
        if self._session is None:
            raise ToolError("нет каталога артефактов для скриншота")
        data = self._driver().screenshot()
        path = self._session.save_artifact("screenshot", data, suffix=".png")
        # T-36 по умолчанию: скриншот живёт в артефактах; при vision его можно осознанно перечитать.
        hint = " (vision включён: read с этим путём приложит изображение к контексту)" if self._vision else ""
        return f"скриншот сохранён: {path}{hint}"

    # --- сеть ---
    def _client(self) -> WebClient:
        if self._web is None:
            raise ToolError("сеть не подключена")
        return self._web

    def web_search(self, query: str, limit: int = 5) -> str:
        return untrusted("web_search", self._budget("search", self._client().search(query, limit)))

    def web_fetch(self, url: str) -> str:
        return untrusted(url, self._budget("fetch", self._client().fetch(url)))

    # --- порождение ---
    def spawn(self, role: str, goal: str, *, limits: dict[str, int | float] | None = None,
              model: str | None = None, worktree: bool = False,
              background: bool = False, task_id: str | None = None,
              target: str = "local", isolation: str = "shared",
              brief: dict[str, Any] | None = None, isolation_note: str | None = None,
              parent_conversation_id: str | None = None) -> str:
        if self._children is None:
            raise ToolError("порождение недоступно")
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise ToolError("model должен быть непустой строкой")
        if not isinstance(worktree, bool):
            raise ToolError("worktree должен быть булевым значением")
        if not isinstance(background, bool):
            raise ToolError("background должен быть булевым значением")
        if task_id is not None and (not isinstance(task_id, str) or not task_id.strip()):
            raise ToolError("task_id должен быть непустой строкой")
        if target not in {"local", "cloud"}:
            raise ToolError("target должен быть local или cloud")
        if isolation not in {"shared", "worktree"}:
            raise ToolError("isolation должен быть shared или worktree")
        if brief is not None and not isinstance(brief, dict):
            raise ToolError("brief должен быть объектом")
        if isolation_note is not None and (not isinstance(isolation_note, str) or not isolation_note.strip()):
            raise ToolError("isolation_note должен быть непустой строкой")
        if parent_conversation_id is not None and (
                not isinstance(parent_conversation_id, str) or not parent_conversation_id.strip()):
            raise ToolError("parent_conversation_id должен быть непустой строкой")
        parsed = None
        if limits is not None:
            try:
                parsed = parse_physical_limits(limits)
            except ValueError as exc:
                raise ToolError(str(exc)) from None
        kwargs: dict[str, Any] = {}
        if parsed is not None:
            kwargs["limits"] = parsed
        if model is not None:
            kwargs["model"] = model.strip()
        if worktree:
            kwargs["worktree"] = True
        if background:
            kwargs["background"] = True
        if task_id is not None:
            kwargs["task_id"] = task_id.strip()
        if target != "local":
            kwargs["target"] = target
        if isolation != "shared":
            kwargs["isolation"] = isolation
        if brief is not None:
            kwargs["brief"] = brief
        if isolation_note is not None:
            kwargs["isolation_note"] = isolation_note.strip()
        if parent_conversation_id is not None:
            kwargs["parent_conversation_id"] = parent_conversation_id.strip()
        return self._children.spawn(role, goal, **kwargs)

    def wait_children(self, child_id: str | None = None) -> str:
        return self.wait_children_with_progress(child_id)

    def wait_children_with_progress(
        self,
        child_id: str | None = None,
        *,
        progress_callback: Callable[[dict[str, Any]], None] | None = None,
        progress_interval_s: float | None = None,
    ) -> str:
        if self._children is None:
            raise ToolError("порождение недоступно")
        normalized_id: str | None = None
        if child_id is not None:
            if not isinstance(child_id, str) or not child_id.strip():
                raise ToolError("child_id должен быть непустой строкой")
            normalized_id = child_id.strip()
        cb = progress_callback if progress_callback is not None else self._wait_progress_callback
        interval = (
            max(0.0, float(progress_interval_s))
            if progress_interval_s is not None
            else (self._wait_progress_interval_s if self._wait_progress_interval_s > 0 else (1.0 if progress_callback is not None else 0.0))
        )
        notifier: _WaitProgressNotifier | None = None
        if cb is not None and interval > 0:
            notifier = _WaitProgressNotifier(
                cb,
                interval_s=interval,
                children=self._children,
                child_id=normalized_id,
                clock=self._clock,
            )
            notifier.start()
        try:
            if normalized_id is not None:
                return self._children.wait_child(normalized_id)
            return self._children.wait_children()
        finally:
            if notifier is not None:
                notifier.stop()


class AutoBackgroundToolPort(ToolPort):
    """H08-S06-04: ToolPort wrapper that auto-backgrounds slow tool calls past `auto_background_timeout_ms`.

    When a call exceeds `auto_background_timeout_ms` (> 0), the running operation is NOT cancelled;
    it continues as a tracked task in `background_tasks`, and this port returns a structured JSON
    payload containing `task_id` and `backgrounded: true`. `wait_children` is NEVER auto-backgrounded.
    """

    def __init__(
        self,
        inner: ToolPort,
        *,
        background_tasks: BackgroundTasks | None = None,
        auto_background_timeout_ms: int = DEFAULT_AUTO_BACKGROUND_TIMEOUT_MS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._inner = inner
        self._timeout_ms = validate_auto_background_timeout_ms(auto_background_timeout_ms)
        self.background_tasks = (
            background_tasks
            if background_tasks is not None
            else BackgroundTasks(clock=clock, auto_background_timeout_ms=self._timeout_ms)
        )

    @property
    def auto_background_timeout_ms(self) -> int:
        return self._timeout_ms

    @auto_background_timeout_ms.setter
    def auto_background_timeout_ms(self, value: int) -> None:
        self._timeout_ms = validate_auto_background_timeout_ms(value)
        self.background_tasks.auto_background_timeout_ms = self._timeout_ms

    def execute_structured(self, name: str, params: dict[str, Any]) -> AutoBackgroundResult:
        def _invoke() -> str:
            method = getattr(self._inner, name, None)
            if method is None:
                raise ToolError(f"действие {name} недоступно порту")
            return method(**params)

        return self.background_tasks.run_with_auto_background(
            name,
            params,
            _invoke,
            timeout_ms=self._timeout_ms,
        )

    def _run(self, name: str, **kwargs: Any) -> str:
        params = {key: value for key, value in kwargs.items() if value is not None}
        res = self.execute_structured(name, params)
        return format_auto_background_response(res)

    def read(self, path: str, offset: int = 0, limit: int | None = None, *,
             start_line: int | None = None, end_line: int | None = None) -> str:
        return self._run("read", path=path, offset=offset, limit=limit,
                         start_line=start_line, end_line=end_line)

    def write(self, path: str, content: str) -> str:
        return self._run("write", path=path, content=content)

    def search_files(self, pattern: str, path: str = ".") -> str:
        return self._run("search_files", pattern=pattern, path=path)

    def grep(self, pattern: str, path: str = ".") -> str:
        return self._run("grep", pattern=pattern, path=path)

    def search_text(self, pattern: str, path: str = ".") -> str:
        return self._run("search_text", pattern=pattern, path=path)

    def code_map(self, query: str = "", path: str = ".", top: int = 20) -> str:
        return self._run("code_map", query=query, path=path, top=top)

    def edit(self, path: str, search: str = "", replace: str = "",
             blocks: list[dict[str, str]] | None = None) -> str:
        kwargs: dict[str, Any] = {"path": path}
        if blocks is None:
            kwargs.update(search=search, replace=replace)
        else:
            kwargs["blocks"] = blocks
        return self._run("edit", **kwargs)

    def browser_open(self, url: str) -> str:
        return self._run("browser_open", url=url)

    def browser_click(self, selector: str, label: str = "") -> str:
        return self._run("browser_click", selector=selector, label=label)

    def browser_type(self, selector: str, text: str) -> str:
        return self._run("browser_type", selector=selector, text=text)

    def browser_screenshot(self) -> str:
        return self._run("browser_screenshot")

    def web_search(self, query: str, limit: int = 5) -> str:
        return self._run("web_search", query=query, limit=limit)

    def web_fetch(self, url: str) -> str:
        return self._run("web_fetch", url=url)

    def spawn(self, role: str, goal: str, *, limits: dict[str, int | float] | None = None,
              model: str | None = None, worktree: bool = False,
              background: bool = False, task_id: str | None = None,
              target: str = "local", isolation: str = "shared",
              brief: dict[str, Any] | None = None, isolation_note: str | None = None,
              parent_conversation_id: str | None = None) -> str:
        return self._run("spawn", role=role, goal=goal, limits=limits, model=model,
                         worktree=worktree, background=background, task_id=task_id,
                         target=target, isolation=isolation, brief=brief,
                         isolation_note=isolation_note,
                         parent_conversation_id=parent_conversation_id)

    def wait_children(self, child_id: str | None = None) -> str:
        # Defense-in-depth: wait_children is NEVER auto-backgrounded.
        assert "wait_children" in AUTO_BACKGROUND_NEVER_ACTIONS
        if child_id is not None:
            return self._inner.wait_children(child_id=child_id)
        return self._inner.wait_children()


class PluginToolPort(ToolPort):
    """S133-06: порт с точками расширения вокруг вызова инструмента.

    Текстовый адаптер для самостоятельного порта. В цикле статус проверяется
    до исполнения и записи результата через prepare_tool_call.
    Каждый вызов проходит цепочку `PluginRegistry.wrap_tool_call`; плагин может
    изменить параметры (они заново проверяются таблицей действий), вернуть отказ
    или вызвать инструмент дальше. Внешний код здесь не исполняется.
    """

    def __init__(self, inner: ToolPort, *, plugins: PluginRegistry | None = None) -> None:
        self._inner = inner
        self.plugins = plugins or PluginRegistry.builtin()

    def _run(self, name: str, **kwargs: Any) -> str:
        params = {key: value for key, value in kwargs.items() if value is not None}
        return self.plugins.wrap_tool_call(name, params, self._call).observation

    def _call(self, name: str, params: dict[str, Any]) -> str:
        try:
            action = validate(name, dict(params))
        except ProtocolError as exc:
            raise ToolError(f"плагин изменил параметры действия: {exc}") from None
        method = getattr(self._inner, action.type, None)
        if method is None:
            raise ToolError(f"действие {name} недоступно порту")
        return method(**action.params)

    def read(self, path: str, offset: int = 0, limit: int | None = None, *,
             start_line: int | None = None, end_line: int | None = None) -> str:
        return self._run("read", path=path, offset=offset, limit=limit,
                         start_line=start_line, end_line=end_line)

    def write(self, path: str, content: str) -> str:
        return self._run("write", path=path, content=content)

    def search_files(self, pattern: str, path: str = ".") -> str:
        return self._run("search_files", pattern=pattern, path=path)

    def grep(self, pattern: str, path: str = ".") -> str:
        return self._run("grep", pattern=pattern, path=path)

    def search_text(self, pattern: str, path: str = ".") -> str:
        return self._run("search_text", pattern=pattern, path=path)

    def code_map(self, query: str = "", path: str = ".", top: int = 20) -> str:
        return self._run("code_map", query=query, path=path, top=top)

    def edit(self, path: str, search: str = "", replace: str = "",
             blocks: list[dict[str, str]] | None = None) -> str:
        kwargs: dict[str, Any] = {"path": path}
        if blocks is None:
            kwargs.update(search=search, replace=replace)
        else:
            kwargs["blocks"] = blocks
        return self._run("edit", **kwargs)

    def browser_open(self, url: str) -> str:
        return self._run("browser_open", url=url)

    def browser_click(self, selector: str, label: str = "") -> str:
        return self._run("browser_click", selector=selector, label=label)

    def browser_type(self, selector: str, text: str) -> str:
        return self._run("browser_type", selector=selector, text=text)

    def browser_screenshot(self) -> str:
        return self._run("browser_screenshot")

    def web_search(self, query: str, limit: int = 5) -> str:
        return self._run("web_search", query=query, limit=limit)

    def web_fetch(self, url: str) -> str:
        return self._run("web_fetch", url=url)

    def spawn(self, role: str, goal: str, *, limits: dict[str, int | float] | None = None,
              model: str | None = None, worktree: bool = False,
              background: bool = False, task_id: str | None = None,
              target: str = "local", isolation: str = "shared",
              brief: dict[str, Any] | None = None, isolation_note: str | None = None,
              parent_conversation_id: str | None = None) -> str:
        return self._run("spawn", role=role, goal=goal, limits=limits, model=model,
                         worktree=worktree, background=background, task_id=task_id,
                         target=target, isolation=isolation, brief=brief,
                         isolation_note=isolation_note,
                         parent_conversation_id=parent_conversation_id)

    def wait_children(self, child_id: str | None = None) -> str:
        return self._run("wait_children", child_id=child_id)


def canonical_write_path(workspace: Path, path: str, *, protected: tuple[Path, ...] = ()) -> str:
    return LocalPort(workspace, protected=protected).write_path(path)


def workspace_file_sha256(workspace: Path, rel: str) -> str | None:
    # Use the same containment policy as the write; do not hash via a raw Path.read_bytes().
    assert_write_path_allowed(rel)
    try:
        _, digest, _ = safe_open_read_bytes(workspace, rel)
    except ToolError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return None
        raise
    return digest


@dataclass(frozen=True)
class WorkspaceCapabilities:
    network_gate: NetworkGate
    web: WebClient | None
    project_memory: ProjectMemoryStore | None
    skills_index: SkillsProgressiveIndex | None
    project_commands: dict[str, ProjectCommand]


def workspace_capabilities(
    cfg: Config, *, network_mode: str = "denied", ask_network: Callable[[str, str, str], str] | None = None,
    registry: SubagentRegistry | None = None, trusted_commands: dict[str, str] | None = None,
    diagnostic: Callable[[str], None] | None = None,
) -> WorkspaceCapabilities:
    """Shared sidecar/CLI construction; network and project command execution default to denied."""
    from .commands import load_project_commands
    from .cycle import folder_token_for
    from .project_memory import ProjectMemoryStore
    from .skills_progressive import SkillsProgressiveIndex
    from .subagent_registry import default_registry

    workspace = Path(cfg.workspace.root).resolve()
    state = Path(cfg.session.dir).resolve()
    folder = folder_token_for(workspace)
    storage = state / "project-memory" / folder.partition(":")[2]
    gate = NetworkGate(app_data_dir=state, folder_token=folder, enabled=network_mode == "gate", ask_fn=ask_network)
    web = UrllibWebClient(cfg.web.search_url, gate=gate) if network_mode == "gate" else None
    mem = skills = None
    commands: dict[str, ProjectCommand] = {}
    def warn(name: str) -> None:
        if diagnostic is not None:
            diagnostic(f"workspace capability unavailable: {name}")
    if not any(p.is_symlink() for p in (storage.parent, storage, storage / "facts.json")):
        try:
            mem = ProjectMemoryStore(workspace, storage)
        except (OSError, ValueError, ToolError):
            warn("project_memory")
    marker = workspace / ".harness"
    project_skills = marker / "skills"
    roots = [project_skills] if not marker.is_symlink() and not project_skills.is_symlink() else []
    if cfg.skills.enabled and not Path(cfg.skills.root).is_symlink():
        roots.append(Path(cfg.skills.root))
    if roots:
        try:
            skills = SkillsProgressiveIndex(roots, workspace=workspace, max_index_bytes=cfg.skills.context_budget_tokens * 4)
        except (OSError, ValueError, ToolError):
            warn("skills_index")
    if trusted_commands and not marker.is_symlink():
        try:
            commands = load_project_commands(workspace, trusted_hashes=trusted_commands,
                                             registry=registry or default_registry(workspace))
        except (OSError, ValueError, ToolError):
            warn("project_commands")
    return WorkspaceCapabilities(gate, web, mem, skills, commands)
