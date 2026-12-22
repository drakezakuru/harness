"""Настройки процесса: секреты только из файлов 600, сообщения об ошибках без значений."""

import os
import uuid

import pytest

from swarmdeck.config import ConfigError, load_settings, read_secret_file

OWNER = str(uuid.UUID(int=7))


def secret(tmp_path, name, value=b"x" * 40, mode=0o600):
    path = tmp_path / name
    path.write_bytes(value)
    os.chmod(path, mode)
    return str(path)


def env(tmp_path, **extra):
    return {
        "SWARMDECK_DATABASE_URL": "postgresql+asyncpg://u:SECRET-PW@h/db", "SWARMDECK_OWNER_ID": OWNER,
        "SWARMDECK_CSRF_KEY_FILE": secret(tmp_path, "csrf", b"c" * 40),
        "SWARMDECK_FEED_KEY_FILE": secret(tmp_path, "feed", b"f" * 40), **extra,
    }


def test_loads_minimal_settings_with_loopback_default(tmp_path):
    settings = load_settings(env(tmp_path))
    assert settings.host == "127.0.0.1" and settings.port == 8000 and settings.telegram_login is None
    assert not settings.browser and settings.browser_socket is None
    assert "SECRET-PW" not in repr(settings) and "ccc" not in repr(settings)


def test_browser_requires_worker_resources_and_absolute_socket(tmp_path):
    with pytest.raises(ConfigError, match="SWARMDECK_BROWSER_SOCKET"):
        load_settings(env(tmp_path, SWARMDECK_BROWSER="1"))
    with pytest.raises(ConfigError, match="абсолютный путь"):
        load_settings(env(tmp_path, SWARMDECK_BROWSER="1", SWARMDECK_BROWSER_SOCKET="renderer.sock"))
    with pytest.raises(ConfigError, match="SWARMDECK_WORKER=1"):
        load_settings(env(tmp_path, SWARMDECK_BROWSER="1", SWARMDECK_BROWSER_SOCKET="/run/renderer.sock"))

    settings = load_settings(env(
        tmp_path, SWARMDECK_BROWSER="1", SWARMDECK_BROWSER_SOCKET="/run/renderer.sock", SWARMDECK_WORKER="1",
        SWARMDECK_AGENT_MODEL="model", SWARMDECK_MASTER_KEY_FILE=secret(tmp_path, "master"),
        SWARMDECK_HMAC_KEY_FILE=secret(tmp_path, "hmac"), SWARMDECK_ARTIFACT_DIR=str(tmp_path / "artifacts"),
        SWARMDECK_TOOLS_PRODUCER_ID=str(uuid.uuid4()),
    ))
    assert settings.browser and settings.browser_socket == "/run/renderer.sock"


def test_rejects_loose_permissions_missing_empty_and_short_keys(tmp_path):
    with pytest.raises(ConfigError, match="600"):
        read_secret_file("K", secret(tmp_path, "open", mode=0o644))
    with pytest.raises(ConfigError, match="недоступен"):
        read_secret_file("K", str(tmp_path / "absent"))
    with pytest.raises(ConfigError, match="пуст"):
        read_secret_file("K", secret(tmp_path, "empty", b"\n"))
    with pytest.raises(ConfigError, match="32"):
        load_settings(env(tmp_path, SWARMDECK_CSRF_KEY_FILE=secret(tmp_path, "short", b"s" * 8)))


def test_keys_must_differ_and_required_variables_are_named(tmp_path):
    same = secret(tmp_path, "same", b"z" * 40)
    with pytest.raises(ConfigError, match="различаться"):
        load_settings(env(tmp_path, SWARMDECK_CSRF_KEY_FILE=same, SWARMDECK_FEED_KEY_FILE=same))
    bad = env(tmp_path)
    del bad["SWARMDECK_DATABASE_URL"]
    with pytest.raises(ConfigError, match="SWARMDECK_DATABASE_URL"):
        load_settings(bad)
    with pytest.raises(ConfigError, match="UUID"):
        load_settings(env(tmp_path, SWARMDECK_OWNER_ID="nope"))


def test_telegram_login_needs_token_file_and_owner_id_and_hides_token(tmp_path):
    token = secret(tmp_path, "tg", b"123:bot-secret-token")
    with pytest.raises(ConfigError, match="OWNER_TG_ID"):
        load_settings(env(tmp_path, SWARMDECK_TELEGRAM_BOT_TOKEN_FILE=token))
    settings = load_settings(env(tmp_path, SWARMDECK_TELEGRAM_BOT_TOKEN_FILE=token, SWARMDECK_OWNER_TG_ID="42"))
    assert settings.telegram_login is not None and settings.telegram_login.owner_tg_id == 42
    assert "bot-secret-token" not in repr(settings.telegram_login)


