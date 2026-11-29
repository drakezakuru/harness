"""AGENT-09 / C20: журнал сессии запуска поверх любого порта агента.

Пишутся только краткие сводки (виды, размеры, ссылки на операции/артефакты) — тела запросов и ответов в журнал не попадают, секреты
отсекаются сервисом журнала. Запись «до» вызова обязательна: нет записи — нет вызова (`JournalUnavailable`).
Записи «после» вызова при сбое только логируются, чтобы не терять уже полученный результат.
"""

from __future__ import annotations

import logging
import re
import uuid
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.agents.loop import AgentPort, Observation
from swarmdeck.agents.selfcheck import kind_from_limitations
from swarmdeck.core.db import transaction
from swarmdeck.services import agent_events, journal

log = logging.getLogger("swarmdeck.journal")


def _host(url: str) -> str:
    try:
        return urlsplit(url).hostname or "?"
    except ValueError:
        return "?"


_URL = re.compile(r"https?://[^\s]+")


def _without_query(text: str) -> str:
    def strip(match: re.Match[str]) -> str:
        try:
            parts = urlsplit(match.group(0))
        except ValueError:
            return "?"
        return f"{parts.scheme}://{parts.hostname or '?'}{parts.path}"

    return _URL.sub(strip, text)


class JournalUnavailable(RuntimeError):
    """Журнал не принял запись до вызова модели или инструмента."""


