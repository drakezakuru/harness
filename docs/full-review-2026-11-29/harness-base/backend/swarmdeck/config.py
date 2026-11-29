"""Настройки процесса API из окружения. Секреты — только файлы с правами 600; в окружении лежат пути, не значения."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import stat
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from swarmdeck.services.telegram_login import TelegramLoginConfig


class ConfigError(Exception):
    """Сообщение называет переменную, но не значение."""


def read_secret_file(name: str, path: str) -> bytes:
    file = Path(path)
    try:
        info = file.stat()
    except OSError:
        raise ConfigError(f"{name}: файл недоступен") from None
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise ConfigError(f"{name}: файл должен быть обычным и с правами 600")
    value = file.read_bytes().strip()
    if not value:
        raise ConfigError(f"{name}: файл пуст")
    return value


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name}: не задана")
    return value


@dataclass(frozen=True)
class SandboxSettings:
    socket: str
    image: str  # name@sha256:…
    workroot: str
    network: str
    gateway_url: str
    chain: dict  # команды CLI-цепочки владельца (без секретов)
    user: str  # numeric uid:gid владельца рабочих каталогов (пользователь службы)


@dataclass(frozen=True)
class Settings:
    database_url: str
    owner_id: uuid.UUID
    csrf_key: bytes
    feed_signing_key: bytes
    telegram_login: TelegramLoginConfig | None
    worker: bool
    local_host: bool  # SWARMDECK_LOCAL_HOST=1: режим «без hostctl» для ролей без песочницы
    bot: bool
    search_url: str | None  # SearXNG владельца; пусто — поиск не подключён
    backup_dir: str | None
    backup_dsn: str | None  # libpq conninfo роли backup; секрет, только из файла 600
    retention_url: str | None  # URL (asyncpg) логина роли retention; секрет, только из файла 600
    trusted_proxies: tuple[str, ...]  # адреса обратных прокси, чьему X-Forwarded-For верим (пусто — не верим никому)
    restore_test_dsn: str | None  # libpq conninfo роли с CREATEDB для еженедельной проверки восстановления; секрет, файл 600
    agent_model: str | None
    agent_max_steps: int  # страховка от зацикливания агента, не рабочее ограничение
    agent_max_tokens: int  # предел ответа модели агента; у «думающих» моделей рассуждения входят в предел
    small_agents_max: int  # SMALL_AGENTS_MAX: потолок одновременных малых in-process агентов (1..64)
    master_key_file: str | None
    hmac_key_file: str | None
    hmac_key_version: int  # версия ключа отпечатков секретов (ротация — python -m swarmdeck.rotate_hmac)
    artifact_dir: str | None
    tools_producer_id: uuid.UUID | None
    service_socket_dir: str | None  # SWARMDECK_SERVICE_SOCKET_DIR: канал служб (hostctl) на Unix-сокетах; пусто — канала нет
    sandbox: SandboxSettings | None  # песочницы coder через службу хоста; None — роль coder не исполняется
    browser: bool
    browser_socket: str | None
    host: str
    port: int
    services_file: str | None = None  # SWARMDECK_SERVICES_FILE: реестр служб и мостов для экрана «Службы» (JSON)
    agent_model_strong: str | None = None  # SWARMDECK_AGENT_MODEL_STRONG: модель для задач с пометкой «важная»; пусто — как agent_model

    loop_advisor_url: str | None = None  # SWARMDECK_LOOP_ADVISOR_URL: мост JEV для совета «продолжать ли»; пусто — советов нет
    telegram_polling: bool = False
    telegram_watch: bool = False
    telegram_reader_dir: str | None = None  # SWARMDECK_TELEGRAM_READER_DIR: каталог с reader.session и api.env
    telegram_drafts: bool = False
    telegram_sending: bool = False
    posts_publish: bool = False  # SWARMDECK_POSTS_PUBLISH=1: отправка одобренных постов в канал SWARMDECK_POSTS_CHAT_ID
    posts_chat_id: int | None = None
    conductor_url: str | None = None  # SWARMDECK_CONDUCTOR_URL: OpenAI-совместимый мост для Главного (чат idealswarm); пусто — чат недоступен
    conductor_model: str | None = None  # SWARMDECK_CONDUCTOR_MODEL
    conductor_key_file: str | None = None  # SWARMDECK_CONDUCTOR_KEY_FILE: ключ моста Главного (файл, права 600)
    conductor_key: str | None = None  # прочитанный на этапе load_settings ключ моста Главного (в __repr__ не входит)
    conductor_fallbacks: str = ""  # SWARMDECK_CONDUCTOR_FALLBACKS: запасные мосты `url|model,url|model`
    lolz_reader_dir: str | None = None  # SWARMDECK_LOLZ_READER_DIR: каталог с lolz_api.token (форум, только чтение)
    harness_store_dir: str | None = None  # SWARMDECK_HARNESS_STORE_DIR: корень реестра рабочих снимков и результатов harness (абсолютный)
    harness_runs_dir: str | None = None  # SWARMDECK_HARNESS_RUNS_DIR: рабочие копии запусков (вне корня реестра)
    harness_runtime: bool = False  # SWARMDECK_HARNESS_RUNTIME=1: исполнять harness-задачи на сервере (opt-in; по умолчанию они ждут в очереди)
    gateway_read_timeout: float = 120.0  # SWARMDECK_GATEWAY_READ_TIMEOUT: чтение ответа модели; «думающим» моделям нужен запас на рассуждения

    def __repr__(self) -> str:  # ни ключей, ни DSN в логах
        return f"Settings(owner_id={self.owner_id}, host={self.host}, port={self.port})"


def _advisor_url(env: Mapping[str, str]) -> str | None:
    value = env.get("SWARMDECK_LOOP_ADVISOR_URL", "").strip()
    if not value:
        return None
    from swarmdeck.agents.advisor import advisor_url

    try:
        return advisor_url(value)
    except ValueError as exc:
        raise ConfigError(f"SWARMDECK_LOOP_ADVISOR_URL: {exc}") from None


_IMAGE_RE = re.compile(r"[a-z0-9][a-z0-9._/:-]{0,200}@sha256:[0-9a-f]{64}")


def _load_sandbox(env: Mapping[str, str]) -> SandboxSettings | None:
    socket_path = env.get("SWARMDECK_SANDBOX_SOCKET", "").strip()
    if not socket_path:
        return None
    image = env.get("SWARMDECK_SANDBOX_IMAGE", "").strip()
    workroot = env.get("SWARMDECK_SANDBOX_WORKROOT", "").strip()
    chain_file = env.get("SWARMDECK_SANDBOX_CHAIN_FILE", "").strip()
    if not _IMAGE_RE.fullmatch(image):
        raise ConfigError("SWARMDECK_SANDBOX_IMAGE: нужен образ с дайджестом (имя@sha256:…)")
    if not workroot.startswith("/") or not chain_file:
        raise ConfigError("SWARMDECK_SANDBOX_WORKROOT (абсолютный путь) и SWARMDECK_SANDBOX_CHAIN_FILE задаются вместе с SWARMDECK_SANDBOX_SOCKET")
    try:
        chain = json.loads(Path(chain_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ConfigError("SWARMDECK_SANDBOX_CHAIN_FILE: файл недоступен или не JSON") from None
    if not isinstance(chain, dict):
        raise ConfigError("SWARMDECK_SANDBOX_CHAIN_FILE: ожидается объект с командами CLI")
    user = env.get("SWARMDECK_SANDBOX_USER", "").strip() or f"{os.getuid()}:{os.getgid()}"
    if not re.fullmatch(r"[1-9][0-9]*(:[0-9]+)?", user):
        raise ConfigError("SWARMDECK_SANDBOX_USER: нужен числовой не-root uid[:gid]")
    return SandboxSettings(
        socket=socket_path, image=image, workroot=workroot, network=env.get("SWARMDECK_SANDBOX_NETWORK", "swarmdeck-agents").strip(),
        gateway_url=env.get("SWARMDECK_SANDBOX_GATEWAY_URL", "http://172.30.0.1:8100").strip(), chain=chain, user=user,
    )


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    try:
        owner_id = uuid.UUID(_required(env, "SWARMDECK_OWNER_ID"))
    except ValueError:
        raise ConfigError("SWARMDECK_OWNER_ID: не UUID") from None
    csrf_key = read_secret_file("SWARMDECK_CSRF_KEY_FILE", _required(env, "SWARMDECK_CSRF_KEY_FILE"))
    feed_key = read_secret_file("SWARMDECK_FEED_KEY_FILE", _required(env, "SWARMDECK_FEED_KEY_FILE"))
    if len(csrf_key) < 32 or len(feed_key) < 32:
        raise ConfigError("ключи: нужно не меньше 32 байт")
    if csrf_key == feed_key:
        raise ConfigError("ключи CSRF и ленты должны различаться")
    telegram = None
    token_file = env.get("SWARMDECK_TELEGRAM_BOT_TOKEN_FILE", "").strip()
    if token_file:
        try:
            owner_tg_id = int(_required(env, "SWARMDECK_OWNER_TG_ID"))
        except ValueError:
            raise ConfigError("SWARMDECK_OWNER_TG_ID: не число") from None
        raw = read_secret_file("SWARMDECK_TELEGRAM_BOT_TOKEN_FILE", token_file)
        telegram = TelegramLoginConfig(bot_token=raw.decode("utf-8"), owner_tg_id=owner_tg_id)
    artifact_dir = env.get("SWARMDECK_ARTIFACT_DIR", "").strip() or None
    producer_raw = env.get("SWARMDECK_TOOLS_PRODUCER_ID", "").strip()
    try:
        producer = uuid.UUID(producer_raw) if producer_raw else None
    except ValueError:
        raise ConfigError("SWARMDECK_TOOLS_PRODUCER_ID: не UUID") from None
    if (artifact_dir is None) != (producer is None):
        raise ConfigError("SWARMDECK_ARTIFACT_DIR и SWARMDECK_TOOLS_PRODUCER_ID задаются вместе")
    service_socket_dir = env.get("SWARMDECK_SERVICE_SOCKET_DIR", "").strip() or None
    sandbox = _load_sandbox(env)
    worker = env.get("SWARMDECK_WORKER", "").strip() == "1"
    browser = env.get("SWARMDECK_BROWSER", "").strip() == "1"
    browser_socket = env.get("SWARMDECK_BROWSER_SOCKET", "").strip() or None
    if browser and browser_socket is None:
        raise ConfigError("SWARMDECK_BROWSER=1 требует SWARMDECK_BROWSER_SOCKET")
    if browser_socket is not None and not Path(browser_socket).is_absolute():
        raise ConfigError("SWARMDECK_BROWSER_SOCKET: нужен абсолютный путь")
    if browser and (not worker or artifact_dir is None or producer is None):
        raise ConfigError("SWARMDECK_BROWSER=1 требует SWARMDECK_WORKER=1 и каталог артефактов")
    local_host = env.get("SWARMDECK_LOCAL_HOST", "").strip() == "1"
    if local_host and not worker:
        raise ConfigError("SWARMDECK_LOCAL_HOST=1 работает только вместе с SWARMDECK_WORKER=1")
    search_url = env.get("SWARMDECK_SEARCH_URL", "").strip() or None
    if search_url is not None and not search_url.startswith(("http://", "https://")):
        raise ConfigError("SWARMDECK_SEARCH_URL: нужен адрес http(s)")
    backup_dir = env.get("SWARMDECK_BACKUP_DIR", "").strip() or None
    backup_dsn_file = env.get("SWARMDECK_BACKUP_DSN_FILE", "").strip() or None
    if (backup_dir is None) != (backup_dsn_file is None):
        raise ConfigError("SWARMDECK_BACKUP_DIR и SWARMDECK_BACKUP_DSN_FILE задаются вместе")
    backup_dsn = read_secret_file("SWARMDECK_BACKUP_DSN_FILE", backup_dsn_file).decode("utf-8") if backup_dsn_file else None
    retention_file = env.get("SWARMDECK_RETENTION_DSN_FILE", "").strip() or None
    retention_url = read_secret_file("SWARMDECK_RETENTION_DSN_FILE", retention_file).decode("utf-8") if retention_file else None
    if retention_url is not None and not retention_url.startswith("postgresql+asyncpg://"):
        raise ConfigError("SWARMDECK_RETENTION_DSN_FILE: нужен URL вида postgresql+asyncpg://…")
    restore_file = env.get("SWARMDECK_RESTORE_TEST_DSN_FILE", "").strip() or None
    restore_test_dsn = read_secret_file("SWARMDECK_RESTORE_TEST_DSN_FILE", restore_file).decode("utf-8") if restore_file else None
    if restore_test_dsn is not None and backup_dir is None:
        raise ConfigError("SWARMDECK_RESTORE_TEST_DSN_FILE требует SWARMDECK_BACKUP_DIR (проверяется последний бэкап)")
    trusted = tuple(part.strip() for part in env.get("SWARMDECK_TRUSTED_PROXIES", "").split(",") if part.strip())
    for address in trusted:
        try:
            ipaddress.ip_address(address)
        except ValueError:
            raise ConfigError("SWARMDECK_TRUSTED_PROXIES: нужны IP-адреса через запятую") from None
    bot = env.get("SWARMDECK_BOT", "").strip() == "1"
    if bot and telegram is None:
        raise ConfigError("бот (SWARMDECK_BOT=1) требует SWARMDECK_TELEGRAM_BOT_TOKEN_FILE и SWARMDECK_OWNER_TG_ID")
    agent_model = env.get("SWARMDECK_AGENT_MODEL", "").strip() or None
    try:
        agent_max_tokens = int(env.get("SWARMDECK_AGENT_MAX_TOKENS", "8192"))
    except ValueError:
        raise ConfigError("SWARMDECK_AGENT_MAX_TOKENS: не число") from None
    if not 256 <= agent_max_tokens <= 32768:
        raise ConfigError("SWARMDECK_AGENT_MAX_TOKENS: нужно число от 256 до 32768")
    try:
        agent_max_steps = int(env.get("SWARMDECK_AGENT_MAX_STEPS", "400"))
    except ValueError:
        raise ConfigError("SWARMDECK_AGENT_MAX_STEPS: не число") from None
    if not 10 <= agent_max_steps <= 5000:
        raise ConfigError("SWARMDECK_AGENT_MAX_STEPS: нужно число от 10 до 5000")
    try:
        small_agents_max = int(env.get("SWARMDECK_SMALL_AGENTS_MAX") or env.get("SMALL_AGENTS_MAX") or "30")
    except ValueError:
        raise ConfigError("SWARMDECK_SMALL_AGENTS_MAX: не число") from None
    if not 1 <= small_agents_max <= 64:
        raise ConfigError("SWARMDECK_SMALL_AGENTS_MAX: нужно число от 1 до 64")
    master_key_file = env.get("SWARMDECK_MASTER_KEY_FILE", "").strip() or None
    hmac_key_file = env.get("SWARMDECK_HMAC_KEY_FILE", "").strip() or None
    if (master_key_file is None) != (hmac_key_file is None):
        raise ConfigError("SWARMDECK_MASTER_KEY_FILE и SWARMDECK_HMAC_KEY_FILE задаются вместе")
    try:
        hmac_key_version = int(env.get("SWARMDECK_HMAC_KEY_VERSION", "1"))
    except ValueError:
        raise ConfigError("SWARMDECK_HMAC_KEY_VERSION: не число") from None
    if hmac_key_version < 1:
        raise ConfigError("SWARMDECK_HMAC_KEY_VERSION: нужно число от 1")
    harness_store_dir = env.get("SWARMDECK_HARNESS_STORE_DIR", "").strip() or None
    harness_runs_dir = env.get("SWARMDECK_HARNESS_RUNS_DIR", "").strip() or None
    harness_runtime = env.get("SWARMDECK_HARNESS_RUNTIME", "").strip() == "1"
    for name, value in (("SWARMDECK_HARNESS_STORE_DIR", harness_store_dir), ("SWARMDECK_HARNESS_RUNS_DIR", harness_runs_dir)):
        if value is not None and not os.path.isabs(value):
            raise ConfigError(f"{name}: нужен абсолютный путь")
    if harness_runtime:
        if not worker or harness_store_dir is None or harness_runs_dir is None:
            raise ConfigError("SWARMDECK_HARNESS_RUNTIME=1 требует SWARMDECK_WORKER=1, SWARMDECK_HARNESS_STORE_DIR и SWARMDECK_HARNESS_RUNS_DIR")
        if os.path.realpath(harness_runs_dir) == os.path.realpath(harness_store_dir) or os.path.realpath(harness_runs_dir).startswith(
                os.path.realpath(harness_store_dir) + os.sep):
            raise ConfigError("SWARMDECK_HARNESS_RUNS_DIR не может лежать внутри SWARMDECK_HARNESS_STORE_DIR")
    if sandbox is not None and (not worker or local_host):
        raise ConfigError("песочницы (SWARMDECK_SANDBOX_*) работают с SWARMDECK_WORKER=1 и без SWARMDECK_LOCAL_HOST")
    if worker and (agent_model is None or master_key_file is None or artifact_dir is None):
        raise ConfigError("рабочий цикл (SWARMDECK_WORKER=1) требует SWARMDECK_AGENT_MODEL, ключи и каталог артефактов")
    try:
        gateway_read_timeout = float(env.get("SWARMDECK_GATEWAY_READ_TIMEOUT", "120"))
    except ValueError:
        raise ConfigError("SWARMDECK_GATEWAY_READ_TIMEOUT: не число") from None
    if not 10 <= gateway_read_timeout <= 600:
        raise ConfigError("SWARMDECK_GATEWAY_READ_TIMEOUT: нужно число от 10 до 600")
    host = env.get("SWARMDECK_HOST", "127.0.0.1")  # до появления домена — только loopback (docs/09 «Вход»)
    try:
        port = int(env.get("SWARMDECK_PORT", "8000"))
    except ValueError:
        raise ConfigError("SWARMDECK_PORT: не число") from None
    conductor_key_file = env.get("SWARMDECK_CONDUCTOR_KEY_FILE", "").strip() or None
    conductor_key = (
        read_secret_file("SWARMDECK_CONDUCTOR_KEY_FILE", conductor_key_file).decode("utf-8")
        if conductor_key_file else None
    )
    posts_chat_raw = env.get("SWARMDECK_POSTS_CHAT_ID", "").strip()
    if posts_chat_raw:
        try:
            posts_chat_id: int | None = int(posts_chat_raw)
        except ValueError:
            raise ConfigError("SWARMDECK_POSTS_CHAT_ID: не число") from None
    else:
        posts_chat_id = None
    return Settings(
        database_url=_required(env, "SWARMDECK_DATABASE_URL"), owner_id=owner_id, csrf_key=csrf_key,
        feed_signing_key=feed_key, telegram_login=telegram, worker=worker, local_host=local_host, agent_max_tokens=agent_max_tokens, agent_max_steps=agent_max_steps, small_agents_max=small_agents_max, bot=bot, search_url=search_url, backup_dir=backup_dir, backup_dsn=backup_dsn, retention_url=retention_url, restore_test_dsn=restore_test_dsn, trusted_proxies=trusted, agent_model=agent_model, master_key_file=master_key_file, hmac_key_version=hmac_key_version, hmac_key_file=hmac_key_file,
        artifact_dir=artifact_dir, tools_producer_id=producer, service_socket_dir=service_socket_dir, sandbox=sandbox,
        browser=browser, browser_socket=browser_socket, host=host, port=port,
        agent_model_strong=env.get("SWARMDECK_AGENT_MODEL_STRONG", "").strip() or None,
        services_file=env.get("SWARMDECK_SERVICES_FILE", "").strip() or None,
        loop_advisor_url=_advisor_url(env),
        conductor_url=env.get("SWARMDECK_CONDUCTOR_URL", "").strip() or None,
        conductor_model=env.get("SWARMDECK_CONDUCTOR_MODEL", "").strip() or None,
        conductor_key_file=conductor_key_file,
        conductor_key=conductor_key,
        conductor_fallbacks=env.get("SWARMDECK_CONDUCTOR_FALLBACKS", "").strip(),
        harness_store_dir=harness_store_dir, harness_runs_dir=harness_runs_dir, harness_runtime=harness_runtime,
        telegram_polling=env.get("SWARMDECK_TELEGRAM_POLLING", "") == "1",
        telegram_watch=env.get("SWARMDECK_TELEGRAM_WATCH", "") == "1",
        telegram_reader_dir=env.get("SWARMDECK_TELEGRAM_READER_DIR", "").strip() or None,
        telegram_drafts=env.get("SWARMDECK_TELEGRAM_DRAFTS", "") == "1",
        telegram_sending=env.get("SWARMDECK_TELEGRAM_SENDING", "") == "1",
        posts_publish=env.get("SWARMDECK_POSTS_PUBLISH", "") == "1" and posts_chat_id is not None,
        posts_chat_id=posts_chat_id,
        lolz_reader_dir=env.get("SWARMDECK_LOLZ_READER_DIR", "").strip() or None,
        gateway_read_timeout=gateway_read_timeout,
    )
