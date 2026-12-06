from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/run-live-acceptance.sh"


def _make_stub_python(tmp_path: Path, behavior: str) -> tuple[Path, Path]:
    counter = tmp_path / "calls.txt"
    stub = tmp_path / "stub_python.py"
    stub.write_text(
        f"""#!{sys.executable}
import os, sys
from pathlib import Path

if len(sys.argv) >= 3 and sys.argv[1] == "-c":
    from sqwidix.live_provider import LIVE_BASE_URL, LIVE_MODEL
    print(LIVE_BASE_URL, LIVE_MODEL)
    raise SystemExit(0)

counter = Path({str(counter)!r})
n = int(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text(str(n))

mode = {behavior!r}
if mode == "auth_401":
    print("Failed: HTTP 401 unauthorized", file=sys.stderr)
    raise SystemExit(1)
if mode == "auth_403":
    print("Failed: HTTP 403 forbidden", file=sys.stderr)
    raise SystemExit(1)
if mode == "invalid_config":
    print("Invalid SQWIDIX_LIVE_CONFIG or key_file", file=sys.stderr)
    raise SystemExit(1)
if mode == "usage_exit_2":
    print("ERROR: bad pytest usage", file=sys.stderr)
    raise SystemExit(2)
if mode == "transient_then_pass":
    if n < 3:
        print("Failed: Live provider failed: model_error (known_bug); not retried (HTTP 503)")
        raise SystemExit(1)
    print("1 passed in 1.00s")
    raise SystemExit(0)
if mode == "transient_always_fail":
    print("Failed: Live provider failed: model_error (clean_repo); HTTP 429")
    raise SystemExit(1)
raise SystemExit(0)
""",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    cfg = tmp_path / "live.toml"
    cfg.write_text("[model]\n", encoding="utf-8")
    cfg.chmod(stat.S_IRUSR | stat.S_IWUSR)
    return stub, counter


def _run_script(tmp_path: Path, behavior: str, delays: str = "0 0") -> tuple[subprocess.CompletedProcess[str], int]:
    stub, counter = _make_stub_python(tmp_path, behavior)
    env = {
        **os.environ,
        "PYTHON": str(stub),
        "SQWIDIX_LIVE_CONFIG": str(tmp_path / "live.toml"),
        "SQWIDIX_LIVE_RETRY_DELAYS": delays,
    }
    proc = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, env=env, timeout=30)
    calls = int(counter.read_text()) if counter.exists() else 0
    return proc, calls


def test_run_live_acceptance_stops_immediately_on_non_transient_errors(tmp_path: Path) -> None:
    for mode in ("auth_401", "auth_403", "invalid_config", "usage_exit_2"):
        sub = tmp_path / mode
        sub.mkdir()
        proc, calls = _run_script(sub, mode)
        assert proc.returncode != 0
        assert calls == 1, f"{mode} must not be retried, got {calls} calls"


def test_run_live_acceptance_retries_transient_and_succeeds(tmp_path: Path) -> None:
    proc, calls = _run_script(tmp_path, "transient_then_pass", delays="0 0")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert calls == 3
    assert "status=0" in proc.stdout


def test_run_live_acceptance_exhausts_transient_retries(tmp_path: Path) -> None:
    proc, calls = _run_script(tmp_path, "transient_always_fail", delays="0 0")
    assert proc.returncode == 1
    assert calls == 3
    assert "status=1" in proc.stdout
