"""Renderer на настоящем Chrome (headless) через CDP по pipe; реализует `Renderer` брокера (C13).

Границы:
* единственный клиент CDP — этот объект: порта отладки нет, идентификаторы контекстов и страниц наружу брокера не уходят;
* каждый запрос браузера (документы, подресурсы, переходы) приостанавливается (`Fetch`) и проверяется `policy`; отказ — запрос
  обрывается, а для документа основного фрейма ошибка поднимается вызывающему. Редиректы основного документа дополнительно
  проходят `approve_redirect` брокера;
* контекст — отдельный изолированный профиль (`Target.createBrowserContext`): куки и хранилище разных сессий не пересекаются;
* типы полей `password`/`hidden`/`file` renderer не заполняет даже по прямой просьбе (защита второго рубежа после брокера).

`policy` — асинхронная проверка адреса (в брокере это `dontdo.guards.browser.validate_url`). Решение о том, что сеть
открыта, принимает хост, а не renderer: на сервере браузер сидит в сети без прямого выхода (→ п. B38).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import mimetypes
import os
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from swarmdeck.browser import cdp
from swarmdeck.browser.cdp import RendererError, RendererLost
from swarmdeck.browser.egress import EgressProxy
from swarmdeck.browser.renderer import RawObservation, RawPage, RendererRefused
from swarmdeck.wire.c13_browser import Locator

Policy = Callable[[str], Awaitable[None]]
Approve = Callable[[str], Awaitable[None]]

MAX_PAGES_PER_CONTEXT = 16
MAX_TEXT_CHARS = 200_000
MAX_LINKS = 200
VIEWPORT = {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False}
_LOCAL_SCHEMES = frozenset({"about", "data", "blob"})
_SECRET_FIELD_TYPES = frozenset({"password", "hidden", "file"})

# Флаги: без фоновой сети, синхронизации, расширений и утечки адреса через WebRTC; профиль — временный.
_CHROME_FLAGS = (
    "--headless=new", "--disable-gpu", "--disable-dev-shm-usage", "--no-first-run", "--no-default-browser-check",
    "--disable-extensions", "--disable-sync", "--disable-background-networking", "--disable-component-update",
    "--disable-default-apps", "--disable-translate", "--metrics-recording-only", "--mute-audio", "--password-store=basic",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp", "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--disable-features=Translate,MediaRouter,OptimizationHints,InterestFeedContentSuggestions",
    "--remote-debugging-pipe",
)

_JS_RESOLVE = r"""
const ROLES = {
  button: 'button,input[type=button],input[type=submit],input[type=reset],[role=button]',
  link: 'a[href],[role=link]',
  textbox: 'input:not([type]),input[type=text],input[type=email],input[type=search],input[type=url],input[type=tel],input[type=number],textarea,[role=textbox]',
  searchbox: 'input[type=search],[role=searchbox]',
  checkbox: 'input[type=checkbox],[role=checkbox]',
  radio: 'input[type=radio],[role=radio]',
  combobox: 'select,[role=combobox]',
  heading: 'h1,h2,h3,h4,h5,h6,[role=heading]',
  img: 'img,[role=img]',
  listitem: 'li,[role=listitem]',
};
function visible(e) {
  const rects = e.getClientRects();
  if (!rects.length) return false;
  const s = getComputedStyle(e);
  return s.visibility !== 'hidden' && s.display !== 'none';
}
function resolve(kind, value) {
  let list = [];
  if (kind === 'css') list = [...document.querySelectorAll(value)];
  else if (kind === 'role') list = [...document.querySelectorAll(ROLES[value] || '[role="' + CSS.escape(value) + '"]')];
  else if (kind === 'text') {
    const want = value.trim().toLowerCase().replace(/\s+/g, ' ');
    const walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_ELEMENT);
    let node;
    while ((node = walker.nextNode())) {
      if (['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE'].includes(node.tagName)) continue;
      const own = [...node.childNodes].filter(c => c.nodeType === 3).map(c => c.textContent).join(' ').replace(/\s+/g, ' ').trim().toLowerCase();
      const label = ((node.getAttribute && (node.getAttribute('aria-label') || '')) + ' ' + (node.value || '') + ' ' + (node.placeholder || '')).toLowerCase();
      if ((own && own.includes(want)) || label.includes(want)) list.push(node);
    }
  }
  return list.find(visible) || null;
}
function hiddenElements() {
  const hidden = [];
  const all = (document.body || document.documentElement).querySelectorAll('*');
  for (const e of all) {
    if (['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE'].includes(e.tagName)) continue;
    const s = getComputedStyle(e);
    const r = e.getBoundingClientRect();
    const away = r.width > 0 && r.height > 0 && (r.right < 0 || r.bottom < 0 || r.left > 100000 || r.top > 100000);
    if (e.getAttribute('aria-hidden') === 'true' || e.hasAttribute('hidden') || parseFloat(s.opacity) === 0 ||
        parseFloat(s.fontSize) === 0 || away || (s.clip === 'rect(0px, 0px, 0px, 0px)' && s.position === 'absolute') ||
        (s.overflow === 'hidden' && r.width <= 1 && r.height <= 1)) hidden.push(e);
  }
  return hidden;
}
function visibleText(limit) {
  const hidden = hiddenElements();
  const saved = hidden.map(e => [e, e.style.getPropertyValue('display'), e.style.getPropertyPriority('display')]);
  for (const e of hidden) e.style.setProperty('display', 'none', 'important');
  let text = '';
  try { text = document.body ? document.body.innerText.slice(0, limit) : ''; }
  finally { for (const [e, v, p] of saved) { if (v) e.style.setProperty('display', v, p); else e.style.removeProperty('display'); } }
  return text;
}
function classify(el) {
  const low = s => String(s || '').toLowerCase();
  const form = el.closest && el.closest('form');
  const fields = form ? [...form.querySelectorAll('input,select,textarea')] : (el.matches && el.matches('input,select,textarea') ? [el] : []);
  const types = fields.map(f => low(f.type));
  const hints = fields.map(f => low(f.name) + ' ' + low(f.id) + ' ' + low(f.autocomplete) + ' ' + low(f.placeholder)).join(' ');
  const formHints = form ? low(form.id) + ' ' + low(form.className) + ' ' + low(form.getAttribute('action')) + ' ' + low(form.name) : '';
  const own = low(el.innerText || el.value || el.getAttribute('aria-label') || '');
  const passwords = types.filter(t => t === 'password').length;
  if (/card|cc-|cvv|cvc|iban|expir|credit/.test(hints) || /payment|checkout|billing/.test(formHints)) return 'payment';
  if (passwords >= 2 || /new-password/.test(hints) || /regist|signup|sign-up|join|create.?account/.test(formHints) || /sign ?up|register|регистрац|создать аккаунт/.test(own)) return 'registration';
  if (passwords >= 1 || /login|signin|sign-in|logon|auth/.test(formHints) || /log ?in|sign ?in|войти|вход/.test(own)) return 'login';
  if (/account|profile|settings|password/.test(formHints)) return 'account';
  if ((form && low(form.getAttribute('role')) === 'search') || types.includes('search') || /(^|\s)(q|query|search|s)(\s|$)/.test(hints)) return 'search';
  if (el.tagName === 'A') return 'navigation';
  return 'content';
}
"""


def _expression(body: str, locator: Locator | None = None) -> str:
    prelude = _JS_RESOLVE
    if locator is not None:
        prelude += f"\nconst el = resolve({json.dumps(locator.kind.value)}, {json.dumps(locator.value)});\n"
    return f"(function(){{ {prelude}\n{body}\n}})()"


@dataclass
class _Page:
    target_id: str
    session_id: str
    context_id: str
    opener: str | None = None
    main_frame: str | None = None
    loading: bool = False
    load_event: asyncio.Event = field(default_factory=asyncio.Event)
    approve: Approve | None = None
    redirects: list[str] = field(default_factory=list)
    blocked: BaseException | None = None
    blocked_requests: int = 0
    ready: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class _Context:
    context_id: str
    mode: str
    download_dir: Path
    pages: dict[str, _Page] = field(default_factory=dict)
    downloads: dict[str, dict[str, Any]] = field(default_factory=dict)
    announced: set[str] = field(default_factory=set)


def find_chrome() -> str | None:
    override = os.environ.get("SWARMDECK_CHROME_BIN")
    if override:
        return override
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    return None


class ChromeRenderer:
    def __init__(
        self,
        policy: Policy,
        *,
        executable: str | None = None,
        no_sandbox: bool | None = None,
        navigation_timeout: float = 30.0,
        settle_seconds: float = 0.4,
        extra_flags: tuple[str, ...] = (),
        egress: EgressProxy | None = None,
    ) -> None:
        self._policy = policy
        self._egress = egress
        self._executable = executable or find_chrome()
        self._no_sandbox = (os.geteuid() == 0) if no_sandbox is None else no_sandbox
        self._navigation_timeout = navigation_timeout
        self._settle = settle_seconds
        self._extra_flags = extra_flags
        self._conn: cdp.CdpConnection | None = None
        self._profile: Path | None = None
        self._start_lock = asyncio.Lock()
        self._contexts: dict[str, _Context] = {}
        self._sessions: dict[str, _Page] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

    # ---- процесс ----------------------------------------------------------------------------------------

    async def _connection(self) -> cdp.CdpConnection:
        async with self._start_lock:
            if self._conn is not None and not self._conn.lost:
                return self._conn
            await self._drop_process()
            if self._executable is None:
                raise RendererLost("Chrome не найден")
            self._profile = Path(tempfile.mkdtemp(prefix="swarmdeck-chrome-"))
            flags = list(_CHROME_FLAGS) + list(self._extra_flags)
            if self._egress is not None:
                # имена разрешает и проверяет прокси: Chrome сам DNS назначения не делает; `<-loopback>` — и localhost через прокси
                flags += [f"--proxy-server=http://127.0.0.1:{await self._egress.start()}", "--proxy-bypass-list=<-loopback>"]
            if self._no_sandbox:
                flags.append("--no-sandbox")
            argv = [self._executable, *flags, f"--user-data-dir={self._profile}", "about:blank"]
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self._profile), "LANG": "C.UTF-8"}
            conn = await cdp.launch(argv, env=env)
            conn.subscribe(self._on_event)
            try:
                await conn.send("Browser.getVersion", timeout=20)
                await conn.send(
                    "Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}, timeout=20
                )
            except BaseException:
                await conn.close()
                raise
            self._conn = conn
            return conn

    async def _drop_process(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            await conn.close()
        self._contexts.clear()
        self._sessions.clear()
        if self._profile is not None:
            shutil.rmtree(self._profile, ignore_errors=True)
            self._profile = None

    async def aclose(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        async with self._start_lock:
            await self._drop_process()

    @property
    def alive(self) -> bool:
        return self._conn is not None and not self._conn.lost

    # ---- события ----------------------------------------------------------------------------------------

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _on_event(self, message: dict[str, Any]) -> None:
        method = message.get("method", "")
        params = message.get("params", {})
        session_id = message.get("sessionId")
        if method == "Target.attachedToTarget":
            self._spawn(self._on_attached(params))
        elif method == "Fetch.requestPaused" and session_id in self._sessions:
            self._spawn(self._on_request_paused(self._sessions[session_id], params))
        elif method == "Page.loadEventFired" and session_id in self._sessions:
            self._sessions[session_id].load_event.set()
        elif method == "Page.frameStartedLoading" and session_id in self._sessions:
            page = self._sessions[session_id]
            if params.get("frameId") == page.main_frame:
                page.loading = True
        elif method == "Page.frameStoppedLoading" and session_id in self._sessions:
            page = self._sessions[session_id]
            if params.get("frameId") == page.main_frame:
                page.loading = False
        elif method == "Page.downloadWillBegin" and session_id in self._sessions:  # у Browser.* события нет id контекста
            context = self._contexts.get(self._sessions[session_id].context_id)
            if context is not None:
                context.downloads[params["guid"]] = {"state": "inProgress", "name": params.get("suggestedFilename", ""), "event": asyncio.Event()}
        elif method == "Browser.downloadProgress":
            for context in self._contexts.values():
                item = context.downloads.get(params.get("guid", ""))
                if item is None:
                    continue
                item["received"] = params.get("receivedBytes", 0)
                if params.get("state") in ("completed", "canceled"):
                    item["state"] = params["state"]
                    item["event"].set()
        elif method in ("Target.detachedFromTarget", "Target.targetDestroyed") and session_id is None:
            self._sessions.pop(params.get("sessionId", ""), None)
            target_id = params.get("targetId")
            for context in self._contexts.values():  # закрытая страница не должна занимать лимит контекста
                gone = [t for t, page in context.pages.items() if t == target_id or page.session_id == params.get("sessionId")]
                for t in gone:
                    context.pages.pop(t, None)
                    context.announced.discard(t)

    async def _on_attached(self, params: dict[str, Any]) -> None:
        conn = self._conn
        info = params.get("targetInfo", {})
        session_id = params.get("sessionId")
        if conn is None or session_id is None:
            return
        if info.get("type") != "page":
            with contextlib.suppress(RendererError):
                await conn.send("Runtime.runIfWaitingForDebugger", session_id=session_id)
            return
        context = self._contexts.get(info.get("browserContextId", ""))
        if context is None or len(context.pages) >= MAX_PAGES_PER_CONTEXT:
            # Страница вне известного контекста или сверх предела: закрываем, не давая ей ходить в сеть.
            with contextlib.suppress(RendererError):
                await conn.send("Target.closeTarget", {"targetId": info["targetId"]})
            return
        # id основного фрейма страницы совпадает с id цели; `Page.*` на приостановленной цели отвечают только после возобновления
        page = _Page(info["targetId"], session_id, context.context_id, opener=info.get("openerId"), main_frame=info["targetId"])
        context.pages[page.target_id] = page
        self._sessions[session_id] = page
        try:
            await conn.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]}, session_id=session_id)
            await conn.send("Runtime.runIfWaitingForDebugger", session_id=session_id)
            await conn.send("Page.enable", session_id=session_id)
            await conn.send("Emulation.setDeviceMetricsOverride", VIEWPORT, session_id=session_id)
        except RendererError:
            with contextlib.suppress(RendererError):
                await conn.send("Target.closeTarget", {"targetId": page.target_id})
            return
        finally:
            page.ready.set()

    async def _on_request_paused(self, page: _Page, params: dict[str, Any]) -> None:
        conn = self._conn
        if conn is None:
            return
        request_id = params["requestId"]
        url = params.get("request", {}).get("url", "")
        is_document = params.get("resourceType") == "Document" and params.get("frameId") == page.main_frame
        try:
            scheme = urlsplit(url).scheme.lower()
            if scheme in ("http", "https"):
                await self._policy(url)
            elif scheme not in _LOCAL_SCHEMES:
                raise RendererRefused("схема адреса не допускается")
            if is_document and params.get("redirectedRequestId"):
                page.redirects.append(url)
                if page.approve is not None:
                    await page.approve(url)
        except BaseException as exc:  # noqa: BLE001 — отказ политики: запрос обрывается, ошибка уходит вызывающему
            if isinstance(exc, asyncio.CancelledError):
                raise
            if is_document:
                page.blocked = exc
            else:
                page.blocked_requests += 1
            with contextlib.suppress(RendererError):
                await conn.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"}, session_id=page.session_id)
            return
        with contextlib.suppress(RendererError):
            await conn.send("Fetch.continueRequest", {"requestId": request_id}, session_id=page.session_id)

    # ---- контексты и страницы ----------------------------------------------------------------------------

    async def open_context(self, *, mode: str) -> str:
        conn = await self._connection()
        created = await conn.send("Target.createBrowserContext", {"disposeOnDetach": True})
        context_id = created["browserContextId"]
        download_dir = Path(tempfile.mkdtemp(prefix="dl-", dir=self._profile))
        context = _Context(context_id, mode, download_dir)
        self._contexts[context_id] = context
        try:
            await conn.send(
                "Browser.setDownloadBehavior",
                {"behavior": "allowAndName", "browserContextId": context_id, "downloadPath": str(download_dir), "eventsEnabled": True},
            )
            await self._new_page(context)
        except BaseException:
            await self.close_context(context_id)
            raise
        return context_id

    async def _new_page(self, context: _Context) -> _Page:
        conn = self._require()
        if len(context.pages) >= MAX_PAGES_PER_CONTEXT:
            raise RendererRefused("слишком много страниц")
        created = await conn.send("Target.createTarget", {"url": "about:blank", "browserContextId": context.context_id})
        target_id = created["targetId"]
        for _ in range(100):
            page = context.pages.get(target_id)
            if page is not None:
                await asyncio.wait_for(page.ready.wait(), 10)
                return page
            await asyncio.sleep(0.05)
        raise RendererError("страница не подключилась")

    def _require(self) -> cdp.CdpConnection:
        if self._conn is None or self._conn.lost:
            raise RendererLost("браузер недоступен")
        return self._conn

    def _context(self, handle: str) -> _Context:
        context = self._contexts.get(handle)
        if context is None:
            raise RendererLost("контекст не найден")
        return context

    def _page(self, context: _Context, page_handle: str | None) -> _Page:
        if page_handle is None or page_handle == "":
            if not context.pages:
                raise RendererRefused("нет открытых страниц")
            return next(iter(context.pages.values()))
        page = context.pages.get(page_handle)
        if page is None:
            raise RendererRefused("страница не найдена")
        return page

    async def close_context(self, handle: str) -> None:
        context = self._contexts.pop(handle, None)
        if context is None:
            return
        for page in context.pages.values():
            self._sessions.pop(page.session_id, None)
        shutil.rmtree(context.download_dir, ignore_errors=True)
        if self._conn is not None and not self._conn.lost:
            with contextlib.suppress(RendererError):
                await self._conn.send("Target.disposeBrowserContext", {"browserContextId": handle})

    # ---- операции ----------------------------------------------------------------------------------------

    async def _evaluate(self, page: _Page, expression: str) -> Any:
        reply = await self._require().send(
            "Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": False}, session_id=page.session_id
        )
        if "exceptionDetails" in reply:
            raise RendererError("скрипт страницы не выполнился")
        return reply.get("result", {}).get("value")

    def _begin(self, page: _Page, approve: Approve | None) -> None:
        page.approve = approve
        page.redirects = []
        page.blocked = None

    def _raise_blocked(self, page: _Page) -> None:
        if page.blocked is not None:
            exc, page.blocked = page.blocked, None
            raise exc

    async def _wait_settled(self, page: _Page, context: _Context, *, navigated: bool) -> None:
        deadline = time.monotonic() + self._navigation_timeout
        await asyncio.sleep(self._settle)
        while page.loading and time.monotonic() < deadline:  # noqa: ASYNC110 — флаг выставляют события CDP
            await asyncio.sleep(0.1)
        if navigated and page.loading:
            raise RendererError("страница не загрузилась вовремя")

    async def _observe(self, page: _Page, context: _Context, *, max_chars: int = MAX_TEXT_CHARS, popups_before: set[str] | None = None) -> RawObservation:
        data = await self._evaluate(
            page,
            _expression(
                f"return {{href: location.href, text: visibleText({max_chars}), "
                "links: [...document.querySelectorAll('a[href]')].map(a => a.href).filter(h => /^https?:/i.test(h)).slice(0, "
                f"{MAX_LINKS})}};"
            ),
        )
        if not isinstance(data, dict):
            raise RendererError("страница не отдала содержимое")
        href = str(data.get("href", ""))
        if href.startswith("chrome-error:"):
            raise RendererError("страница не открылась")
        text = str(data.get("text", ""))[:max_chars]
        new_pages: tuple[RawPage, ...] = ()
        if popups_before is not None:
            new_pages = await self._new_popups(context, popups_before)
        return RawObservation(
            final_url=href, text=text, links=tuple(str(x) for x in data.get("links", ())), redirects=tuple(page.redirects),
            page_handle=page.target_id, new_pages=new_pages, metadata={"blocked_requests": page.blocked_requests},
        )

    async def _new_popups(self, context: _Context, known: set[str]) -> tuple[RawPage, ...]:
        found = []
        for target_id, page in list(context.pages.items()):
            if target_id in known or target_id in context.announced:
                continue
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(page.ready.wait(), 5)
            context.announced.add(target_id)
            href = "about:blank"
            if page.ready.is_set():
                deadline = time.monotonic() + 3.0  # окно открывается пустым, адрес появляется после первого запроса
                while time.monotonic() < deadline:
                    href = str(await self._evaluate(page, "location.href") or "about:blank")
                    if href != "about:blank":
                        break
                    await asyncio.sleep(0.1)
                await self._wait_settled(page, context, navigated=False)
                href = str(await self._evaluate(page, "location.href") or "about:blank")
            found.append(RawPage(handle=target_id, final_url=str(href or "about:blank")))
        return tuple(found)

    async def navigate(self, handle: str, *, page_handle: str | None, url: str, approve_redirect: Approve) -> RawObservation:
        if urlsplit(url).scheme.lower() not in ("http", "https"):
            raise RendererRefused("схема адреса не допускается")  # chrome://, file:// и прочее Fetch не перехватывает
        context = self._context(handle)
        page = self._page(context, page_handle)
        known = set(context.pages)
        self._begin(page, approve_redirect)
        page.load_event.clear()
        reply = await self._require().send("Page.navigate", {"url": url}, session_id=page.session_id, timeout=self._navigation_timeout)
        self._raise_blocked(page)
        if reply.get("errorText"):
            raise RendererRefused("переход не удался")  # чтение страницы: эффекта не было, причину ошибки сети модели не отдаём
        if "loaderId" in reply:
            try:
                await asyncio.wait_for(page.load_event.wait(), self._navigation_timeout)
            except TimeoutError:
                raise RendererError("страница не загрузилась вовремя") from None
        await self._wait_settled(page, context, navigated=True)
        self._raise_blocked(page)
        return await self._observe(page, context, popups_before=known)

    async def inspect(self, handle: str, *, page_handle: str, locator: Locator) -> RawObservation:
        context = self._context(handle)
        page = self._page(context, page_handle)
        data = await self._evaluate(
            page,
            _expression(
                "if (!el) return {found: false}; return {found: true, form: classify(el), type: (el.type || '').toLowerCase() || null};",
                locator,
            ),
        )
        if not isinstance(data, dict) or not data.get("found"):
            raise RendererRefused("элемент не найден")
        return RawObservation(form_kind=data["form"], input_type=data.get("type"), page_handle=page.target_id)

    async def _locate(self, page: _Page, locator: Locator) -> dict[str, float]:
        data = await self._evaluate(
            page,
            _expression(
                "if (!el) return {found: false}; el.scrollIntoView({block: 'center', inline: 'center'}); "
                "const r = el.getBoundingClientRect(); const x = r.left + r.width / 2, y = r.top + r.height / 2; "
                "const top = document.elementFromPoint(x, y); "
                "return {found: true, x, y, hit: !!top && (top === el || el.contains(top))};",
                locator,
            ),
        )
        if not isinstance(data, dict) or not data.get("found"):
            raise RendererRefused("элемент не найден")
        if not data.get("hit"):
            raise RendererRefused("элемент перекрыт другим")
        return {"x": float(data["x"]), "y": float(data["y"])}

    async def click(self, handle: str, *, page_handle: str, locator: Locator, approve_redirect: Approve) -> RawObservation:
        context = self._context(handle)
        page = self._page(context, page_handle)
        known = set(context.pages)
        point = await self._locate(page, locator)
        self._begin(page, approve_redirect)
        conn = self._require()
        base = {"x": point["x"], "y": point["y"], "button": "left", "clickCount": 1}
        await conn.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": point["x"], "y": point["y"]}, session_id=page.session_id)
        await conn.send("Input.dispatchMouseEvent", {**base, "type": "mousePressed"}, session_id=page.session_id)
        await conn.send("Input.dispatchMouseEvent", {**base, "type": "mouseReleased"}, session_id=page.session_id)
        await self._wait_settled(page, context, navigated=False)
        self._raise_blocked(page)
        return await self._observe(page, context, popups_before=known)

    async def type_text(self, handle: str, *, page_handle: str, locator: Locator, text: str, approve_redirect: Approve) -> RawObservation:
        context = self._context(handle)
        page = self._page(context, page_handle)
        known = set(context.pages)
        data = await self._evaluate(
            page,
            _expression(
                "if (!el) return {found: false}; const t = (el.type || '').toLowerCase(); "
                "if (['password', 'hidden', 'file'].includes(t)) return {found: true, refused: true}; "
                "el.scrollIntoView({block: 'center'}); el.focus(); return {found: true, refused: false};",
                locator,
            ),
        )
        if not isinstance(data, dict) or not data.get("found"):
            raise RendererRefused("элемент не найден")
        if data.get("refused"):
            raise RendererRefused("в поля этого типа ввод не выполняется")
        self._begin(page, approve_redirect)
        await self._require().send("Input.insertText", {"text": text}, session_id=page.session_id)
        await self._wait_settled(page, context, navigated=False)
        self._raise_blocked(page)
        return await self._observe(page, context, popups_before=known)

    async def extract(self, handle: str, *, page_handle: str | None, max_chars: int) -> RawObservation:
        context = self._context(handle)
        page = self._page(context, page_handle)
        return await self._observe(page, context, max_chars=max(1, min(max_chars, MAX_TEXT_CHARS)))

    async def screenshot(self, handle: str, *, page_handle: str | None, max_bytes: int) -> RawObservation:
        import base64

        context = self._context(handle)
        page = self._page(context, page_handle)
        reply = await self._require().send("Page.captureScreenshot", {"format": "png"}, session_id=page.session_id, timeout=60)
        encoded = reply.get("data", "")
        if len(encoded) * 3 // 4 > max_bytes:
            raise RendererRefused("снимок больше допустимого размера")
        href = await self._evaluate(page, "location.href")
        return RawObservation(final_url=str(href), artifact=base64.b64decode(encoded), mime_type="image/png", page_handle=page.target_id)

    async def download(
        self, handle: str, *, page_handle: str, locator: Locator, approve_redirect: Approve, max_bytes: int
    ) -> RawObservation:
        context = self._context(handle)
        page = self._page(context, page_handle)
        before = set(context.downloads)
        point = await self._locate(page, locator)
        self._begin(page, approve_redirect)
        conn = self._require()
        base = {"x": point["x"], "y": point["y"], "button": "left", "clickCount": 1}
        await conn.send("Input.dispatchMouseEvent", {**base, "type": "mousePressed"}, session_id=page.session_id)
        await conn.send("Input.dispatchMouseEvent", {**base, "type": "mouseReleased"}, session_id=page.session_id)
        deadline = time.monotonic() + self._navigation_timeout
        guid = None
        while time.monotonic() < deadline:
            self._raise_blocked(page)
            started = [g for g in context.downloads if g not in before]
            if started:
                guid = started[0]
                break
            await asyncio.sleep(0.1)
        if guid is None:
            raise RendererError("скачивание не началось")
        item = context.downloads[guid]
        path = context.download_dir / guid
        try:
            while not item["event"].is_set():
                if item.get("received", 0) > max_bytes:  # лимит действует во время загрузки, а не после неё
                    with contextlib.suppress(RendererError):
                        await conn.send("Browser.cancelDownload", {"guid": guid, "browserContextId": context.context_id})
                    raise RendererError("файл больше допустимого размера")
                if time.monotonic() >= deadline:
                    with contextlib.suppress(RendererError):
                        await conn.send("Browser.cancelDownload", {"guid": guid, "browserContextId": context.context_id})
                    raise RendererError("скачивание не завершилось вовремя")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(item["event"].wait(), 0.1)
            if item["state"] != "completed":
                raise RendererError("скачивание отменено")
            size = path.stat().st_size
            if size > max_bytes:
                raise RendererError("файл больше допустимого размера")
            body = path.read_bytes()
        finally:
            context.downloads.pop(guid, None)
            with contextlib.suppress(OSError):
                path.unlink()
        mime, _ = mimetypes.guess_type(item.get("name") or "")
        return RawObservation(artifact=body, mime_type=mime or "application/octet-stream", page_handle=page.target_id, metadata={"filename": item.get("name", "")})
