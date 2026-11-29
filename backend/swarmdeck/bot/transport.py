"""Транспорт Telegram: long polling `getUpdates`, отправка ответов бота, разбор update в `Incoming`.

Токен бота — секрет: он живёт только в URL запросов, не попадает в логи, `repr` и тексты исключений (сбой сети превращается в
`TelegramError` с закрытым кодом). Сеть здесь — исходящие запросы к Bot API; без явного запуска владельцем модуль ничего не
делает. Update обрабатывается «минимум один раз»: offset двигается после обработки, повтор безопасен (команды идемпотентны по
`update_id` и тексту кнопки, → п. B16, AC08-04)."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import html
import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

from swarmdeck.bot.access import Incoming, Verdict, authorize
from swarmdeck.bot.app import BotApp, Reply
from swarmdeck.bot.render import MESSAGE_LIMIT, Button, esc

log = logging.getLogger("swarmdeck.bot")
# httpx пишет URL запроса на уровне INFO, а токен бота лежит в пути URL: при общем INFO в логе оказался бы токен
logging.getLogger("httpx").setLevel(logging.WARNING)

API_BASE = "https://api.telegram.org"
MAX_RETRIES = 3
DOCUMENT_SUFFIXES = (".txt", ".md")
DOCUMENT_MAX_BYTES = 16 * 1024
POLL_TIMEOUT = 25  # секунд long polling на стороне Telegram
_ANONYMOUS_ADMIN_ID = 1087968824  # служебный пользователь «GroupAnonymousBot»
_ALLOWED_UPDATES = ["message", "callback_query"]  # правки и посты каналов боту не нужны (→ п. B39)
_KINDS = ("message", "edited_message", "channel_post", "edited_channel_post", "callback_query")


_TAGS = re.compile(r"</?[a-z][^>]*>")


def _split_plain(text: str, limit: int) -> list[str]:
    """Нарезка обычного текста по строкам; слишком длинная строка режется по символам."""
    parts: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = line[limit:]
        candidate = line if not current else current + "\n" + line
        if len(candidate) <= limit:
            current = candidate
        else:
            parts.append(current)
            current = line
    parts.append(current)
    return parts


def _transient(exc: TelegramError) -> bool:
    """Временный сбой Telegram: сеть, лимит запросов, ошибка сервера. Повтор должен ждать, а не расходовать попытки update'а."""
    return exc.code in ("network", "rate_limited") or exc.code.startswith("http_5")


REPLY_RETRY_DELAYS = (0.5, 2.0)  # секунд между повторами отправки ответа


class TelegramError(Exception):
    """Закрытый код сбоя Bot API/сети без URL и токена."""

    def __init__(self, code: str, *, retry_after: float | None = None) -> None:
        super().__init__(code)
        self.code, self.retry_after = code, retry_after


@dataclass(frozen=True)
class Parsed:
    incoming: Incoming
    text: str | None
    data: str | None
    callback_id: str | None
    document: dict[str, Any] | None = None  # вложение сообщения: file_id, имя, тип, размер (содержимое не загружено)
    message_id: int | None = None  # сообщение с нажатой кнопкой: ответ правит его на месте