class JournalingPort:
    def __init__(self, inner: AgentPort, sessionmaker: async_sessionmaker[AsyncSession], *, task_id: uuid.UUID, run_id: uuid.UUID) -> None:
        self._inner, self._sm, self._task, self._run = inner, sessionmaker, task_id, run_id
        self._session_id: uuid.UUID | None = None
        self._seq: int | None = None

    async def _write(self, kind: str, summary: str, *, operation_id: str | None = None, required: bool = False) -> None:
        try:
            async with transaction(self._sm) as session:
                if self._session_id is None:
                    self._session_id = uuid.UUID((await journal.create_session_run(session, task_id=self._task, run_id=self._run)).session_id)
                await journal.append_entry(
                    session, self._session_id, kind=kind, summary=summary[:1000], correlation_id=uuid.uuid4(), actor_run_id=self._run,
                    operation_id=None if operation_id is None else uuid.UUID(operation_id),
                )
        except Exception as exc:  # noqa: BLE001 — журнал не должен ронять запуск; факт сбоя виден в логе
            log.warning("запись журнала не удалась: %s", type(exc).__name__)
            if required:
                raise JournalUnavailable("журнал недоступен") from None

    async def _event(self, kind: str, *, tool: str | None = None, summary: str = "", payload: dict | None = None) -> None:
        if not agent_events.enabled():
            return
        try:
            async with transaction(self._sm) as session:
                if self._seq is None:
                    self._seq = await agent_events.next_seq(session, self._task)
                await agent_events.append(
                    session, task_id=self._task, seq=self._seq, kind=kind, run_id=self._run, session_id=self._session_id,
                    tool=tool, summary=summary[:1000], payload=payload,
                )
                self._seq += 1
        except Exception as exc:  # noqa: BLE001 — шаги не должны ронять запуск
            log.warning("запись шага не удалась: %s", type(exc).__name__)

    async def _close(self) -> None:
        if self._session_id is None:
            return
        try:
            async with transaction(self._sm) as session:
                await journal.finish_session_from_task(session, self._session_id)
        except Exception as exc:  # noqa: BLE001 — задача могла остаться не терминальной (ожидание): сессия закроется позже
            log.info("сессия не закрыта: %s", type(exc).__name__)

    async def heartbeat(self) -> None:
        await self._inner.heartbeat()

    async def chat(self, messages):
        await self._write("llm_request", f"запрос к модели: {len(messages)} сообщений", required=True)
        try:
            reply = await self._inner.chat(messages)
        except Exception as exc:
            await self._write("error", f"вызов модели не удался: {type(exc).__name__}")
            raise
        await self._write("llm_response", f"ответ модели: {len(reply)} символов")
        return reply

    async def _tool(self, name: str, detail: str, call) -> Observation:
        try:
            await self._write("tool_call", f"{name} {detail}", required=True)
            await self._event("tool", tool=name, summary=f"{name} {detail}")
        except JournalUnavailable:
            call.close()  # корутина инструмента не должна остаться неожидаемой
            raise
        try:
            obs = await call
        except Exception as exc:
            await self._write("error", f"{name}: {type(exc).__name__}")
            await self._event("error", tool=name, summary=f"{name}: {type(exc).__name__}")
            raise
        await self._write("tool_result", f"{name}: {len(obs.text)} символов, артефактов {len(obs.artifact_ids)}", operation_id=obs.operation_id)
        if name != "save_key":
            await self._event("output", tool=name, summary=f"{detail}: {len(obs.text)} символов", payload={"text": obs.text, "artifact_ids": list(obs.artifact_ids)})
        return obs

    async def fetch(self, url, max_chars):
        return await self._tool("fetch", _host(url), self._inner.fetch(url, max_chars))

    async def search(self, query, language, limit):
        return await self._tool("search", f"запрос {len(query)} символов", self._inner.search(query, language, limit))

    async def tool_call(self, tool, query, limit, url):
        return await self._tool("tool", f"{tool}: запрос {len(query)} символов", self._inner.tool_call(tool, query, limit, url))

    async def feed_read(self, platform, feed_id, query, limit):
        return await self._tool("feed_read", f"{platform or 'все'}, лимит {limit}", self._inner.feed_read(platform, feed_id, query, limit))

    async def telegram_action(self, kind, payload):
        return await self._tool("telegram_action", kind, self._inner.telegram_action(kind, payload))

    async def browser_navigate(self, url):
        return await self._tool("browser_navigate", _host(url), self._inner.browser_navigate(url))

    async def browser_click(self, locator):
        return await self._tool("browser_click", locator.get("kind", "locator"), self._inner.browser_click(locator))

    async def browser_type(self, locator, text):
        return await self._tool("browser_type", locator.get("kind", "locator"), self._inner.browser_type(locator, text))

    async def browser_extract(self, max_chars):
        return await self._tool("browser_extract", f"до {max_chars} символов", self._inner.browser_extract(max_chars))

    async def browser_screenshot(self):
        return await self._tool("browser_screenshot", "screenshot", self._inner.browser_screenshot())

    async def browser_download(self, locator):
        return await self._tool("browser_download", locator.get("kind", "locator"), self._inner.browser_download(locator))

    async def read_file(self, path, max_chars, *, root, offset=0, max_result_size_chars=0, execution_timeout=0.0):
        return await self._tool(
            "read_file", f"{path}, до {max_chars} знаков, сдвиг {offset}",
            self._inner.read_file(
                path, max_chars, root=root, offset=offset,
                max_result_size_chars=max_result_size_chars, execution_timeout=execution_timeout,
            ),
        )

    async def write_file(self, path, content, *, root):
        return await self._tool("write_file", f"{path}, {len(content)} знаков", self._inner.write_file(path, content, root=root))

    async def edit_file(self, path, old, new, *, root):
        return await self._tool(
            "edit_file", f"{path}, {len(old)}→{len(new)} знаков", self._inner.edit_file(path, old, new, root=root)
        )

    async def patch(self, path, hunks, *, root):
        return await self._tool("patch", f"{path}, замен {len(hunks)}", self._inner.patch(path, hunks, root=root))

    async def bash(self, command, timeout_sec, *, root, max_result_size_chars=0, execution_timeout=0.0):
        return await self._tool(
            "bash", f"{timeout_sec} с, {len(command)} знаков (текст команды не пишется в журнал)",
            self._inner.bash(
                command, timeout_sec, root=root,
                max_result_size_chars=max_result_size_chars, execution_timeout=execution_timeout,
            ),
        )

    async def list_dir(self, path, max_entries, *, root, max_result_size_chars=0, execution_timeout=0.0):
        return await self._tool(
            "list_dir", f"{path}, до {max_entries} записей",
            self._inner.list_dir(
                path, max_entries, root=root,
                max_result_size_chars=max_result_size_chars, execution_timeout=execution_timeout,
            ),
        )

    async def search_files(self, pattern, path, max_results, *, root, max_result_size_chars=0, execution_timeout=0.0):
        return await self._tool(
            "search_files", f"{path}, шаблон {len(pattern)} знаков",
            self._inner.search_files(
                pattern, path, max_results, root=root,
                max_result_size_chars=max_result_size_chars, execution_timeout=execution_timeout,
            ),
        )

    async def skills_view(self, name, max_chars, *, root, max_result_size_chars=0, execution_timeout=0.0):
        return await self._tool(
            "skills_view", f"{name}, до {max_chars} знаков",
            self._inner.skills_view(
                name, max_chars, root=root,
                max_result_size_chars=max_result_size_chars, execution_timeout=execution_timeout,
            ),
        )

    async def memory_note(self, note, *, root):
        return await self._tool("memory_note", f"{len(note)} знаков", self._inner.memory_note(note, root=root))

    async def draft_finding(self, terms, evidence_ids, expires_text, credentials_in_post, is_referral=False):
        return await self._tool(
            "draft_finding", f"доказательств {len(evidence_ids)}",
            self._inner.draft_finding(terms, evidence_ids, expires_text, credentials_in_post, is_referral),
        )

    async def save_key(self, service, secret, label, login, endpoint):
        mask = secret[-4:] if isinstance(secret, str) and len(secret) >= 4 else "***"
        return await self._tool(
            "save_key", f"{service} маска {mask}",
            self._inner.save_key(service, secret, label, login, endpoint),
        )

    async def report_update(self, service_id, offer_kind, plan_ref, campaign_ref, kind, note, evidence_ids):
        return await self._tool(
            "report_update", f"{kind}, доказательств {len(evidence_ids)}",
            self._inner.report_update(service_id, offer_kind, plan_ref, campaign_ref, kind, note, evidence_ids),
        )

    async def spawn(self, role, goal, request_key):
        child = await self._inner.spawn(role, goal, request_key)
        await self._write("decision", f"создана подзадача {role}: {child}")
        await self._event("step", summary=f"подзадача {role}", payload={"child_task_id": str(child), "role": role})
        return child

    async def wait_children(self, child_ids, checkpoint):
        await self._write("checkpoint", f"чекпоинт перед ожиданием {len(child_ids)} подзадач")
        await self._event("status", summary=f"ожидание подзадач: {len(child_ids)}", payload={"child_task_ids": [str(c) for c in child_ids]})
        await self._inner.wait_children(child_ids, checkpoint)

    async def ask(self, question, choices, checkpoint):
        await self._write("checkpoint", "чекпоинт перед вопросом владельцу")
        await self._inner.ask(question, choices, checkpoint)

    async def record_event(self, kind: str, payload: dict) -> None:
        payload = {**payload, "action": _without_query(str(payload["action"]))}
        text = f"{kind} #{payload['seq']} {payload['action']} hash={payload['hash']}" + (f" -> {payload['status']}" if "status" in payload else "")
        await self._write("decision", text, required=kind == "step_intent")
        await self._event("step", summary=text, payload=dict(payload))

    async def finish(self, outcome, summary, limitations, artifact_ids):
        kind = kind_from_limitations(limitations)
        head = f"завершение: {outcome}" + (f" ({kind})" if kind else "")
        await self._write("decision", head)
        await self._event("status", summary=head, payload={"outcome": outcome, **({"failure_kind": kind} if kind else {})})
        await self._inner.finish(outcome, summary, limitations, artifact_ids)
        await self._close()

    async def load_checkpoint(self, artifact_id):
        return await self._inner.load_checkpoint(artifact_id)

    async def resume_note(self):
        return await self._inner.resume_note()

    async def steer_note(self) -> str | None:
        # Like resume_note, this is input data, not a tool/model effect. Keep the
        # private text out of the journal; delivery evidence belongs to the queue.
        steer = getattr(self._inner, "steer_note", None)
        return await steer() if steer is not None else None