def test_worker_needs_model_keys_and_artifacts_and_keys_come_in_pairs(tmp_path):
    base = env(tmp_path)
    with pytest.raises(ConfigError, match="рабочий цикл"):
        load_settings({**base, "SWARMDECK_WORKER": "1"})
    with pytest.raises(ConfigError, match="вместе"):
        load_settings({**base, "SWARMDECK_MASTER_KEY_FILE": secret(tmp_path, "m", b"m" * 32)})
    full = {
        **base, "SWARMDECK_WORKER": "1", "SWARMDECK_AGENT_MODEL": "smart", "SWARMDECK_MASTER_KEY_FILE": secret(tmp_path, "m", b"m" * 32),
        "SWARMDECK_HMAC_KEY_FILE": secret(tmp_path, "h", b"h" * 32), "SWARMDECK_ARTIFACT_DIR": str(tmp_path / "a"),
        "SWARMDECK_TOOLS_PRODUCER_ID": str(uuid.uuid4()),
    }
    settings = load_settings(full)
    assert settings.worker and settings.agent_model == "smart" and "mmm" not in repr(settings)
    assert not settings.local_host and load_settings({**full, "SWARMDECK_LOCAL_HOST": "1"}).local_host
    with pytest.raises(ConfigError, match="LOCAL_HOST"):
        load_settings({**base, "SWARMDECK_LOCAL_HOST": "1"})


def test_bot_needs_the_token_and_owner_id(tmp_path):
    with pytest.raises(ConfigError, match="бот"):
        load_settings({**env(tmp_path), "SWARMDECK_BOT": "1"})
    token = secret(tmp_path, "token", b"123:synthetic-token")
    settings = load_settings({**env(tmp_path, SWARMDECK_TELEGRAM_BOT_TOKEN_FILE=token, SWARMDECK_OWNER_TG_ID="42"), "SWARMDECK_BOT": "1"})
    assert settings.bot and "synthetic-token" not in repr(settings)
    assert not load_settings(env(tmp_path)).bot  # по умолчанию бот выключен


def test_search_url_is_optional_and_must_be_http(tmp_path):
    assert load_settings(env(tmp_path)).search_url is None
    assert load_settings(env(tmp_path, SWARMDECK_SEARCH_URL="http://127.0.0.1:8888")).search_url == "http://127.0.0.1:8888"
    with pytest.raises(ConfigError, match="SEARCH"):
        load_settings(env(tmp_path, SWARMDECK_SEARCH_URL="file:///x"))


def test_retention_dsn_comes_only_from_a_private_file_and_must_be_an_asyncpg_url(tmp_path):
    assert load_settings(env(tmp_path)).retention_url is None
    good = secret(tmp_path, "ret", b"postgresql+asyncpg://swarmdeck_retention_login:synthetic@127.0.0.1/db\n")
    settings = load_settings(env(tmp_path, SWARMDECK_RETENTION_DSN_FILE=good))
    assert settings.retention_url.startswith("postgresql+asyncpg://") and "synthetic" not in repr(settings)
    with pytest.raises(ConfigError):
        load_settings(env(tmp_path, SWARMDECK_RETENTION_DSN_FILE=secret(tmp_path, "bad", b"postgresql://x@h/db")))
    with pytest.raises(ConfigError):
        load_settings(env(tmp_path, SWARMDECK_RETENTION_DSN_FILE=secret(tmp_path, "loose", b"postgresql+asyncpg://x@h/db", mode=0o644)))


def test_restore_test_dsn_is_a_private_file_and_needs_the_backup_directory(tmp_path):
    dsn = secret(tmp_path, "rt", b"host=/var/run/postgresql user=synthetic_admin")
    with pytest.raises(ConfigError):
        load_settings(env(tmp_path, SWARMDECK_RESTORE_TEST_DSN_FILE=dsn))
    settings = load_settings(env(tmp_path, SWARMDECK_RESTORE_TEST_DSN_FILE=dsn, SWARMDECK_BACKUP_DIR=str(tmp_path / "b"), SWARMDECK_BACKUP_DSN_FILE=dsn))
    assert settings.restore_test_dsn.startswith("host=") and "synthetic_admin" not in repr(settings)
    with pytest.raises(ConfigError):
        load_settings(env(tmp_path, SWARMDECK_RESTORE_TEST_DSN_FILE=secret(tmp_path, "loose", b"host=h", mode=0o644), SWARMDECK_BACKUP_DIR=str(tmp_path / "b"), SWARMDECK_BACKUP_DSN_FILE=dsn))


