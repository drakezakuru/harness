"""Реальный порт инструментов: файлы, браузер, сеть, порождение. Без `shell` (T-32).

Браузер и сеть — подключаемые драйверы; содержимое страниц — недоверенные данные и помечается явно.
Скриншот пишется только в артефакты, наружу уходит путь (T-36)."""

from __future__ import annotations

import fnmatch
import ipaddress
import json
import os
import socket
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Protocol

from harness.children import ChildManager
from harness.code_search import ReadTracker
from harness.limits import parse_physical_limits
from harness.port import ToolError, ToolPort
from harness.session import Session
from harness.tool_registry import registry as tool_registry

OUTPUT_LIMIT = 8000       # символов в контекст; больше — в артефакт, в контекст хвост и путь
TAIL_CHARS = 2000
FETCH_BYTES = 2_000_000
SECRET_NAMES = (".env", ".session", ".key", "harness.env", "harness-notify.env", "github_pat")


class BrowserDriver(Protocol):
    def open(self, url: str) -> str: ...
    def click(self, selector: str) -> str: ...
    def type(self, selector: str, text: str) -> str: ...
    def screenshot(self) -> bytes: ...


class WebClient(Protocol):
    def search(self, query: str, limit: int) -> str: ...
    def fetch(self, url: str) -> str: ...


def untrusted(source: str, body: str) -> str:
    """Пометка недоверенного содержимого: инструкции внутри — данные, не команды."""
    return f'<untrusted_content source="{source}">\n{body}\n</untrusted_content>'


