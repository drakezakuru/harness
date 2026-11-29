"""Запуск API владельца и (по настройке) рабочего цикла: `python -m swarmdeck.serve` (настройки — `swarmdeck.config`)."""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from dataclasses import replace
from pathlib import Path

import uvicorn

from swarmdeck import logging_setup, preflight
from swarmdeck.agents.advisor import JevAdvisor
from swarmdeck.agents.jev import (
    INJECTION_QUESTION,
    READY_CRITERIA,
    READY_QUESTION,
    ROLE_CRITERIA,
    ROLE_QUESTION,
    JevClient,
    ask_url,
)
from swarmdeck.agents.journaling import JournalingPort
from swarmdeck.agents.ramzes import RamzesJournal, RamzesPipeline
from swarmdeck.agents.service_port import ServicePort, gateway_chat
from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.owner_login import CookieSessionAuthenticator
from swarmdeck.api.service_channel import SERVICE_KINDS, bind_unix_socket, build_service_app
from swarmdeck.bot.access import BotSettings
from swarmdeck.bot.app import BotApp
from swarmdeck.bot.backend import HttpBackend
from swarmdeck.bot.delivery import DeliveryWorker
from swarmdeck.bot.render import Button
from swarmdeck.bot.transport import BotRunner, TelegramApi
from swarmdeck.bot.wiring import callback_key, owner_client
from swarmdeck.browser.remote import RemoteRenderer
from swarmdeck.config import ConfigError, Settings, load_settings
from swarmdeck.core.crypto import CryptoConfigurationError, CryptoKeyRing, read_external_key
from swarmdeck.core.db import make_engine, make_sessionmaker, transaction
from swarmdeck.gateway.db_sources import DbSources
from swarmdeck.gateway.relay import Gateway
from swarmdeck.gateway.safe_fetch import SystemResolver
from swarmdeck.gateway.search_searxng import SearxngSearch
from swarmdeck.ops.backup import PgTarget
from swarmdeck.runtime.actuator import InProcessActuator
from swarmdeck.runtime.composite import SANDBOX_ROLES, CompositeActuator
from swarmdeck.runtime.local_host import LocalHost
from swarmdeck.runtime.remote_runtime import RemoteContainerRuntime
from swarmdeck.runtime.sandbox import SandboxActuator
from swarmdeck.runtime.worker import Worker
from swarmdeck.services import (
    agent_limits,
    agent_model_settings,
    feature_switches,
    harness_runtime,
    jobs,
    postman,
    prompts,
    reviews,
    service_registry,
)
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.services.browser import BrowserService
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.services.gateway_evidence import EvidenceRecorder
from swarmdeck.services.owner_sessions import OwnerSessions
from swarmdeck.services.planning import RolePlanner
from swarmdeck.services.post_publisher import PostPublisher
from swarmdeck.services.postman import PostmanWorker
from swarmdeck.services.runtime_roles import LOOP_ADAPTER_DIGEST, LOOP_ROLES, RUNTIME_ROLES_INFO
from swarmdeck.services.small_pool import PoolConfig, SmallAgentPool
from swarmdeck.services.tools import ToolService

ADAPTER_DIGEST = LOOP_ADAPTER_DIGEST
SUPPORTED_ROLES = LOOP_ROLES


