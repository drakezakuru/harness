"""Сборка процесса `serve` из настроек: все части подключаются согласованно (без запуска и без сети)."""

import os
import uuid
from types import SimpleNamespace

import pytest

import swarmdeck.serve as serve_module
from swarmdeck.config import load_settings
from swarmdeck.serve import Runtime


def secret(tmp_path, name, value):
    path = tmp_path / name
    path.write_bytes(value)
    os.chmod(path, 0o600)
    return str(path)


def env(tmp_path, **extra):
    return {
        "SWARMDECK_DATABASE_URL": "postgresql+asyncpg://u:pw@127.0.0.1:1/db", "SWARMDECK_OWNER_ID": str(uuid.UUID(int=5)),
        "SWARMDECK_CSRF_KEY_FILE": secret(tmp_path, "csrf", b"c" * 40), "SWARMDECK_FEED_KEY_FILE": secret(tmp_path, "feed", b"f" * 40), **extra,
    }


def test_the_minimal_process_has_no_worker_bot_or_backup(tmp_path):
    runtime = Runtime(load_settings(env(tmp_path)))
    assert runtime.worker is None and runtime.bot is None and "backup" not in runtime.jobs and "key_expiry_reminder" in runtime.jobs
    assert runtime.browser is None and runtime.browser_renderer is None


def test_gateway_read_timeout_comes_from_settings(tmp_path):
    config = env(
        tmp_path,
        SWARMDECK_MASTER_KEY_FILE=secret(tmp_path, "master", b"m" * 32),
        SWARMDECK_HMAC_KEY_FILE=secret(tmp_path, "hmac", b"h" * 32),
    )
    default = Runtime(load_settings(config))
    assert default.gateway is not None and default.gateway._timeout.read == 120.0
    tuned = Runtime(load_settings({**config, "SWARMDECK_GATEWAY_READ_TIMEOUT": "300"}))
    assert tuned.gateway is not None and tuned.gateway._timeout.read == 300.0


