"""Подставной Telegram Bot API для тестов бота: очередь update'ов и журнал вызовов (без сети)."""

import json

import httpx

TOKEN = "123456:SYNTHETIC-token-value"
KEY = b"synthetic-bot-signing-key-0123456789"
OWNER_USER = OWNER_CHAT = 9001


def message(update_id, text, *, chat=OWNER_CHAT, user=OWNER_USER, chat_type="private", **extra):
    return {"update_id": update_id, "message": {"chat": {"id": chat, "type": chat_type}, "from": {"id": user, "is_bot": False}, "text": text, **extra}}


class Telegram:
    """Подставной Bot API: очередь update'ов и журнал вызовов."""

    def __init__(self, updates=()):
        self.updates = list(updates)
        self.calls: list[tuple[str, dict]] = []
        self.fail: dict[str, httpx.Response | Exception] = {}
        self.files: dict[str, bytes] = {}  # file_id → содержимое для getFile и загрузки

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith(f"/file/bot{TOKEN}/"):
            self.calls.append(("download", {"path": request.url.path.rsplit("/", 1)[1]}))
            name = request.url.path.rsplit("/", 1)[1]
            return httpx.Response(200, content=self.files[name.removeprefix("tg-")])
        method = request.url.path.rsplit("/", 1)[1]
        assert request.url.path.startswith(f"/bot{TOKEN}/")
        payload = json.loads(request.content)
        self.calls.append((method, payload))
        failure = self.fail.get(method)
        if isinstance(failure, Exception):
            raise failure
        if failure is not None:
            return failure
        if method == "getUpdates":
            offset = payload.get("offset", 0)
            return httpx.Response(200, json={"ok": True, "result": [u for u in self.updates if u["update_id"] >= offset]})
        if method == "getFile":
            return httpx.Response(200, json={"ok": True, "result": {"file_path": f"documents/tg-{payload['file_id']}"}})
        if method == "sendMessage":
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.sent("sendMessage")) + 100}})
        return httpx.Response(200, json={"ok": True, "result": True})

    def sent(self, method):
        return [p for m, p in self.calls if m == method]