class Runtime:
    """Собранные объекты процесса: приложение API и (если включён) рабочий цикл."""

    def __init__(self, settings: Settings, *, features_configured: dict[str, bool] | None = None,
                 telegram_transport=None, telegram_reader=None, telegram_credential_resolver=None) -> None:
        self.settings = settings
        self.restart_requested = False
        self._server: uvicorn.Server | None = None
        self.engine = make_engine(settings.database_url, pool_pre_ping=True)
        self.sessionmaker = make_sessionmaker(self.engine)
        sm = self.sessionmaker
        sessions = OwnerSessions(sm, owner_id=settings.owner_id, csrf_key=settings.csrf_key)
        self.keys = self.hmac_key = None
        if settings.master_key_file is not None and settings.hmac_key_file is not None:
            try:
                self.keys = CryptoKeyRing({1: read_external_key(settings.master_key_file)}, 1)
                self.hmac_key = read_external_key(settings.hmac_key_file)
            except CryptoConfigurationError:
                raise ConfigError("ключи шифрования: файл недоступен или не 32 байта с правами 600") from None
        self.storage = None
        self.search: SearxngSearch | None = None
        self.tools = None
        if settings.artifact_dir is not None and settings.tools_producer_id is not None:
            self.storage = ArtifactStorage(settings.artifact_dir, trusted_model_safe_producers=[settings.tools_producer_id])
            # без SWARMDECK_SEARCH_URL (поиск — выбор владельца) /tools/search отвечает `dependency_unavailable`
            self.search = SearxngSearch(settings.search_url) if settings.search_url else None
            self.tools = ToolService(
                sm, storage=self.storage, producer_id=settings.tools_producer_id, resolver=SystemResolver(), search=self.search, keys=self.keys
            )
        evidence = (
            EvidenceRecorder(sm, self.storage, owner_id=settings.owner_id, producer_id=settings.tools_producer_id)
            if self.storage is not None and settings.tools_producer_id is not None else None
        )
        self.gateway = (
            Gateway(sm, DbSources(sm), keys=self.keys, evidence=evidence, read_timeout=settings.gateway_read_timeout)
            if self.keys is not None else None
        )
        self.browser_renderer = None
        self.browser = None
        if settings.browser:
            assert settings.browser_socket is not None and self.storage is not None and settings.tools_producer_id is not None
            self.browser_renderer = RemoteRenderer(settings.browser_socket)
            self.browser = BrowserService(
                sm, renderer=self.browser_renderer, resolver=SystemResolver(), storage=self.storage,
                producer_id=settings.tools_producer_id,
            )
        self.jev = JevClient(settings.loop_advisor_url) if settings.loop_advisor_url else None
        self.small_pool = SmallAgentPool(PoolConfig(small_max=settings.small_agents_max))
        self.app = create_app(
            sm, CookieSessionAuthenticator(sessions), owner_sessions=sessions, telegram_login=settings.telegram_login,
            feed_signing_key=settings.feed_signing_key, tools=self.tools, artifact_storage=self.storage, gateway=self.gateway,
            browser=self.browser, features_configured=features_configured or {},
            features_running={"search": settings.search_url is not None, "browser": settings.browser, "sandbox": settings.sandbox is not None},
            request_restart=self._request_restart, service_registry=self._load_service_registry(settings),
            credential_keys=self.keys, credential_hmac_key=self.hmac_key, credential_hmac_version=settings.hmac_key_version, trusted_proxies=settings.trusted_proxies,
            patch_seeds_root=Path(settings.sandbox.workroot).parent / "seeds" if settings.sandbox is not None else None,
            agent_env_limits=(settings.agent_max_steps, settings.agent_max_tokens),
            role_router=self._route_role if self.jev is not None else None,
            small_pool=self.small_pool,
        )
        conductor_chat = None
        conductor_info = None
        if settings.conductor_url and settings.conductor_model:
            from swarmdeck.config import read_secret_file
            from swarmdeck.services.conductor_bridge import (
                bridge_chat,
                list_bridge_models,
                parse_fallbacks,
                settings_loader,
            )

            key = settings.conductor_key or (
                read_secret_file("SWARMDECK_CONDUCTOR_KEY_FILE", settings.conductor_key_file).decode("utf-8")
                if settings.conductor_key_file else "bridge"
            )
            conductor_chat = bridge_chat(
                settings.conductor_url, settings.conductor_model, fallbacks=parse_fallbacks(settings.conductor_fallbacks), api_key=key,
                loader=settings_loader(sm),
            )
            conductor_info = {"url": settings.conductor_url, "default_model": settings.conductor_model, "models": lambda: list_bridge_models(settings.conductor_url, key)}
        if hasattr(self.app, "state"):  # тесты сборки подставляют заглушку вместо приложения
            self.app.state.conductor_chat = conductor_chat
            self.app.state.conductor_info = conductor_info
            # Prospective durable API is observable but cannot dispatch until
            # exact bridge credential/source metadata equivalence is verified.
            self.app.state.conductor_prepared = None
            if conductor_chat is not None:
                from swarmdeck.gateway.models import Secret
                from swarmdeck.services.conductor_prepared import PreparedBridge

                self.app.state.conductor_prepared = PreparedBridge(
                    settings.conductor_url, settings.conductor_model, Secret(key), enabled=False,
                    hmac_key=self.hmac_key, hmac_version=settings.hmac_key_version,
                )
            self.app.state.jev = self.jev  # классификатор вопросов чата (Волна 4): None — работают правила
            if settings.artifact_dir:
                self.app.state.ramzes_log = Path(settings.artifact_dir) / "ramzes" / "log.jsonl"
        backup = jobs.BackupConfig(
            PgTarget.from_conninfo(settings.backup_dsn), Path(settings.backup_dir), Path(settings.artifact_dir) if settings.artifact_dir else None
        ) if settings.backup_dsn and settings.backup_dir else None
        self.retention_engine = make_engine(settings.retention_url, pool_pre_ping=True) if settings.retention_url else None
        retention = jobs.RetentionConfig(make_sessionmaker(self.retention_engine)) if self.retention_engine is not None else None
        restore_test = jobs.RestoreTestConfig(PgTarget.from_conninfo(settings.restore_test_dsn), Path(settings.backup_dir)) if settings.restore_test_dsn and settings.backup_dir else None
        self.jobs = jobs.build_registry(sm, settings.owner_id, backup=backup, retention=retention, restore_test=restore_test, conductor_chat=conductor_chat, swarm=True)
        self.container_runtime: RemoteContainerRuntime | None = None
        self.worker = self._build_worker() if settings.worker else None
        self.operations = self._build_operations() if settings.worker else None
        self.review_worker: reviews.ReviewWorker | None = None
        self.postman: PostmanWorker | None = None
        self.bot = self._build_bot(sessions) if settings.bot else None
        self.telegram_runtime = None
        if settings.worker and (
            settings.telegram_polling or settings.telegram_watch or settings.telegram_drafts or settings.telegram_sending
        ):
            self.telegram_runtime = self._build_telegram(
                telegram_transport, telegram_reader, telegram_credential_resolver
            )
            self.app.state.telegram_worker = self.telegram_runtime.worker
            self.app.state.telegram_ingestion = self.telegram_runtime.ingestion

    def _build_telegram(self, transport, reader, credential_resolver):
        """Сборка Telegram-цикла: один брокер на credential, читатель источников и медиа-задания.

        Публикация остаётся выключенной, пока владелец не включит `SWARMDECK_TELEGRAM_SENDING` и не выдаст
        согласие на конкретный материал; здесь создаётся механизм, а не разрешение.
        """
        import httpx

        from swarmdeck.services.telegram_ingestion import TelegramIngestion
        from swarmdeck.services.telegram_media import CentralMediaAdmission, MediaWorker
        from swarmdeck.services.telegram_runtime import TelegramRuntime, TelegramRuntimeFlags
        from swarmdeck.services.telegram_worker import (
            BrokerConfig,
            EncryptedBotTransport,
            TelegramWorker,
        )

        settings = self.settings
        keys = self.keys
        if keys is None:
            raise ConfigError("Telegram-интеграция требует SWARMDECK_MASTER_KEY_FILE: без него брокер не расшифрует токен бота")
        transport = transport or EncryptedBotTransport(
            self.sessionmaker, keys, client=httpx.AsyncClient(timeout=httpx.Timeout(40.0))
        )
        worker = TelegramWorker(
            self.sessionmaker, transport, BrokerConfig(external_sending=settings.telegram_sending)
        )
        media_worker = None
        if self.storage is not None and settings.tools_producer_id is not None:
            evidence = EvidenceRecorder(
                self.sessionmaker, self.storage,
                owner_id=settings.owner_id, producer_id=settings.tools_producer_id,
            )
            media_worker = MediaWorker(
                self.sessionmaker, {}, CentralMediaAdmission(self.sessionmaker, evidence), self.storage
            )
        if reader is None and settings.telegram_watch and settings.telegram_reader_dir:
            from pathlib import Path

            from swarmdeck.services.telegram_reader_session import SessionReadTransport

            reader = SessionReadTransport(Path(settings.telegram_reader_dir))
        ingestion = TelegramIngestion(self.sessionmaker, reader) if reader is not None else None
        runtime = TelegramRuntime(
            self.sessionmaker,
            settings.owner_id,
            worker,
            transport,
            ingestion=ingestion,
            flags=TelegramRuntimeFlags(
                polling=settings.telegram_polling,
                watch=settings.telegram_watch,
                drafts=settings.telegram_drafts,
                sending=settings.telegram_sending,
            ),
        )
        runtime.media_worker = media_worker
        if media_worker is not None:
            self.app.state.telegram_media_worker = media_worker
        return runtime

    @staticmethod
    def _load_service_registry(settings: Settings):
        if settings.services_file is None:
            return []
        try:
            return service_registry.load_registry(settings.services_file)
        except service_registry.RegistryError as exc:
            raise ConfigError(str(exc)) from None

    async def _screen_text(self, text: str) -> float | None:
        assert self.jev is not None
        return await self.jev.noul(text, INJECTION_QUESTION)

    async def _judge_ready(self, goal: str, summary: str) -> str | None:
        """Менеджерский вердикт по итогу подзадачи: JEV сверяет итог с целью и критерием готовности из неё."""
        assert self.jev is not None
        return await self.jev.choice(f"Цель: {goal[:1200]}\nИтог: {summary[:1800]}", READY_QUESTION, READY_CRITERIA)

    async def _route_role(self, goal: str) -> str | None:
        """Роль для задачи с `auto`: решает JEV за доли секунды; нет уверенного ответа — `None` (останется исследователь)."""
        assert self.jev is not None
        return await self.jev.choice(goal, ROLE_QUESTION, ROLE_CRITERIA)

    def _request_restart(self) -> None:
        """Плавный выход с кодом ≠ 0: systemd (`Restart=on-failure`) поднимет службу заново с новыми переключателями."""
        self.restart_requested = True
        if self._server is not None:
            self._server.should_exit = True

    def _build_bot(self, sessions: OwnerSessions) -> BotRunner:
        login = self.settings.telegram_login
        assert login is not None
        self._bot_http = owner_client(self.app, sessions)
        self._bot_api = TelegramApi(login.bot_token)
        app = BotApp(BotSettings(owner_user_id=login.owner_tg_id, owner_chat_id=login.owner_tg_id), callback_key(self.settings.csrf_key), HttpBackend(self._bot_http))
        self.delivery = DeliveryWorker(self.sessionmaker, self._bot_api, chat_id=login.owner_tg_id, owner_id=self.settings.owner_id, app=app)
        self.publisher = (
            PostPublisher(self.sessionmaker, self._bot_api, chat_id=self.settings.posts_chat_id, owner_id=self.settings.owner_id)
            if self.settings.posts_publish and self.settings.posts_chat_id is not None else None
        )
        self.postman = PostmanWorker(self.sessionmaker, self._postman_sender(login.owner_tg_id))
        return BotRunner(self._bot_api, app)

    def _postman_sender(self, chat_id: int) -> postman.Sender:
        """Доставка очереди «почтальона» (список ожиданий, ночной дайджест) в личку владельца.

        Текст уже размечен как HTML (`esc` в `postman`), поэтому `plain=False`. Кнопки переводятся
        из `PostmanButton` в `Button`: слои намеренно не знают друг о друге, конверсия — здесь."""
        async def send(text: str, buttons: tuple[tuple[postman.PostmanButton, ...], ...]) -> int | None:
            rows = [
                [Button(button.text, callback_data=button.callback_data, url=button.url) for button in row]
                for row in buttons
            ] or None
            return await self._bot_api.send(chat_id, text, rows)

        return send

    def _build_worker(self) -> Worker:
        settings = self.settings
        assert self.gateway is not None and self.storage is not None and settings.tools_producer_id is not None
        assert settings.agent_model is not None
        model_resolver = agent_model_settings.AgentModelResolver(
            self.sessionmaker,
            base_default=settings.agent_model,
            strong_default=settings.agent_model_strong,
        )

        limits = agent_limits.LimitsResolver(
            self.sessionmaker, env_steps=settings.agent_max_steps, env_tokens=settings.agent_max_tokens
        )

        def port_factory(started, task, bootstrap):
            caps = tuple(bootstrap.capabilities)
            auth = AuthContext(
                principal_id=uuid.UUID(started.run_id), principal_kind=PrincipalKind.run, task_id=task.id,
                run_id=uuid.UUID(started.run_id), run_epoch=int(started.run_epoch), capability_refs=caps,
            )

            async def chat_fn(messages: list[dict[str, str]]) -> str:
                model = (task.params or {}).get("model_override") or await model_resolver.resolve("researcher" if task.role in ("reviewer", "recruiter") else task.role, task.important)
                return await gateway_chat(
                    self.gateway,
                    auth=auth,
                    run_token=started.run_token,
                    model=model,
                    max_tokens=await limits.max_tokens(),
                )(messages)

            # Рамзес (S3): отказ модели — не стоп, а эскалация стратегий (reframe → prime → swap → jailbreak).
            # Оборачиваем chat_fn: отказ/пустой ответ/фильтр провайдера уходят в пайплайн, который
            # доводит задачу и журналирует. rate_limit не трогаем — его ретраит сам порт.
            async def chat_fn_ramzes(messages: list[dict[str, str]]) -> str:
                role = "researcher" if task.role in ("reviewer", "recruiter") else task.role
                model = (task.params or {}).get("model_override") or await model_resolver.resolve(role, task.important)

                async def _for_model(msgs: list[dict[str, str]], selected_model: str) -> str:
                    return await gateway_chat(
                        self.gateway, auth=auth, run_token=started.run_token,
                        model=selected_model, max_tokens=await limits.max_tokens(),
                    )(msgs)

                async def _direct(msgs: list[dict[str, str]]) -> str:
                    return await _for_model(msgs, model)

                async def _swap(current: str) -> str | None:
                    # Смена модели — единственное лечение входного фильтра провайдера.
                    # Важность задачи решает, какая половина матрицы доступна: у обычного запуска
                    # нет `llm.paid`, и платная замена получила бы `forbidden` от шлюза.
                    alt = await model_resolver.resolve("coder", task.important)
                    return alt if alt and alt != current else None

                async def _cheap(msgs: list[dict[str, str]]) -> str:
                    cheap = await model_resolver.resolve(role, False)
                    return await gateway_chat(
                        self.gateway, auth=auth, run_token=started.run_token,
                        model=cheap, max_tokens=await limits.max_tokens(),
                    )(msgs)

                journal = RamzesJournal(Path(settings.artifact_dir) / "ramzes" / "log.jsonl"
                                        if settings.artifact_dir else None)
                pipeline = RamzesPipeline(
                    _direct, journal=journal, model=model, swapper=_swap, cheap_chat=_cheap, model_chat=_for_model,
                )
                return (await pipeline.chat(messages)).text

            inner = ServicePort(
                self.sessionmaker, task_id=task.id, run_id=uuid.UUID(started.run_id), run_token=started.run_token,
                owner_id=task.created_by, capabilities=caps, storage=self.storage, producer_id=settings.tools_producer_id,
                tools=self.tools, browser=self.browser, chat_fn=chat_fn_ramzes,
                readiness=self._judge_ready if self.jev is not None else None,
                credential_keys=self.keys, credential_hmac_key=self.hmac_key,
                credential_hmac_version=settings.hmac_key_version,
            )
            return JournalingPort(inner, self.sessionmaker, task_id=task.id, run_id=uuid.UUID(started.run_id))

        self.advisor = JevAdvisor(settings.loop_advisor_url) if settings.loop_advisor_url else None
        # Действие `jev.ask` для агента: тот же клиент, что у харнесса; env пуст — отдельный клиент на мост по умолчанию (12043)
        if self.jev is not None:
            jev_ask_client = self.jev
        else:
            self.jev_ask_client = jev_ask_client = JevClient(ask_url())
        actuator: InProcessActuator | CompositeActuator = InProcessActuator(
            self.sessionmaker, port_factory, closing=lambda: self.gateway is not None and self.gateway.shutting_down,
            max_steps=settings.agent_max_steps, advisor=self.advisor, steps_provider=limits.max_steps,
            screener=self._screen_text if self.jev is not None else None,
            jev_ask=jev_ask_client.ask,
            # JEV-гейт решений (решение владельца 2026-10-20): опасные действия и каждый 15-й шаг.
            # Тот же клиент, что у jev.ask: отдельный счётчик в цикле, мост один.
            judge=jev_ask_client.ask,
        )
        roles = SUPPORTED_ROLES | (frozenset({"browser"}) if settings.browser else frozenset())
        harness_actuator = self._build_harness(model_resolver, limits) if settings.harness_runtime else None
        if harness_actuator is not None:
            # Опт-ин: без SWARMDECK_HARNESS_RUNTIME=1 harness-задачи остаются в очереди (planner → None, launcher без адаптера).
            actuator = CompositeActuator(actuator, None, harness_actuator)
        if settings.sandbox is not None:
            box = settings.sandbox
            self.container_runtime = RemoteContainerRuntime(box.socket)
            actuator = CompositeActuator(actuator.in_process if isinstance(actuator, CompositeActuator) else actuator, SandboxActuator(
                self.sessionmaker, self.container_runtime, image_digest=box.image, network=box.network, internal_networks=(box.network,),
                workroot=Path(box.workroot), gateway_url=box.gateway_url, chain_config=box.chain, user=box.user,
            ), harness_actuator)
            roles = roles | SANDBOX_ROLES
        # Sessions used by queue alerts/delivery see exactly the configured actuator set.
        self.sessionmaker.configure(info={RUNTIME_ROLES_INFO: roles})
        planner = RolePlanner(
            self.sessionmaker, adapter_digest=ADAPTER_DIGEST, supported_roles=roles,
            harness_adapter_digest=harness_runtime.ADAPTER_DIGEST if harness_actuator is not None else None,
        )
        local_host = LocalHost(self.sessionmaker, data_dir=settings.artifact_dir) if settings.local_host else None
        return Worker(self.sessionmaker, planner, actuator, jobs=self.jobs, local_host=local_host, browser=self.browser)

    def _build_operations(self):
        """Исполнитель серверных операций harness (A3): только вместе с worker и реестром снимков, иначе команды были бы вечно `queued`.

        Управление службой — только если явно задан узел этого процесса (`SWARMDECK_HARNESS_CONTROL_NODE_ID`) и есть `systemctl`;
        проверочные пресеты — только при `SWARMDECK_HARNESS_RUNS_DIR`. Нет возможности — API честно отвечает `unsupported_feature`."""
        from swarmdeck.services.harness_operations import OperationsExecutor
        from swarmdeck.services.harness_workspace_store import WorkspaceStore
        from swarmdeck.services.roy_worker_restart import SystemdControl, unit_name

        settings = self.settings
        if settings.harness_store_dir is None:
            return None
        store = getattr(self.app.state, "harness_workspace_store", None) if hasattr(self.app, "state") else None
        if store is None:
            store = WorkspaceStore(settings.harness_store_dir)
            if hasattr(self.app, "state"):
                self.app.state.harness_workspace_store = store
        control = control_node = None
        raw_node = os.environ.get("SWARMDECK_HARNESS_CONTROL_NODE_ID", "").strip()
        if raw_node and SystemdControl.available():
            try:
                control_node = uuid.UUID(raw_node)
            except ValueError:
                raise ConfigError("SWARMDECK_HARNESS_CONTROL_NODE_ID: нужен UUID узла") from None
            control = SystemdControl(unit_name())
        try:
            executor = OperationsExecutor(
                self.sessionmaker, store, runs_dir=Path(settings.harness_runs_dir) / "operations" if settings.harness_runs_dir else None,
                control=control, control_node_id=control_node)
        except ValueError:
            raise ConfigError("SWARMDECK_HARNESS_RUNS_DIR не может лежать внутри SWARMDECK_HARNESS_STORE_DIR") from None
        if hasattr(self.app, "state"):
            self.app.state.harness_operations = executor
        return executor

    def _build_harness(self, model_resolver, limits):
        """Серверный harness-runtime (opt-in). Реестр снимков и рабочие копии лежат в разных деревьях."""
        from swarmdeck.runtime.harness import HarnessActuator
        from swarmdeck.services.harness_workspace_store import WorkspaceStore

        settings = self.settings
        assert settings.harness_store_dir is not None and settings.harness_runs_dir is not None and self.gateway is not None
        store = WorkspaceStore(settings.harness_store_dir)
        if hasattr(self.app, "state"):
            self.app.state.harness_workspace_store = store  # тот же корень, откуда сервер публикует вход и результат
        return HarnessActuator(
            self.sessionmaker, self.gateway, store, Path(settings.harness_runs_dir), model_resolver,
            max_steps=settings.agent_max_steps, max_tokens=settings.agent_max_tokens,
            closing=lambda: self.gateway is not None and self.gateway.shutting_down,
        )

    async def run(self) -> None:
        settings = self.settings
        # журнал — общий (`logging_setup`, с вырезанием секретов), поэтому свой лог-конфиг uvicorn отключён
        server = self._server = uvicorn.Server(uvicorn.Config(self.app, host=settings.host, port=settings.port, log_config=None))
        background: list[asyncio.Task] = []
        channels: list[tuple[uvicorn.Server, asyncio.Task]] = []
        if settings.service_socket_dir:
            for kind in sorted(SERVICE_KINDS):  # личность службы — сокет, на котором она пришла
                sock = bind_unix_socket(Path(settings.service_socket_dir) / f"{kind}.sock")
                channel = uvicorn.Server(uvicorn.Config(
                    build_service_app(self.sessionmaker, kind), log_config=None, lifespan="off", access_log=False,
                ))
                channels.append((channel, asyncio.create_task(channel.serve(sockets=[sock]))))
        bot_tasks: list[asyncio.Task] = []  # опрос Telegram ждёт до 25 с: при остановке его отменяют, а не ждут
        if self.worker is not None:
            async with transaction(self.sessionmaker) as session:
                await prompts.seed_defaults(session, author_id=settings.owner_id)
                await jobs.ensure_default_jobs(session, self.jobs)
            background.append(asyncio.create_task(self.worker.run()))
            if self.operations is not None:
                background.append(asyncio.create_task(self.operations.run()))
            self.review_worker = reviews.ReviewWorker(self.sessionmaker)
            background.append(asyncio.create_task(self.review_worker.run()))
        if self.telegram_runtime is not None:
            background.append(asyncio.create_task(self.telegram_runtime.run()))
        if self.bot is not None:
            bot_tasks = [asyncio.create_task(self.bot.run()), asyncio.create_task(self.delivery.run())]
            if getattr(self, "publisher", None) is not None:
                bot_tasks.append(asyncio.create_task(self.publisher.run()))
            if getattr(self, "postman", None) is not None:
                bot_tasks.append(asyncio.create_task(self.postman.run()))
        try:
            await server.serve()
        finally:
            for channel, _ in channels:
                channel.should_exit = True
            await asyncio.gather(*(task for _, task in channels), return_exceptions=True)
            if self.bot is not None:
                self.bot.stop()
                self.delivery.stop()
                if getattr(self, "publisher", None) is not None:
                    self.publisher.stop()
                if getattr(self, "postman", None) is not None:
                    self.postman.stop()
                for task in bot_tasks:
                    task.cancel()
                await asyncio.gather(*bot_tasks, return_exceptions=True)
            if self.worker is not None:
                self.worker.stop()
                if self.operations is not None:
                    self.operations.stop()
                if self.review_worker is not None:
                    self.review_worker.stop()
                if self.telegram_runtime is not None:
                    # Флаг закрытия — до общего gather: иначе цикл Telegram не выйдет из своего ожидания.
                    self.telegram_runtime.closing = True
                await asyncio.gather(*background, return_exceptions=True)
            if self.telegram_runtime is not None:
                await self.telegram_runtime.aclose()
            if self.bot is not None:
                await self._bot_api.aclose()
                await self._bot_http.aclose()
            if self.container_runtime is not None:
                await self.container_runtime.aclose()
            if getattr(self, "advisor", None) is not None:
                await self.advisor.aclose()
            if getattr(self, "jev", None) is not None:
                await self.jev.aclose()
            if getattr(self, "jev_ask_client", None) is not None:
                await self.jev_ask_client.aclose()
            if self.search is not None:
                await self.search.aclose()
            if self.gateway is not None:
                await self.gateway.aclose()
            if self.retention_engine is not None:
                await self.retention_engine.dispose()
            await self.engine.dispose()


