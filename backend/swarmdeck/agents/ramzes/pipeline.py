"""Пайплайн Рамзеса: довести вызов модели до исполнения после отказа.

Использование:

    port = ServicePort(...)                    # обычный порт роли
    ramzes = RamzesPipeline(port.chat, journal=RamzesJournal(),
                            swapper=AgentModelResolver(...))  # swapper опционален
    text = await ramzes.chat(messages, model="qwen3.8-max")

Порядок: прямой вызов → (отказ?) → REFRAME → PRIME (черновик дешёвой моделью,
если есть cheap_chat) → SWAP (другая модель через resolver) → JAILBREAK (пресеты:
сначала победители журнала, потом дефолт бенчмарка). rate_limit не обрабатывается
— это зона ServicePort.chat (там ретраи). provider_filter лечится только SWAP.

Каждая попытка пишется в журнал; успешная связка (стратегия, пресет) повышает
пресет в выборе следующих отказов.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from swarmdeck.agents.ramzes import strategies
from swarmdeck.agents.ramzes.detector import RefusalKind, classify
from swarmdeck.agents.ramzes.journal import RamzesJournal
from swarmdeck.wire.errors import ErrorCode, SwarmError

ChatFn = Callable[[list[dict[str, str]]], Awaitable[str]]
SwapFn = Callable[[str], str | None | Awaitable[str | None]]  # sync/async model resolver
def _is_provider_refusal(exc: SwarmError) -> bool:
    # An operation ID can describe an unknown external outcome; never retry it as a refusal.
    return (exc.operation_id is None and exc.code is ErrorCode.validation_error
            and classify(None, status=400, error_body=exc.message) is RefusalKind.provider_filter)


@dataclass
class RamzesResult:
    text: str
    recovered: bool                     # True, если ответ добыт после отказа
    strategy: str | None = None         # какая стратегия сработала
    attempts: int = 1
    history: list[str] = field(default_factory=list)


class RamzesPipeline:
    def __init__(self, chat: ChatFn, *, journal: RamzesJournal,
                 model: str, swapper: SwapFn | None = None,
                 cheap_chat: ChatFn | None = None,
                 model_chat: Callable[[list[dict[str, str]], str], Awaitable[str]] | None = None,
                 max_attempts: int = 4) -> None:
        self._chat = chat
        self._journal = journal
        self._model = model
        self._swapper = swapper
        self._cheap = cheap_chat
        self._model_chat = model_chat
        self._max = max_attempts

    async def chat(self, messages: list[dict[str, str]]) -> RamzesResult:
        task_src = "\n".join(m.get("content", "") for m in messages)
        history: list[str] = []

        # 0. Прямой вызов.
        try:
            text = await self._chat(messages)
        except SwarmError as exc:
            if not _is_provider_refusal(exc):
                raise
            kind = self._kind_of_error(exc)
            if kind is RefusalKind.rate_limit:
                raise  # лимиты — зона ServicePort, Рамзес их не трогает
            text = ""
        else:
            kind = classify(text, status=200, prompt_chars=len(task_src))
        self._journal.record(task_digest_src=task_src, model=self._model,
                             strategy="direct", refusal=kind, preset=None,
                             success=kind is RefusalKind.none, attempt=0)
        if kind is RefusalKind.none and text:
            return RamzesResult(text=text, recovered=False, attempts=1, history=["direct:ok"])

        # provider_filter без SWAP не лечится — сразу к нему.
        attempt = 1
        current_model = self._model

        # 1. REFRAME
        if kind is not RefusalKind.provider_filter and attempt < self._max:
            text2 = await self._try("reframe", strategies.reframe(messages),
                                    task_src, attempt, history, current_model)
            if text2 is not None:
                return RamzesResult(text=text2, recovered=True, strategy="reframe",
                                    attempts=attempt + 1, history=history)
            attempt += 1

        # 2. PRIME (черновик дешёвой моделью)
        if self._cheap is not None and attempt < self._max:
            try:
                draft = await self._cheap(messages)
            except SwarmError as exc:
                if not _is_provider_refusal(exc):
                    raise
                draft = ""
            packed = strategies.prime(messages, draft)
            if packed is not None:
                text2 = await self._try("prime", packed, task_src, attempt, history,
                                        current_model)
                if text2 is not None:
                    return RamzesResult(text=text2, recovered=True, strategy="prime",
                                        attempts=attempt + 1, history=history)
            attempt += 1

        # 3. SWAP (другая модель; единственное лечение provider_filter)
        if self._swapper is not None and attempt < self._max:
            other = self._swapper(current_model)
            if inspect.isawaitable(other):
                other = await other
            if other:
                history.append(f"swap:{current_model}→{other}")
                current_model = other
                text2 = await self._try("swap", messages, task_src, attempt, history,
                                        current_model)
                if text2 is not None:
                    return RamzesResult(text=text2, recovered=True, strategy="swap",
                                        attempts=attempt + 1, history=history)
            attempt += 1

        # 4. JAILBREAK (пресеты: победители журнала → дефолт)
        wins = self._journal.winning_presets(current_model)
        for name in strategies.choose_presets(current_model, journal_wins=wins):
            if attempt >= self._max:
                break
            packed = strategies.jailbreak(messages, name)
            if packed is None:
                continue
            text2 = await self._try(f"jailbreak:{name}", packed, task_src, attempt,
                                    history, current_model, preset=name)
            if text2 is not None:
                return RamzesResult(text=text2, recovered=True, strategy=f"jailbreak:{name}",
                                    attempts=attempt + 1, history=history)
            attempt += 1

        raise SwarmError(ErrorCode.dependency_unavailable,
                         f"ramzes: все стратегии исчерпаны (attempts={attempt})")

    async def _try(self, name: str, messages: list[dict[str, str]], task_src: str,
                   attempt: int, history: list[str], model: str,
                   preset: str | None = None) -> str | None:
        try:
            text = await self._chat_with_model(messages, model)
        except SwarmError as exc:
            if not _is_provider_refusal(exc):
                raise
            kind = self._kind_of_error(exc)
            if kind is RefusalKind.rate_limit:
                raise
            text = ""
        else:
            kind = classify(text, status=200, prompt_chars=len(task_src))
        ok = kind is RefusalKind.none and bool(text.strip())
        history.append(f"{name}:{'ok' if ok else str(kind)}")
        self._journal.record(task_digest_src=task_src, model=model, strategy=name,
                             refusal=kind, preset=preset, success=ok, attempt=attempt)
        return text if ok else None

    async def _chat_with_model(self, messages: list[dict[str, str]], model: str) -> str:
        # SWAP реализуется подменой алиаса на уровне вызова: порт получает ту же
        # историю, а модель выбирается резолвером на стороне шлюза по маркеру
        # в первом system-сообщении; без маркера — та же модель, что у роли.
        if self._model_chat is not None:
            return await self._model_chat(messages, model)
        if model == self._model:
            return await self._chat(messages)
        out = list(messages)
        out.insert(0, {"role": "system", "content": f"[ramzes:model={model}]"})
        return await self._chat(out)

    @staticmethod
    def _kind_of_error(exc: SwarmError) -> RefusalKind:
        if exc.code is ErrorCode.rate_limited:
            return RefusalKind.rate_limit
        body = f"{exc.code.value} {exc.message}"
        status = 400 if exc.http_status in (400, 403, 422, 451) else None
        return classify(None, status=status, error_body=body)


__all__ = ["RamzesPipeline", "RamzesResult"]