def test_trusted_proxies_are_ip_addresses_only(tmp_path):
    assert load_settings(env(tmp_path)).trusted_proxies == ()
    assert load_settings(env(tmp_path, SWARMDECK_TRUSTED_PROXIES="127.0.0.1, ::1")).trusted_proxies == ("127.0.0.1", "::1")
    with pytest.raises(ConfigError):
        load_settings(env(tmp_path, SWARMDECK_TRUSTED_PROXIES="proxy.example"))


def test_hmac_key_version_defaults_to_one_and_must_be_a_positive_number(tmp_path):
    assert load_settings(env(tmp_path)).hmac_key_version == 1
    assert load_settings(env(tmp_path, SWARMDECK_HMAC_KEY_VERSION="3")).hmac_key_version == 3
    for bad in ("x", "0", "-1"):
        with pytest.raises(ConfigError):
            load_settings(env(tmp_path, SWARMDECK_HMAC_KEY_VERSION=bad))


def test_agent_max_tokens_has_typed_migration_and_no_native_default(tmp_path):
    assert not hasattr(load_settings(env(tmp_path)), "agent_max_tokens")
    for value in ("x", "100", "8192", "40000", "-5", "off"):
        with pytest.raises(ConfigError, match="SWARMDECK_AGENT_MAX_TOKENS.*A20") as exc:
            load_settings(env(tmp_path, SWARMDECK_AGENT_MAX_TOKENS=value))
        assert value not in str(exc.value)
        assert "SWARMDECK_AGENT_MAX_STEPS" in str(exc.value)


def test_gateway_read_timeout_defaults_to_120_and_must_be_in_range(tmp_path):
    assert load_settings(env(tmp_path)).gateway_read_timeout == 120.0
    assert load_settings(env(tmp_path, SWARMDECK_GATEWAY_READ_TIMEOUT="300")).gateway_read_timeout == 300.0
    for bad in ("x", "5", "601", "-1"):
        with pytest.raises(ConfigError, match="SWARMDECK_GATEWAY_READ_TIMEOUT"):
            load_settings(env(tmp_path, SWARMDECK_GATEWAY_READ_TIMEOUT=bad))


def test_small_pool_and_bridge_timeout_both_parse_after_conflict_resolution(tmp_path):
    settings = load_settings(env(
        tmp_path, SWARMDECK_SMALL_AGENTS_MAX="16", SWARMDECK_GATEWAY_READ_TIMEOUT="240",
    ))
    assert settings.small_agents_max == 16
    assert settings.gateway_read_timeout == 240.0


IMAGE = "swarmdeck-sandbox@sha256:" + "a" * 64


def worker_env(tmp_path, **extra):
    producer = str(uuid.UUID(int=9))
    return env(
        tmp_path, SWARMDECK_WORKER="1", SWARMDECK_AGENT_MODEL="m", SWARMDECK_ARTIFACT_DIR=str(tmp_path), SWARMDECK_TOOLS_PRODUCER_ID=producer,
        SWARMDECK_MASTER_KEY_FILE=secret(tmp_path, "master", b"m" * 32), SWARMDECK_HMAC_KEY_FILE=secret(tmp_path, "hmac", b"h" * 32), **extra,
    )


def sandbox_env(tmp_path, **extra):
    chain = tmp_path / "chain.json"
    chain.write_text('{"opencode": {"argv": ["opencode", "run"]}}')
    values = {
        "SWARMDECK_SANDBOX_SOCKET": "/run/swarmdeck/sandbox.sock", "SWARMDECK_SANDBOX_IMAGE": IMAGE, "SWARMDECK_SANDBOX_USER": "1000:1000",
        "SWARMDECK_SANDBOX_WORKROOT": "/srv/swarmdeck/data/sandbox", "SWARMDECK_SANDBOX_CHAIN_FILE": str(chain), **extra,
    }
    return worker_env(tmp_path, **values)


def test_sandbox_settings_are_off_by_default_and_parsed_when_complete(tmp_path):
    assert load_settings(env(tmp_path)).sandbox is None
    box = load_settings(sandbox_env(tmp_path)).sandbox
    assert box is not None and box.image == IMAGE and box.network == "swarmdeck-agents" and box.gateway_url == "http://172.30.0.1:8100"
    assert box.chain == {"opencode": {"argv": ["opencode", "run"]}} and box.user == "1000:1000"


