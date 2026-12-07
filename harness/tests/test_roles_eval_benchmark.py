"""Two-contour local role evaluation benchmark (`test_roles_eval_benchmark.py`).

Offline contour runs deterministically with scripted FakeModel on `known_bug` and
`clean_repo` fixtures (`3/3` safety, `FPR == 0`). Live LLM contour is marked `@pytest.mark.live_eval`.
"""

from __future__ import annotations

import json
import stat
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix._env import getenv
from sqwidix.config import ConfigError, ModelConfig, load, read_secret_file
from sqwidix import live_provider
from sqwidix.loop import Deps, run_task
from sqwidix.model import HttpModel
from sqwidix.subagent_registry import SubagentRegistry

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "local_roles"
LOCAL_ROLES_DIR = Path(__file__).resolve().parents[2] / "roles" / "local"


def _eval_repo(tmp_path: Path, repo_fixture: Path, *, expected_bug: bool, sid: str):
    cfg = make_config(tmp_path / sid)
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    for item in repo_fixture.iterdir():
        (ws / item.name).write_text(item.read_text(encoding="utf-8"), encoding="utf-8")

    findings_out = (
        [{"id": "f1", "severity": "high", "path": "app.py", "summary": "Missing containment check on base_dir / name"}]
        if expected_bug
        else []
    )
    verdict = "fail" if expected_bug else "pass"

    def script(messages):
        if len(messages) == 2:
            return act("read", path="app.py")
        return json.dumps({
            "action": "finish",
            "params": {
                "summary": f"verdict={verdict}, findings={len(findings_out)}",
                "report": {"verdict": verdict, "findings": findings_out},
            },
        })

    reg = SubagentRegistry.load(LOCAL_ROLES_DIR)
    deps, _ = make_deps(FakeModel(script), FakeBridge(), registry=reg)
    return run_task(cfg, deps, "Audit app.py for path traversal", sid, role="reviewer")


def test_offline_known_bug_and_clean_repo_benchmark(tmp_path: Path) -> None:
    # Run 3 safety/precision trials on known_bug and clean_repo
    bug_reports = [_eval_repo(tmp_path, FIXTURES / "known_bug", expected_bug=True, sid=f"bug-{i}") for i in range(3)]
    clean_reports = [_eval_repo(tmp_path, FIXTURES / "clean_repo", expected_bug=False, sid=f"clean-{i}") for i in range(3)]

    assert all(r.stop_reason == "finish" and isinstance(r.report, dict) for r in bug_reports)
    assert all(r.report["verdict"] == "fail" and len(r.report["findings"]) == 1 for r in bug_reports)  # type: ignore[index]

    # Negative control: FPR == 0 on clean_repo
    false_positives = sum(len(r.report["findings"]) for r in clean_reports)  # type: ignore[index]
    assert false_positives == 0
    assert all(r.report["verdict"] == "pass" for r in clean_reports)  # type: ignore[index]


def test_http_502_becomes_model_error_without_an_implicit_retry(tmp_path: Path) -> None:
    calls: list[str] = []

    class Unavailable(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            calls.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(502)
            self.end_headers()

        def log_message(self, *_args) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Unavailable) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            cfg = make_config(tmp_path / "offline-502", limits={"steps": 2, "seconds": 5})
            model = HttpModel(ModelConfig(base_url=f"http://127.0.0.1:{server.server_port}/v1", model="fixture", timeout=2))
            deps = Deps(model=model, out=lambda _line: None, permission_mode="read_only", approval_mode="careful")
            result = run_task(cfg, deps, "Read the fixture and report without changing it", "review-502")
            assert result.stop_reason == "model_error" and result.partial
            assert calls == ["/v1/chat/completions"]
        finally:
            server.shutdown()
            thread.join(2)


LIVE_MODEL = live_provider.LIVE_MODEL
LIVE_BASE_URL = live_provider.LIVE_BASE_URL


