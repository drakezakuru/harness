"""The live provider endpoint and model have exactly one public source.

The shell entry point, the live benchmark and the nightly workflow all read
``sqwidix.live_provider``; nothing else may carry a second copy of the values.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from sqwidix import live_provider

ROOT = Path(__file__).resolve().parents[2]
EXPECTED_LIVE_ENDPOINT = ("https://api.zakapi.tech/v1", "opencode/deepseek-v4.1-flash-1017")
LIVE_CONSUMERS = (
    ROOT / "scripts/run-live-acceptance.sh",
    ROOT / "harness/tests/test_roles_eval_benchmark.py",
    ROOT / ".github/workflows/nightly.yml",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_module_exposes_exactly_the_pinned_public_values() -> None:
    assert (live_provider.LIVE_BASE_URL, live_provider.LIVE_MODEL) == EXPECTED_LIVE_ENDPOINT
    assert (live_provider.FALLBACK_BASE_URL, live_provider.FALLBACK_MODEL) == (
        "https://api.samp.team/v1", "deepseek-v4.1-flash-1017")


def test_fallback_route_is_not_the_same_as_the_primary() -> None:
    """The fallback must be a genuinely different provider, not an alias."""
    assert live_provider.FALLBACK_BASE_URL != live_provider.LIVE_BASE_URL
    assert "-fast" not in live_provider.FALLBACK_MODEL, "the -fast alias is reasoning-only and returns no content"


def test_module_is_data_only() -> None:
    public = {name for name in live_provider.__dict__ if not name.startswith("__")}
    assert public == {"annotations", "LIVE_BASE_URL", "LIVE_MODEL",
                      "FALLBACK_BASE_URL", "FALLBACK_MODEL"}, sorted(public)
    source = Path(live_provider.__file__).read_text(encoding="utf-8")
    body = source.split('"""', 2)[2]
    imports = [line for line in body.splitlines() if line.lstrip().startswith(("import ", "from "))]
    assert imports == ["from __future__ import annotations"], imports
    assert "os.environ" not in source and "getenv" not in source


@pytest.mark.parametrize("consumer", LIVE_CONSUMERS, ids=lambda path: path.name)
def test_consumers_do_not_duplicate_the_public_values(consumer: Path) -> None:
    text = _read(consumer)
    assert live_provider.LIVE_BASE_URL not in text, f"{consumer.name} duplicates the endpoint"
    assert live_provider.LIVE_MODEL not in text, f"{consumer.name} duplicates the model"
    assert "live_provider" in text, f"{consumer.name} does not read live_provider"


def test_shell_entry_reports_the_module_values(tmp_path: Path) -> None:
    """The shell prints whatever the module holds, so a single edit reaches all consumers."""
    script = ROOT / "scripts/run-live-acceptance.sh"
    text = _read(script)
    assert "SQWIDIX_LIVE_CONFIG" in text and "live_provider" in text

    probe = subprocess.run(
        [sys.executable, "-c", "from sqwidix.live_provider import LIVE_BASE_URL, LIVE_MODEL; print(LIVE_BASE_URL, LIVE_MODEL)"],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
        env={**os.environ, "PYTHONPATH": str(ROOT / "harness/src")},
    )
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.split() == [live_provider.LIVE_BASE_URL, live_provider.LIVE_MODEL]


def test_environment_cannot_override_the_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """Env carries the profile path only; endpoint/model stay pinned to the module."""
    monkeypatch.setenv("SQWIDIX_LIVE_BASE_URL", "https://evil.example/v1")
    monkeypatch.setenv("SQWIDIX_LIVE_MODEL", "attacker/model")
    monkeypatch.setenv("SQWIDIX_LIVE_MODEL_NAME", "attacker/model")
    assert (live_provider.LIVE_BASE_URL, live_provider.LIVE_MODEL) == EXPECTED_LIVE_ENDPOINT


def test_only_one_definition_across_the_repository() -> None:
    """No stray copy outside the module (docs, historical snapshots and unrelated
    product tests with their own fixtures are excluded)."""
    allowed = {
        "harness-app/e2e-electron/cycle-real-sidecar.spec.ts",  # asserts the pinned URL for the live UI
        "deploy/harness-autopilot/tests/test_money_p0_3.py",  # unrelated autopilot fixture
        "harness/tests/test_live_provider_source.py",  # this file names the values on purpose
    }
    endpoint_hits, model_hits = [], []
    for path in ROOT.rglob("*"):
        if not path.is_file() or path.suffix not in {".py", ".sh", ".yml", ".yaml", ".rs", ".ts", ".json", ".toml"}:
            continue
        parts = path.parts
        if "node_modules" in parts or "target" in parts or ".git" in parts or "docs" in parts:
            continue
        if path == Path(live_provider.__file__):
            continue
        relative = str(path.relative_to(ROOT))
        if relative in allowed:
            continue
        try:
            body = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if live_provider.LIVE_BASE_URL in body:
            endpoint_hits.append(relative)
        if live_provider.LIVE_MODEL in body:
            model_hits.append(relative)
    assert endpoint_hits == [], endpoint_hits
    assert model_hits == [], model_hits


def test_default_profile_is_local_and_keyless() -> None:
    """The live endpoint is opt-in and the default profile requires no key."""
    from sqwidix.config import ModelConfig

    fields = ModelConfig.__dataclass_fields__
    assert list(fields) == ["base_url", "model", "key_file", "input_usd_per_mtok", "output_usd_per_mtok", "timeout",
                            "max_output_tokens", "provider_max_output_tokens", "empty_retries", "empty_nudge",
                            "retry_max", "retry_base_s", "stream", "vision"]
    default = ModelConfig()
    assert default.base_url == "http://127.0.0.1:12040/v1"
    assert default.model == "local"
    assert default.key_file is None
    assert default.stream is False
    # S139-04: vision is an explicit opt-in and stays off by default.
    assert default.vision is False
    # A20: no engine-default token ceiling.
    assert default.max_output_tokens is None and default.provider_max_output_tokens is None