def parse_update(raw: dict[str, Any]) -> Parsed | None:
    """Update Telegram → `Incoming`; нераспознанное — `None` (пропуск без ответа)."""
    update_id = raw.get("update_id")
    if not isinstance(update_id, int):
        return None
    kind = next((k for k in _KINDS if isinstance(raw.get(k), dict)), None)
    if kind is None:
        return Parsed(Incoming(update_id, "other", None, None, None), None, None, None)
    body: dict[str, Any] = raw[kind]
    message = body.get("message") if kind == "callback_query" else body
    message = message if isinstance(message, dict) else {}
    sender = body.get("from") if isinstance(body.get("from"), dict) else {}
    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
    sender_chat = message.get("sender_chat") if isinstance(message.get("sender_chat"), dict) else {}
    user_id = sender.get("id") if isinstance(sender.get("id"), int) else None
    incoming = Incoming(
        update_id=update_id,
        kind=kind if kind != "edited_channel_post" else "channel_post",
        chat_id=chat.get("id") if isinstance(chat.get("id"), int) else None,
        chat_type=chat.get("type") if isinstance(chat.get("type"), str) else None,
        user_id=user_id,
        is_bot=bool(sender.get("is_bot")),
        sender_chat_id=sender_chat.get("id") if isinstance(sender_chat.get("id"), int) else None,
        is_anonymous_admin=user_id == _ANONYMOUS_ADMIN_ID,
    )
    if kind == "callback_query":
        data, callback_id = body.get("data"), body.get("id")
        mid = message.get("message_id")
        return Parsed(incoming, None, data if isinstance(data, str) else None, callback_id if isinstance(callback_id, str) else None,
                      message_id=mid if isinstance(mid, int) else None)
    text = body.get("text")
    document = body.get("document") if isinstance(body.get("document"), dict) else None
    text_mid = body.get("message_id")  # без него `delete_input` у текстовых сообщений (ввод ключа в форме моста) ничего не удалял
    return Parsed(incoming, text if isinstance(text, str) else None, None, None, document, message_id=text_mid if isinstance(text_mid, int) else None)


def _markup(rows: list[list[Button]]) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": b.text, **({"callback_data": b.callback_data} if b.callback_data is not None else {"url": b.url})} for b in row]
            for row in rows
        ]
    }


class TelegramApi:
    def __init__(self, token: str, *, client: httpx.AsyncClient | None = None, base: str = API_BASE) -> None:
        self._url = f"{base}/bot{token}/"
        self._file_url = f"{base}/file/bot{token}/"
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(POLL_TIMEOUT + 15, connect=10), trust_env=False)
        self._owns_client = client is None

    def __repr__(self) -> str:
        return "TelegramApi(token=…redacted…)"

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _call(self, method: str, payload: dict[str, Any]) -> Any:
        try:
            response = await self._client.post(self._url + method, json=payload)
        except httpx.HTTPError:
            raise TelegramError("network") from None
        try:
            body = response.json()
        except ValueError:  # прокси/шлюз отвечает HTML: 5xx — временный сбой, а не «странный ответ»
            raise TelegramError(f"http_{response.status_code}" if response.status_code >= 500 else "bad_response") from None
        if not isinstance(body, dict) or not body.get("ok"):
            params = body.get("parameters") if isinstance(body, dict) else None
            retry = params.get("retry_after") if isinstance(params, dict) else None
            code = "rate_limited" if response.status_code == 429 else f"http_{response.status_code}"
            raise TelegramError(code, retry_after=float(retry) if isinstance(retry, int | float) else None)
        return body.get("result")

    async def get_updates(self, offset: int | None, *, poll_seconds: int = POLL_TIMEOUT) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"timeout": poll_seconds, "allowed_updates": _ALLOWED_UPDATES}
        if offset is not None:
            payload["offset"] = offset
        result = await self._call("getUpdates", payload)
        return [u for u in result if isinstance(u, dict)] if isinstance(result, list) else []

    async def send(
        self, chat_id: int, text: str, rows: list[list[Button]] | None = None, *, silent: bool = False, plain: bool = False
    ) -> int | None:
        """Отправляет сообщение (HTML или, при `plain`, обычный текст); возвращает `message_id` или `None`."""
        payload: dict[str, Any] = {
            "chat_id": chat_id, "text": text, "disable_notification": silent, "link_preview_options": {"is_disabled": True},
        }
        if not plain:
            payload["parse_mode"] = "HTML"
        if rows:
            payload["reply_markup"] = _markup(rows)
        result = await self._call("sendMessage", payload)
        message_id = result.get("message_id") if isinstance(result, dict) else None
        return message_id if isinstance(message_id, int) else None

    async def edit(self, chat_id: int, message_id: int, text: str, rows: list[list[Button]] | None = None) -> None:
        """Правит сообщение на месте (HTML); кнопки заменяются, пустой список их убирает."""
        payload: dict[str, Any] = {
            "chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True}, "reply_markup": _markup(rows or []),
        }
        await self._call("editMessageText", payload)

    async def delete(self, chat_id: int, message_id: int) -> None:
        await self._call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

    async def download_text(self, file_id: str, *, max_bytes: int) -> str:
        """Текстовый файл из чата: `getFile` → загрузка с лимитом размера → UTF-8. Содержимое — данные, а не команда."""
        info = await self._call("getFile", {"file_id": file_id})
        path = info.get("file_path") if isinstance(info, dict) else None
        if not isinstance(path, str) or not path or ".." in path:
            raise TelegramError("bad_response")
        try:
            async with self._client.stream("GET", f"{self._file_url}{path}") as response:
                if response.status_code != 200:
                    if response.status_code == 429:
                        header = response.headers.get("retry-after", "")
                        raise TelegramError("rate_limited", retry_after=float(header) if header.isdigit() else None)
                    raise TelegramError(f"http_{response.status_code}")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data += chunk
                    if len(data) > max_bytes:
                        raise TelegramError("file_too_large")
        except httpx.HTTPError:
            raise TelegramError("network") from None
        try:
            return bytes(data).decode("utf-8")
        except UnicodeDecodeError:
            raise TelegramError("not_text") from None

    async def answer_callback(self, callback_id: str, text: str | None = None) -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text[:200]
        await self._call("answerCallbackQuery", payload)