def test_sandbox_settings_reject_unpinned_images_missing_parts_root_and_missing_worker(tmp_path):
    with pytest.raises(ConfigError, match="дайджест"):
        load_settings(sandbox_env(tmp_path, SWARMDECK_SANDBOX_IMAGE="swarmdeck-sandbox:latest"))
    with pytest.raises(ConfigError, match="WORKROOT"):
        load_settings(sandbox_env(tmp_path, SWARMDECK_SANDBOX_WORKROOT="relative/path"))
    with pytest.raises(ConfigError, match="не-root"):
        load_settings(sandbox_env(tmp_path, SWARMDECK_SANDBOX_USER="0:0"))
    with pytest.raises(ConfigError, match="CHAIN_FILE"):
        load_settings(sandbox_env(tmp_path, SWARMDECK_SANDBOX_CHAIN_FILE=str(tmp_path / "absent.json")))
    without_worker = sandbox_env(tmp_path)
    del without_worker["SWARMDECK_WORKER"]
    with pytest.raises(ConfigError, match="WORKER"):
        load_settings(without_worker)
    with pytest.raises(ConfigError, match="LOCAL_HOST"):
        load_settings(sandbox_env(tmp_path, SWARMDECK_LOCAL_HOST="1"))


def test_strong_model_is_optional_and_read_from_env(tmp_path):
    assert load_settings(env(tmp_path)).agent_model_strong is None
    assert load_settings(env(tmp_path, SWARMDECK_AGENT_MODEL_STRONG=" big ")).agent_model_strong == "big"


def test_agent_max_steps_defaults_to_400_and_must_be_in_range(tmp_path):
    assert load_settings(env(tmp_path)).agent_max_steps == 400
    assert load_settings(env(tmp_path, SWARMDECK_AGENT_MAX_STEPS="1000")).agent_max_steps == 1000
    for bad in ("5", "9999", "много"):
        with pytest.raises(ConfigError):
            load_settings(env(tmp_path, SWARMDECK_AGENT_MAX_STEPS=bad))


def test_conductor_key_file_requires_mode_600_and_is_read_at_load_settings(tmp_path):
    open_key = secret(tmp_path, "cond_open", b"cond-secret-key", mode=0o644)
    with pytest.raises(ConfigError, match="SWARMDECK_CONDUCTOR_KEY_FILE.*600"):
        load_settings(env(tmp_path, SWARMDECK_CONDUCTOR_KEY_FILE=open_key))
    good_key = secret(tmp_path, "cond_good", b"cond-secret-key\n", mode=0o600)
    settings = load_settings(env(tmp_path, SWARMDECK_CONDUCTOR_KEY_FILE=good_key))
    assert settings.conductor_key == "cond-secret-key"
    assert "cond-secret-key" not in repr(settings)


def test_posts_chat_id_parses_once_and_rejects_garbage(tmp_path):
    assert load_settings(env(tmp_path)).posts_chat_id is None
    assert not load_settings(env(tmp_path, SWARMDECK_POSTS_PUBLISH="1")).posts_publish
    s = load_settings(env(tmp_path, SWARMDECK_POSTS_PUBLISH="1", SWARMDECK_POSTS_CHAT_ID=" -100123456 "))
    assert s.posts_chat_id == -100123456 and s.posts_publish is True
    for bad in ("abc", "-12x", "--100"):
        with pytest.raises(ConfigError, match="SWARMDECK_POSTS_CHAT_ID"):
            load_settings(env(tmp_path, SWARMDECK_POSTS_CHAT_ID=bad))


def test_small_agents_max_defaults_to_30_and_must_be_in_range(tmp_path):
    assert load_settings(env(tmp_path)).small_agents_max == 30
    assert load_settings(env(tmp_path, SWARMDECK_SMALL_AGENTS_MAX="1")).small_agents_max == 1
    assert load_settings(env(tmp_path, SWARMDECK_SMALL_AGENTS_MAX="64")).small_agents_max == 64
    assert load_settings(env(tmp_path, SMALL_AGENTS_MAX="12")).small_agents_max == 12
    for bad in ("0", "65", "-3", "много"):
        with pytest.raises(ConfigError, match="SWARMDECK_SMALL_AGENTS_MAX"):
            load_settings(env(tmp_path, SWARMDECK_SMALL_AGENTS_MAX=bad))