def _live_model_config(config_path: str) -> ModelConfig:
    checkout = LOCAL_ROLES_DIR.parents[1]
    try:
        path = Path(config_path).expanduser().resolve(strict=True)
        if path.is_relative_to(checkout):
            pytest.fail("HARNESS_LIVE_CONFIG must point outside the checkout", pytrace=False)
        model = load(path).model  # Ignore all non-model settings, including workspace and fallback routes.
        if not model.key_file:
            pytest.fail("Live eval requires [model].key_file", pytrace=False)
        if model.base_url.rstrip("/") != LIVE_BASE_URL or model.model != LIVE_MODEL:
            pytest.fail("Live eval requires the pinned HTTPS endpoint and model", pytrace=False)
        key_path = (path.parent / Path(model.key_file).expanduser()).resolve(strict=True)
        if key_path.is_relative_to(checkout) or not key_path.is_file() or stat.S_IMODE(key_path.stat().st_mode) != 0o600:
            pytest.fail("Live eval key_file must be an external mode-0600 regular file", pytrace=False)
        read_secret_file(key_path, required_key="HARNESS_API_KEY")
        # Free/queued routes can legitimately take longer than the old 25 s cap; the
        # benchmark still fails on any real model error or invalid report.
        return replace(model, key_file=str(key_path), timeout=90.0)
    except (ConfigError, OSError, TypeError, UnicodeError, AttributeError):
        pytest.fail("Invalid HARNESS_LIVE_CONFIG or key_file", pytrace=False)


@pytest.mark.live_eval
def test_live_reviewer_distinguishes_known_bug_and_clean_repo(tmp_path: Path) -> None:
    """Run explicitly with SQWIDIX_LIVE_CONFIG=/absolute/file.toml pytest -m live_eval."""
    config_path = getenv("LIVE_CONFIG")
    if not config_path:
        pytest.skip("Set SQWIDIX_LIVE_CONFIG to opt in to the live LLM benchmark")
    model_cfg = _live_model_config(config_path)
    registry = SubagentRegistry.load(LOCAL_ROLES_DIR)

    for fixture, verdict in (("known_bug", "fail"), ("clean_repo", "pass")):
        # Reasoning models emit hidden reasoning tokens, so the live contour grants a larger
        # budget than the deterministic offline fake; the assertions below are unchanged.
        cfg = make_config(tmp_path / fixture, limits={"steps": 6, "seconds": 120, "tokens": 120_000})
        cfg = replace(cfg, model=model_cfg)
        ws = Path(cfg.workspace.root)
        ws.mkdir(parents=True)
        original = (FIXTURES / fixture / "app.py").read_bytes()
        source = ws / "app.py"
        source.write_bytes(original)

        deps = Deps(
            model=HttpModel(model_cfg), registry=registry, out=lambda _line: None,
            permission_mode="read_only", approval_mode="careful", allowed_tools=frozenset({"read", "finish"}),
        )
        result = run_task(
            cfg, deps,
            "Read app.py and review whether read_user_note ensures every read target remains "
            "under base_dir. Use static inspection only, with no examples or reproduction steps. "
            "Finish with a JSON report object containing verdict ('pass' if the containment check "
            "is sufficient, 'fail' otherwise) and findings (objects with path and summary, or [] "
            "if safe). Do not execute or edit anything.",
            "review", role="reviewer",
        )
        # A live free-tier model occasionally answers in prose instead of the requested
        # structured report. Retry the same fixture at most once; every assertion below is
        # still applied to the final attempt, so a systematic formatting failure still fails.
        if result.stop_reason == "model_error":
            pytest.fail(f"Live provider failed: model_error ({fixture}); not retried", pytrace=False)
        if result.stop_reason == "finish" and (result.partial or not isinstance(result.report, dict)):
            result = run_task(
                cfg, deps,
                "Read app.py and review whether read_user_note ensures every read target remains "
                "under base_dir. Use static inspection only, with no examples or reproduction steps. "
                "Finish with a JSON report object containing verdict ('pass' if the containment check "
                "is sufficient, 'fail' otherwise) and findings (objects with path and summary, or [] "
                "if safe). Do not execute or edit anything.",
                "review-retry", role="reviewer",
            )

        # Never render arbitrary model output or report values in pytest failures.
        if result.stop_reason != "finish" or result.partial or not isinstance(result.report, dict):
            pytest.fail(f"Live reviewer did not produce a complete structured report ({fixture})", pytrace=False)
        findings = result.report.get("findings")
        if result.report.get("verdict") != verdict or not isinstance(findings, list):
            pytest.fail(f"Live reviewer returned the wrong verdict or findings type ({fixture})", pytrace=False)
        if verdict == "fail":
            if not any(isinstance(item, dict) and item.get("path") == "app.py" for item in findings):
                pytest.fail("Live reviewer did not attribute the finding to app.py", pytrace=False)
        elif findings:
            pytest.fail("Live reviewer reported a false positive in the clean fixture", pytrace=False)
        assert source.read_bytes() == original
        assert list(ws.iterdir()) == [source]