class BotRunner:
    def __init__(self, api: TelegramApi, app: BotApp, *, backoff_max: float = 60.0) -> None:
        self._api, self._app, self._backoff_max = api, app, backoff_max
        self.offset: int | None = None
        self._failures: dict[int, int] = {}
        self._stop = asyncio.Event()

    async def _deliver(self, chat_id: int, reply: Reply) -> None:
        """`reply.text` — уже готовая HTML-разметка (динамические части экранированы при сборке), поэтому её нельзя пропускать
        через `chunk` (он экранирует заново и ломает `<b>`). Длинный ответ режется как обычный текст: теги и сущности из него
        убираются, чтобы обрыв посреди разметки не сломал сообщение."""
        if len(reply.text) <= MESSAGE_LIMIT:
            await self._api.send(chat_id, reply.text, reply.rows, silent=reply.silent)
            return
        parts = _split_plain(html.unescape(_TAGS.sub("", reply.text)), MESSAGE_LIMIT - 96)
        for index, part in enumerate(parts):
            last = index == len(parts) - 1
            await self._api.send(chat_id, part, reply.rows if last else None, silent=reply.silent, plain=True)

    async def _document_text(self, document: dict[str, Any]) -> tuple[str | None, str | None]:
        """(текст, None) или (None, причина отказа простыми словами)."""
        name, size, file_id = str(document.get("file_name") or ""), document.get("file_size"), document.get("file_id")
        if not name.lower().endswith(DOCUMENT_SUFFIXES) or not isinstance(file_id, str):
            return None, "Файл не подошёл: принимаются только .txt и .md."
        if not isinstance(size, int) or size > DOCUMENT_MAX_BYTES:
            return None, "Файл не подошёл: нужен текст до 16 КБ."
        try:
            return await self._api.download_text(file_id, max_bytes=DOCUMENT_MAX_BYTES), None
        except TelegramError as exc:
            if exc.code in ("file_too_large", "not_text"):
                return None, "Файл не подошёл: нужен текст в UTF-8 до 16 КБ."
            raise

    async def process(self, raw: dict[str, Any]) -> bool:
        """Один update: доступ → обработчик → ответ. Сбой ответа не повторяет обработку (команда уже выполнена).
        `False` — обработчик упал неожиданно (команда могла не выполниться): update стоит повторить."""
        parsed = parse_update(raw)
        if parsed is None:
            return True
        try:
            text = parsed.text
            if parsed.document is not None and authorize(parsed.incoming, self._app.settings) is Verdict.owner:
                text, refusal = await self._document_text(parsed.document)  # файл читается только у владельца
                if refusal is not None:
                    reply = Reply(text=esc(refusal))
                    if parsed.incoming.chat_id is not None:
                        with contextlib.suppress(TelegramError):
                            await self._deliver(parsed.incoming.chat_id, reply)
                    return True
            reply = await self._app.handle(parsed.incoming, text=text, data=parsed.data, from_file=parsed.document is not None)
        except TelegramError as exc:
            if _transient(exc):
                raise  # сеть/лимит Telegram при чтении файла — не ошибка обработчика: update остаётся неподтверждённым
            log.error("бот: update %s не обработан (%s)", parsed.incoming.update_id, exc.code)
            return False
        except Exception as exc:  # noqa: BLE001 — один update не должен остановить бота; значения в лог не идут
            log.error("бот: update %s не обработан (%s)", parsed.incoming.update_id, type(exc).__name__)
            return False
        if reply.delete_input and parsed.incoming.chat_id is not None and parsed.message_id is not None:
            try:
                await self._api.delete(parsed.incoming.chat_id, parsed.message_id)
            except TelegramError:
                reply = dataclasses.replace(reply, text=reply.text + "\n⚠ Не удалось удалить ваше сообщение — удалите его вручную: в нём мог быть секрет.")
        if reply.silent and not reply.text:
            return True  # чужой или подделка: ответа нет вовсе, даже на нажатие
        chat_id = parsed.incoming.chat_id
        try:
            if parsed.callback_id is not None:
                try:
                    await self._api.answer_callback(parsed.callback_id, reply.toast)
                except TelegramError as exc:  # «запрос слишком старый» не должен глушить сам ответ
                    log.warning("бот: ответ на нажатие %s не доставлен (%s)", parsed.incoming.update_id, exc.code)
            if reply.text and chat_id is not None:
                if parsed.callback_id is not None and parsed.message_id is not None and len(reply.text) <= MESSAGE_LIMIT and not reply.silent:
                    try:
                        await self._api.edit(chat_id, parsed.message_id, reply.text, reply.rows)
                        return True
                    except TelegramError as exc:
                        if exc.code == "http_400":
                            return True  # «не изменилось»: на экране уже этот текст
                        log.info("бот: правка сообщения не удалась (%s), отправляю новым", exc.code)
                await self._deliver_with_retry(chat_id, reply)
        except TelegramError as exc:
            log.warning("бот: ответ на update %s не доставлен (%s)", parsed.incoming.update_id, exc.code)
        return True

    async def _deliver_with_retry(self, chat_id: int, reply: Reply) -> None:
        """Команда уже выполнена, повторяется только отправка ответа (при сетевом сбое или лимите Telegram), не действие."""
        for attempt, delay in enumerate((*REPLY_RETRY_DELAYS, None)):
            try:
                await self._deliver(chat_id, reply)
                return
            except TelegramError as exc:
                if delay is None or not _transient(exc):
                    raise
                log.info("бот: ответ не отправлен (%s), попытка %d", exc.code, attempt + 2)
                await asyncio.sleep(max(delay, exc.retry_after or 0.0))

    async def poll_once(self, *, poll_seconds: int = POLL_TIMEOUT) -> int:
        """Подтверждает (двигает offset) только обработанное. Update, на котором обработчик упал неожиданно, повторяется до
        `MAX_RETRIES` раз, затем пропускается с записью в лог (не вечная петля); порядок update'ов не нарушается. Временный сбой
        Telegram при чтении файла (сеть, лимит, 5xx) попыток не расходует: исключение уходит в `run()`, который ждёт и повторяет."""
        updates = await self._api.get_updates(self.offset, poll_seconds=poll_seconds)
        for raw in updates:
            update_id = raw.get("update_id")
            if not await self.process(raw):
                failures = self._failures.get(update_id, 0) + 1 if isinstance(update_id, int) else MAX_RETRIES
                if failures < MAX_RETRIES:
                    self._failures[update_id] = failures
                    break  # тот же update придёт снова, следующие — после него
                log.error("бот: update %s пропущен после повторов", update_id)
            if isinstance(update_id, int):
                self._failures.pop(update_id, None)
                self.offset = update_id + 1
        return len(updates)

    async def run(self) -> None:
        delay = 1.0
        log.info("бот: опрос Telegram запущен")
        while not self._stop.is_set():
            try:
                await self.poll_once()
                delay = 1.0
            except TelegramError as exc:
                wait = exc.retry_after if exc.retry_after is not None else delay
                log.warning("бот: опрос не удался (%s), повтор через %.0f с", exc.code, wait)
                delay = min(delay * 2, self._backoff_max)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), min(wait, self._backoff_max))

    def stop(self) -> None:
        self._stop.set()