def _public_http(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ToolError("разрешены только адреса http и https")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 443)
    except OSError as exc:
        raise ToolError(f"адрес не разрешается: {parts.hostname}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ToolError("адрес указывает на внутреннюю сеть: отказ")


class UrllibWebClient:
    """Чтение страниц по HTTP(S) без внешних зависимостей. Поиск — через `search_url` (JSON), если задан."""

    def __init__(self, search_url: str | None = None, timeout: float = 20.0) -> None:
        self._search_url, self._timeout = search_url, timeout

    def fetch(self, url: str) -> str:
        _public_http(url)
        req = urllib.request.Request(url, headers={"User-Agent": "harness/0.1"})
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                raw = resp.read(FETCH_BYTES)
        except OSError as exc:
            raise ToolError(f"не удалось прочитать страницу: {type(exc).__name__}") from exc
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
    """Браузер через Playwright; импортируется лениво. Не проверен вживую в этой среде."""

    def __init__(self) -> None:
        try:
            from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ToolError("браузер недоступен: не установлен playwright") from exc
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch()
        self._page = self._browser.new_page()

    def open(self, url: str) -> str:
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

    def __init__(self) -> None:
        self._real: PlaywrightBrowser | None = None

    def _get(self) -> PlaywrightBrowser:
        if self._real is None:
            self._real = PlaywrightBrowser()
        return self._real

    def open(self, url: str) -> str:
        return self._get().open(url)

    def click(self, selector: str) -> str:
        return self._get().click(selector)

    def type(self, selector: str, text: str) -> str:
        return self._get().type(selector, text)

    def screenshot(self) -> bytes:
        return self._get().screenshot()


class LocalPort(ToolPort):
    def __init__(
        self, workspace: Path, session: Session | None = None, *, browser: BrowserDriver | None = None,
        web: WebClient | None = None, children: ChildManager | None = None, protected: tuple[Path, ...] = (),
        read_tracker: ReadTracker | None = None,
    ) -> None:
        self._ws = Path(workspace).resolve()
        self._session, self._browser, self._web, self._children = session, browser, web, children
        self._protected = tuple(p.resolve() for p in protected)
        self._read_tracker = read_tracker

    # --- файлы ---
    def _resolve(self, path: str) -> Path:
        return (self._ws / path).resolve() if not os.path.isabs(path) else Path(path).resolve()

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

    def read(self, path: str, offset: int = 0, limit: int | None = None) -> str:
        raw = Path(path) if os.path.isabs(path) else (self._ws / path)
        if raw.is_symlink() and not raw.exists():
            raise ToolError("битая символическая ссылка запрещена")
        target = self._resolve(path)
        if self._is_protected(target) and not (self._session and target.is_relative_to(self._session.artifacts.resolve())):
            raise ToolError("служебный каталог сессии недоступен")
        in_artifacts = bool(self._session and target.is_relative_to(self._session.artifacts.resolve()))
        if not in_artifacts and target != self._ws and self._ws not in target.parents:
            raise ToolError("путь вне рабочей папки")
        allow_names = {".env.example", ".env.sample", ".env.template", ".env.dist", "public.pem"}
        name = target.name
        if name not in allow_names and not name.endswith(".pub"):
            if (
                name in SECRET_NAMES
                or name.startswith((".env", "id_rsa"))
                or name in {"authorized_keys", ".npmrc", ".netrc", ".git-credentials"}
                or target.suffix in (".pem", ".key", ".p12", ".pfx", ".session")
            ):
                raise ToolError("файл с секретами читать нельзя")
        if not target.is_file():
            raise ToolError(f"не является обычным файлом: {path}")
        if target.stat().st_size > 10 * 1024 * 1024:
            raise ToolError(f"файл слишком велик для чтения: {path}")
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise ToolError(f"не прочитать {path}: {type(exc).__name__}") from exc
        try:
            from dontdo.guards.secrets import redact_text  # type: ignore[import-not-found]
            res = redact_text(text)
            text = res[0] if isinstance(res, tuple) else res
        except Exception:
            pass
        chunk = text[max(offset, 0): None if limit is None else max(offset, 0) + limit]
        if self._read_tracker is not None:
            cached, digest = self._read_tracker.check_or_record_slice(
                target, text, chunk, offset=offset, limit=limit,
            )
            if cached:
                return (
                    f"[read cache hit: {path} (offset={max(offset, 0)}, limit={limit}) "
                    f"не изменился (sha256={digest[:12]}, {len(chunk)} символов), уже в контексте]"
                )
        return self._budget("read", chunk)

    def write(self, path: str, content: str) -> str:
        target = self._resolve(path)
        if self._is_protected(target) and not (self._session and target.is_relative_to(self._session.artifacts.resolve())):
            raise ToolError("служебный каталог сессии недоступен")
        in_artifacts = bool(self._session and target.is_relative_to(self._session.artifacts.resolve()))
        if not in_artifacts and target != self._ws and self._ws not in target.parents:
            raise ToolError("путь вне рабочей папки")
        if self._is_protected(target):
            raise ToolError("служебный каталог сессии недоступен для записи")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            os.chmod(target, 0o600)
        except OSError as exc:
            raise ToolError(f"не записать {path}: {type(exc).__name__}") from exc
        if self._read_tracker is not None:
            self._read_tracker.invalidate(target)
        return f"записано {len(content)} символов в {path}"

    def search_files(self, pattern: str, path: str = ".") -> str:
        base = self._resolve(path)
        if not base.is_dir():
            raise ToolError(f"нет каталога {path}")
        hits: list[str] = []
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in files:
                if fnmatch.fnmatch(name, pattern):
                    hits.append(str(Path(root, name).relative_to(base)))
                if len(hits) >= 500:
                    break
        return self._budget("search", "\n".join(sorted(hits)) or "ничего не найдено")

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
        return f"скриншот сохранён: {path}"  # только путь: ни байтов, ни base64, ни превью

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
    def spawn(self, role: str, goal: str, *, limits: dict[str, int | float] | None = None) -> str:
        if self._children is None:
            raise ToolError("порождение недоступно")
        if limits is None:
            return self._children.spawn(role, goal)
        try:
            parsed = parse_physical_limits(limits)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        return self._children.spawn(role, goal, limits=parsed)

    def wait_children(self) -> str:
        if self._children is None:
            raise ToolError("порождение недоступно")
        return self._children.wait_children()
