"""P32: worker с fallback-цепочкой моделей из настроек.

Обёртка над ``services.roy_worker.Worker``: штатное поведение не меняется, кроме
двух случаев — агент завершился без REPORT, а хвост его лога похож на отказ
модели (404 / model not found / unsupported model) либо на исчерпанную квоту /
непринятый ключ провайдера. Тогда задача перезапускается на следующей модели из
``roy_settings.models`` (и хвоста ``conductor_settings.fallback_models``).
Если запасных нет — по умолчанию повторяется та же модель (не больше
``max_same_model_retries`` раз); квота/авторизация той же модели не повторяют
никогда и уводят только на другой провайдер (L8-QUOTA-CLASS).

Подключение — одна строка в ``services/roy_worker.py::main``::

    from swarmdeck.services.roy_worker_fallback import ModelFallbackWorker
    ...
    worker = ModelFallbackWorker(config)   # вместо Worker(config)

Порядок моделей в этом модуле не хардкодится: он приходит с node-token
endpoint'а ``GET /api/roy/model-chain`` (см. ``api/routes/roy_model_chain.py``).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from swarmdeck.services.model_fallback import (
    ModelDecision,
    decide_after_exit,
    fetch_model_chain,
    is_model_error,
    read_log_tail,
)
from swarmdeck.services.provider_errors import classify_provider_log
from swarmdeck.services.roy_worker import ActiveJob, RoyApi, Worker, load_token_file

log = logging.getLogger("swarmdeck.roy_worker")

ChainLoader = Callable[[], Awaitable[list[str]]]


class ModelFallbackWorker(Worker):
    """Worker, который при ошибке модели уходит на следующую модель из настроек."""

    def __init__(
        self,
        *args,
        chain_loader: ChainLoader | None = None,
        max_same_model_retries: int = 1,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._chain_loader = chain_loader or self._load_chain_from_master
        self._max_same_model_retries = max(0, int(max_same_model_retries))
        # Цепочка на job_id: настройки читаются один раз за попытку, смена
        # настроек владельцем подхватывается следующей задачей.
        self._chains: dict[str, list[str]] = {}

    async def _load_chain_from_master(self) -> list[str]:
        token_path = self.config.token_file
        if not token_path:
            return []
        token = await asyncio.to_thread(load_token_file, token_path)
        return await fetch_model_chain(
            self.config.api_base,
            token,
            timeout=self.config.api_timeout_sec,
        )

    async def _configured_models(self, job: ActiveJob) -> list[str]:
        cached = self._chains.get(job.job_id)
        if cached is not None:
            return cached
        try:
            configured = await self._chain_loader()
        except Exception as exc:  # noqa: BLE001 — сбой настроек не должен ронять worker
            log.warning("не удалось прочитать fallback-цепочку: %s", type(exc).__name__)
            configured = []
        models = [name for name in (configured or []) if isinstance(name, str) and name.strip()]
        self._chains[job.job_id] = models
        return models

    async def _decide(self, job: ActiveJob) -> ModelDecision:
        tail = read_log_tail(job.log_file)
        if not is_model_error(tail) and classify_provider_log(tail) is None:
            return ModelDecision(None, "give_up", "not_model_error")
        configured = await self._configured_models(job)
        return decide_after_exit(
            job.model,
            configured,
            tail,
            restarts=job.restarts,
            max_same_model_retries=self._max_same_model_retries,
        )

    # Причины, при которых агент уже не работает и его лог можно проверить на отказ модели.
    # `launch_failed` — провайдер ответил 503 «upstream channel temporarily unavailable» ещё до
    # первого шага: агент умер на старте, но причина в модели, а не в песочнице/окружении.
    # Решение всё равно остаётся за текстом лога (`is_model_error`), поэтому прочие падения
    # запуска по-прежнему не приводят к смене модели.
    _MODEL_CHECK_REASONS = ("exit_without_report", "no_progress", "launch_failed")

    async def _fail(self, api: RoyApi, job: ActiveJob, reason: str) -> None:
        """Перехватываем «вышел без отчёта»/«нет прогресса»: остальные причины — как раньше."""
        if reason in self._MODEL_CHECK_REASONS:
            decision = await self._decide(job)
            if decision.model is not None:
                previous_restarts = job.restarts
                job.model = decision.model
                log.warning(
                    "задача %s: %s, перезапуск на модели %s (%s)",
                    job.job_id,
                    decision.reason,
                    decision.model,
                    decision.action,
                )
                await self._restart(api, job)
                if decision.action == "fallback":
                    # Переход по цепочке — не «зависание»: не тратим бюджет watchdog.
                    job.restarts = previous_restarts
                return
            if decision.reason == "fallback_exhausted":
                reason = "model_fallback_exhausted"
        self._chains.pop(job.job_id, None)
        await super()._fail(api, job, reason)

    async def _complete(self, api: RoyApi, job: ActiveJob) -> None:
        try:
            await super()._complete(api, job)
        finally:
            self._chains.pop(job.job_id, None)

    async def _abandon(self, job: ActiveJob, reason: str) -> None:
        try:
            await super()._abandon(job, reason)
        finally:
            self._chains.pop(job.job_id, None)