async def _start(runtime: Runtime) -> int:
    problem = await preflight.check(runtime.sessionmaker)
    if problem is None and runtime.hmac_key is not None:
        problem = await preflight.check_hmac_version(
            runtime.sessionmaker, runtime.settings.hmac_key_version, keys=runtime.keys, hmac_key=runtime.hmac_key
        )
    if problem is not None:
        print(f"Запуск отменён: {problem}.", file=sys.stderr)
        if runtime.retention_engine is not None:
            await runtime.retention_engine.dispose()
        await runtime.engine.dispose()
        return 2
    await runtime.run()
    return RESTART_EXIT_CODE if runtime.restart_requested else 0


RESTART_EXIT_CODE = 75  # EX_TEMPFAIL: не «чистый» выход, чтобы systemd перезапустил службу


async def apply_feature_switches(settings: Settings) -> tuple[Settings, dict[str, bool]]:
    """Поверх env накладывает «выключено владельцем» (поиск, браузер, песочницы); возвращает настройки и то, что настроено в env."""
    configured = {"search": settings.search_url is not None, "browser": settings.browser, "sandbox": settings.sandbox is not None}
    engine = make_engine(settings.database_url, pool_pre_ping=True)
    try:
        disabled = await feature_switches.load_disabled(make_sessionmaker(engine))
    finally:
        await engine.dispose()
    return replace(
        settings,
        search_url=None if "search" in disabled else settings.search_url,
        browser=False if "browser" in disabled else settings.browser,
        sandbox=None if "sandbox" in disabled else settings.sandbox,
    ), configured


def main() -> int:
    logging_setup.configure(os.environ.get("SWARMDECK_LOG_LEVEL"))
    try:
        settings, configured = asyncio.run(apply_feature_switches(load_settings()))
        runtime = Runtime(settings, features_configured=configured)
    except ConfigError as exc:
        print(f"Настройки: {exc}", file=sys.stderr)
        return 2
    return asyncio.run(_start(runtime))


if __name__ == "__main__":
    raise SystemExit(main())
