"""При старте процесса «выключено владельцем» накладывается поверх env, а `configured` остаётся тем, что настроено в env."""

import uuid

import pytest
from test_composition import OWNER, PRODUCER, database_url, secret

from swarmdeck.config import load_settings
from swarmdeck.core.db import transaction
from swarmdeck.serve import apply_feature_switches
from swarmdeck.services import feature_switches as fs

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


def settings_for(pg_db, tmp_path):
    env = {
        "SWARMDECK_DATABASE_URL": database_url(pg_db), "SWARMDECK_OWNER_ID": str(OWNER),
        "SWARMDECK_CSRF_KEY_FILE": secret(tmp_path, "csrf", b"c" * 40), "SWARMDECK_FEED_KEY_FILE": secret(tmp_path, "feed", b"f" * 40),
        "SWARMDECK_WORKER": "1", "SWARMDECK_LOCAL_HOST": "1", "SWARMDECK_AGENT_MODEL": "free-m",
        "SWARMDECK_MASTER_KEY_FILE": secret(tmp_path, "m", b"m" * 32), "SWARMDECK_HMAC_KEY_FILE": secret(tmp_path, "h", b"h" * 32),
        "SWARMDECK_ARTIFACT_DIR": str(tmp_path / "artifacts"), "SWARMDECK_TOOLS_PRODUCER_ID": str(PRODUCER),
        "SWARMDECK_SEARCH_URL": "http://127.0.0.1:12041",
    }
    return load_settings(env)


async def test_features_switched_off_by_the_owner_are_removed_from_the_settings_but_stay_configured(pg_db, sessionmaker, tmp_path):
    settings = settings_for(pg_db, tmp_path)
    assert settings.search_url is not None
    untouched, configured = await apply_feature_switches(settings)
    assert untouched.search_url == settings.search_url and configured["search"] is True  # ничего не выключено — настройки те же
    async with transaction(sessionmaker) as session:
        current = await fs.get_feature_switches(session)
        await fs.set_feature_switches(session, ["search", "sandbox"], expected_revision=current.revision, actor_id=OWNER, correlation_id=uuid.uuid4())
    applied, configured = await apply_feature_switches(settings)
    assert applied.search_url is None and applied.sandbox is None and applied.browser == settings.browser
    assert configured == {"search": True, "browser": settings.browser, "sandbox": settings.sandbox is not None}
    assert settings.search_url is not None  # исходные настройки не изменены (замороженная копия)