def test_enabled_browser_is_wired_to_api_and_agent_port_factory(tmp_path, monkeypatch):
    captured = {}

    def create_app(*args, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(serve_module, "create_app", create_app)
    config = env(
        tmp_path,
        SWARMDECK_WORKER="1", SWARMDECK_AGENT_MODEL="smart",
        SWARMDECK_MASTER_KEY_FILE=secret(tmp_path, "master", b"m" * 32),
        SWARMDECK_HMAC_KEY_FILE=secret(tmp_path, "hmac", b"h" * 32),
        SWARMDECK_HMAC_KEY_VERSION="4",
        SWARMDECK_ARTIFACT_DIR=str(tmp_path / "artifacts"), SWARMDECK_TOOLS_PRODUCER_ID=str(uuid.uuid4()),
        SWARMDECK_BROWSER="1", SWARMDECK_BROWSER_SOCKET="/run/swarmdeck-browser/renderer.sock",
    )
    runtime = Runtime(load_settings(config))

    assert captured["browser"] is runtime.browser
    assert runtime.browser._renderer is runtime.browser_renderer
    assert "browser" in runtime.worker._planner._supported

    started = SimpleNamespace(run_id=str(uuid.uuid4()), run_epoch="1", run_token="test-token")
    task = SimpleNamespace(id=uuid.uuid4(), created_by=runtime.settings.owner_id, important=False)
    bootstrap = SimpleNamespace(capabilities=())
    port = runtime.worker._actuator._port_factory(started, task, bootstrap)
    assert port._inner._browser is runtime.browser
    assert port._inner._credential_keys is runtime.keys and runtime.keys is not None
    assert port._inner._credential_hmac_key == b"h" * 32
    assert port._inner._credential_hmac_version == 4


def test_the_full_process_wires_worker_bot_delivery_and_backup_jobs(tmp_path):
    full = env(
        tmp_path,
        SWARMDECK_WORKER="1", SWARMDECK_AGENT_MODEL="smart", SWARMDECK_MASTER_KEY_FILE=secret(tmp_path, "m", b"m" * 32),
        SWARMDECK_HMAC_KEY_FILE=secret(tmp_path, "h", b"h" * 32), SWARMDECK_ARTIFACT_DIR=str(tmp_path / "a"),
        SWARMDECK_TOOLS_PRODUCER_ID=str(uuid.uuid4()), SWARMDECK_BOT="1",
        SWARMDECK_TELEGRAM_BOT_TOKEN_FILE=secret(tmp_path, "tg", b"123:synthetic-token"), SWARMDECK_OWNER_TG_ID="777",
        SWARMDECK_SEARCH_URL="http://127.0.0.1:8888", SWARMDECK_BACKUP_DIR=str(tmp_path / "backups"), SWARMDECK_BACKUP_DSN_FILE=secret(tmp_path, "dsn", b"postgresql://backup@127.0.0.1/db"),
    )
    runtime = Runtime(load_settings(full))
    assert runtime.worker._local_host is None and not runtime.worker.stop_participant._local_sandbox
    local = Runtime(load_settings({**full, "SWARMDECK_LOCAL_HOST": "1"}))
    assert local.worker._local_host is not None and local.worker.stop_participant._local_sandbox
    assert runtime.worker is not None and runtime.bot is not None and runtime.delivery is not None and runtime.search is not None
    assert {"key_expiry_reminder", "source_sweep", "backup"} <= set(runtime.jobs)
    assert runtime.worker._jobs.keys() == runtime.jobs.keys()  # рабочий цикл исполняет тот же реестр, что создаёт jobs при старте
    assert "synthetic-token" not in repr(runtime.settings) and "synthetic-token" not in repr(runtime._bot_api)


def test_browser_role_survives_together_with_the_sandbox_roles(tmp_path, monkeypatch):
    monkeypatch.setattr(serve_module, "create_app", lambda *a, **k: object())
    chain = tmp_path / "chain.json"
    chain.write_text("{}")
    config = env(
        tmp_path,
        SWARMDECK_WORKER="1", SWARMDECK_AGENT_MODEL="smart",
        SWARMDECK_MASTER_KEY_FILE=secret(tmp_path, "master", b"m" * 32),
        SWARMDECK_HMAC_KEY_FILE=secret(tmp_path, "hmac", b"h" * 32),
        SWARMDECK_ARTIFACT_DIR=str(tmp_path / "artifacts"), SWARMDECK_TOOLS_PRODUCER_ID=str(uuid.uuid4()),
        SWARMDECK_BROWSER="1", SWARMDECK_BROWSER_SOCKET="/run/swarmdeck-browser/renderer.sock",
        SWARMDECK_SANDBOX_SOCKET="/run/swarmdeck/sandbox.sock", SWARMDECK_SANDBOX_IMAGE="swarmdeck-sandbox@sha256:" + "a" * 64,
        SWARMDECK_SANDBOX_USER="1000:1000", SWARMDECK_SANDBOX_WORKROOT="/srv/swarmdeck/data/sandbox", SWARMDECK_SANDBOX_CHAIN_FILE=str(chain),
    )
    supported = Runtime(load_settings(config)).worker._planner._supported
    assert {"browser", "coder", "researcher", "finder"} <= set(supported)



def test_watch_with_reader_dir_wires_the_session_transport(tmp_path):
    reader = tmp_path / "reader"
    reader.mkdir()
    (reader / "reader.session").write_bytes(b"x")
    (reader / "api.env").write_text("TELEGRAM_API_ID=1\nTELEGRAM_API_HASH=h\n")
    config = env(
        tmp_path,
        SWARMDECK_WORKER="1", SWARMDECK_AGENT_MODEL="smart", SWARMDECK_MASTER_KEY_FILE=secret(tmp_path, "m", b"m" * 32),
        SWARMDECK_HMAC_KEY_FILE=secret(tmp_path, "h", b"h" * 32), SWARMDECK_ARTIFACT_DIR=str(tmp_path / "a"),
        SWARMDECK_TOOLS_PRODUCER_ID=str(uuid.uuid4()), SWARMDECK_TELEGRAM_WATCH="1", SWARMDECK_TELEGRAM_READER_DIR=str(reader),
    )
    runtime = Runtime(load_settings(config))
    from swarmdeck.services.telegram_reader_session import SessionReadTransport

    assert isinstance(runtime.telegram_runtime.ingestion.transport, SessionReadTransport)
    without = Runtime(load_settings({k: v for k, v in config.items() if k != "SWARMDECK_TELEGRAM_READER_DIR"}))
    assert without.telegram_runtime.ingestion is None


def test_a_broken_service_registry_file_is_a_config_error(tmp_path):
    import pytest

    from swarmdeck.config import ConfigError

    broken = tmp_path / "services.json"
    broken.write_text("{не json")
    with pytest.raises(ConfigError):
        Runtime(load_settings(env(tmp_path, SWARMDECK_SERVICES_FILE=str(broken))))


def test_restart_request_stops_the_server_and_sets_the_flag(tmp_path):
    runtime = Runtime(load_settings(env(tmp_path)))
    runtime._request_restart()
    assert runtime.restart_requested is True
    runtime._server = SimpleNamespace(should_exit=False)
    runtime._request_restart()
    assert runtime._server.should_exit is True


async def test_start_refuses_when_preflight_finds_a_problem(tmp_path, monkeypatch, capsys):
    runtime = Runtime(load_settings(env(tmp_path)))

    async def problem(_sm):
        return "миграции не применены"

    monkeypatch.setattr(serve_module.preflight, "check", problem)
    assert await serve_module._start(runtime) == 2
    assert "миграции не применены" in capsys.readouterr().err


def test_main_reports_config_errors_with_exit_code_2(monkeypatch, capsys):
    from swarmdeck.config import ConfigError

    def boom():
        raise ConfigError("нет настроек")

    monkeypatch.setattr(serve_module, "load_settings", boom)
    assert serve_module.main() == 2
    assert "нет настроек" in capsys.readouterr().err


async def test_start_runs_the_runtime_and_maps_restart_to_the_systemd_code(tmp_path, monkeypatch):
    runtime = Runtime(load_settings(env(tmp_path)))
    ran = []

    async def ok(_sm):
        return None

    async def fake_run():
        ran.append(True)

    monkeypatch.setattr(serve_module.preflight, "check", ok)
    monkeypatch.setattr(runtime, "run", fake_run)
    assert await serve_module._start(runtime) == 0 and ran == [True]
    runtime.restart_requested = True
    assert await serve_module._start(runtime) == serve_module.RESTART_EXIT_CODE == 75


async def test_start_checks_the_hmac_version_and_disposes_engines_on_refusal(tmp_path, monkeypatch, capsys):
    runtime = Runtime(load_settings(env(tmp_path)))
    disposed = []

    class Engine:
        async def dispose(self):
            disposed.append(True)

    async def ok(_sm):
        return None

    async def bad_version(_sm, version, *, keys, hmac_key):
        return f"версия HMAC {version} не совпадает"

    monkeypatch.setattr(serve_module.preflight, "check", ok)
    monkeypatch.setattr(serve_module.preflight, "check_hmac_version", bad_version)
    monkeypatch.setattr(runtime, "hmac_key", b"k" * 32)
    monkeypatch.setattr(runtime, "engine", Engine())
    monkeypatch.setattr(runtime, "retention_engine", Engine())
    assert await serve_module._start(runtime) == 2
    assert "не совпадает" in capsys.readouterr().err and disposed == [True, True]


async def test_feature_switches_turn_off_only_what_the_owner_disabled(tmp_path, monkeypatch):
    from dataclasses import replace

    base = replace(load_settings(env(tmp_path)), search_url="http://s", browser=True, sandbox=SimpleNamespace(name="box"))

    async def disabled_search_and_sandbox(_sm):
        return frozenset({"search", "sandbox"})

    monkeypatch.setattr(serve_module.feature_switches, "load_disabled", disabled_search_and_sandbox)
    settings, configured = await serve_module.apply_feature_switches(base)
    assert configured == {"search": True, "browser": True, "sandbox": True}
    assert (settings.search_url, settings.browser, settings.sandbox) == (None, True, None)

    async def nothing_disabled(_sm):
        return frozenset()

    monkeypatch.setattr(serve_module.feature_switches, "load_disabled", nothing_disabled)
    same, _ = await serve_module.apply_feature_switches(base)
    assert (same.search_url, same.browser, same.sandbox) == (base.search_url, True, base.sandbox)


async def test_run_serves_and_releases_resources_even_when_the_server_fails(tmp_path, monkeypatch):
    runtime = Runtime(load_settings(env(tmp_path)))
    events = []

    class Engine:
        async def dispose(self):
            events.append("engine")

    class FakeServer:
        def __init__(self, config):
            self.config = config

        async def serve(self):
            events.append("serve")
            raise RuntimeError("упал")

    monkeypatch.setattr(serve_module.uvicorn, "Server", FakeServer)
    monkeypatch.setattr(runtime, "engine", Engine())
    with pytest.raises(RuntimeError):
        await runtime.run()
    assert events == ["serve", "engine"]
