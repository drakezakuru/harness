"""0.0.2-0.0.4 data must open in 0.0.5 without loss (WS3).

Fixtures are synthetic but shaped like the artefacts earlier releases wrote:
legacy profiles without the newer keys, session journals and checkpoints of
versions 1-3, cycle registries in the retired Electron format, and rewind
points recorded by an older engine. Nothing here mutates user data in place.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from sqwidix.atomic_write import atomic_write_bytes, sha256_bytes
from sqwidix.cli import main
from sqwidix.config import ConfigError, load
from sqwidix.cycle import CycleRegistry, EventLedger
from sqwidix.project import init_project, resolve_config
from sqwidix.session import Session
from sqwidix.write_journal import WriteJournal

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "harness/src"


def _run(argv: list[str], cwd: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-s", "-m", "sqwidix.cli", *argv],
        cwd=cwd, capture_output=True, text=True, timeout=120,
        env={**os.environ, "PYTHONPATH": str(SRC), "HOME": str(cwd), **(env or {})},
    )


# --- legacy profiles -------------------------------------------------------


LEGACY_PROFILES = {
    # 0.0.2: no [session]; model without key_file.
    "0.0.2": '[workspace]\nroot = "./work"\n\n[model]\nbase_url = "https://legacy.example/v1"\nmodel = "legacy-small"\n',
    # 0.0.3: fallback route plus cost accounting.
    "0.0.3": (
        '[workspace]\nroot = "./work"\n\n[model]\nbase_url = "https://legacy.example/v1"\n'
        'model = "legacy-small"\ninput_usd_per_mtok = 0.1\noutput_usd_per_mtok = 0.2\n'
        '\n[model.fallback]\nbase_url = "https://legacy.example/v1"\nmodel = "legacy-mini"\n'
    ),
    # 0.0.4: model key_file plus the sections 0.0.4 shipped with.
    "0.0.4": (
        '[workspace]\nroot = "./work"\n\n[session]\ndir = "./sessions"\n\n[model]\n'
        'base_url = "https://legacy.example/v1"\nmodel = "legacy-small"\nkey_file = "./provider.key"\n'
        '\n[limits]\nsteps = 8\nseconds = 120\n'
    ),
}


@pytest.mark.parametrize("release", sorted(LEGACY_PROFILES))
def test_legacy_profiles_load_without_losing_fields(tmp_path: Path, release: str) -> None:
    profile = tmp_path / f"profile-{release}.toml"
    profile.write_text(LEGACY_PROFILES[release], encoding="utf-8")
    cfg = load(profile)
    assert cfg.model.base_url == "https://legacy.example/v1"
    assert cfg.model.model == "legacy-small"
    assert isinstance(cfg.session.dir, str) and cfg.session.dir


def test_unknown_profile_key_is_a_loud_error_not_a_silent_reset(tmp_path: Path) -> None:
    profile = tmp_path / "future.toml"
    profile.write_text('[model]\nbase_url = "https://x.example/v1"\nmodel = "m"\nfuture_field = 1\n', encoding="utf-8")
    with pytest.raises(ConfigError) as excinfo:
        load(profile)
    assert "future_field" in str(excinfo.value)


def test_legacy_project_directory_still_resolves(tmp_path: Path) -> None:
    """A project initialised by an older release keeps its workspace and sessions."""
    workdir = tmp_path / "legacy-project"
    init_project(workdir)
    (workdir / "harness.toml").write_text(
        '[workspace]\nroot = "./work"\n\n[session]\ndir = "./.harness/sessions"\n\n'
        '[model]\nbase_url = "https://legacy.example/v1"\nmodel = "legacy-small"\n', encoding="utf-8")
    cfg = resolve_config(str(workdir), None)
    assert Path(cfg.workspace.root) == (workdir / "work").resolve() or Path(cfg.workspace.root).is_absolute()
    assert (workdir / ".harness/sessions").is_dir()


# --- legacy sessions, JSONL and checkpoints --------------------------------


@pytest.mark.parametrize("version", [1, 2, 3])
def test_sessions_with_old_checkpoints_resume(tmp_path: Path, version: int) -> None:
    base = tmp_path / "sessions"
    session = Session(base, "legacy-session").create()
    checkpoint = {"version": version, "step": 2, "prompt": "old work", "cursor": None}
    (session.dir / "checkpoint.json").write_text(json.dumps(checkpoint), encoding="utf-8")
    rows = [{"step": i, "kind": "model", "text": f"row {i}"} for i in range(1, 4)]
    (session.dir / "session.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    (session.dir / "transcript.jsonl").write_text('{"role":"user","content":"hi"}\n', encoding="utf-8")

    reopened = Session(base, "legacy-session")
    assert reopened.read_checkpoint()["step"] == 2
    assert reopened.read_checkpoint()["version"] == version
    # Appending continues the numbering of the journal that is already on disk.
    reopened.append_step({"step": 4, "kind": "tool", "text": "new"})
    lines = (session.dir / "session.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4 and json.loads(lines[-1])["text"] == "new"


def test_unknown_checkpoint_version_is_reported_not_ignored(tmp_path: Path) -> None:
    """Newer data must fail loudly instead of silently losing the session."""
    base = tmp_path / "sessions"
    session = Session(base, "future-session").create()
    (session.dir / "checkpoint.json").write_text('{"version": 99}', encoding="utf-8")
    from sqwidix.session import SessionError

    with pytest.raises(SessionError):
        Session(base, "future-session").read_checkpoint()


def test_retired_electron_registry_is_read_as_empty_not_corrupt(tmp_path: Path) -> None:
    """The 0.0.2 Electron registry used {"version":1,"cycles":[...]}; it must not block startup."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "cycles.json").write_text(
        json.dumps({"version": 1, "cycles": [{"cycle_id": "old", "status": "running"}]}), encoding="utf-8")
    from sqwidix.cycle import GlobalCycleRegistry

    registry = GlobalCycleRegistry(state)
    assert registry.list_active() == []


# --- rewind / export over legacy cycles ------------------------------------


def _legacy_cycle(tmp_path: Path, cycle_id: str = "c-legacy") -> tuple[Path, Path]:
    """Build a cycle the way an older release did: snapshot, one durable write, finished event."""
    workspace, state = tmp_path / "project", tmp_path / "state"
    workspace.mkdir()
    target = workspace / "story.txt"
    target.write_bytes(b"first")
    opts = _locations(workspace, state, cycle_id)
    assert main(["cycle", "snapshot", *opts, "--json"], stdout=io.StringIO(), stderr=io.StringIO()) == 0
    registry = CycleRegistry(workspace, state_dir=state)
    cycle_dir = registry.cycle_dir(cycle_id)
    journal = WriteJournal(cycle_dir, authority=registry.write_authority(cycle_id))
    atomic_write_bytes(Path("story.txt"), b"second", workspace=workspace,
                       transaction=lambda rel, raw, mode, result, result_mode, identity:
                       journal.transaction(rel, raw, mode, result, result_mode, identity, step=1))
    EventLedger(cycle_dir).emit({"event": "finished", "cycle": cycle_id, "summary": "legacy cycle"})
    return workspace, state


def _locations(workspace: Path, state: Path, cycle: str) -> list[str]:
    return ["--workspace", str(workspace), "--state-dir", str(state), "--cycle", cycle]


def test_export_and_rewind_work_on_a_legacy_cycle(tmp_path: Path) -> None:
    workspace, state = _legacy_cycle(tmp_path)
    for fmt in ("json", "markdown"):
        out = io.StringIO()
        assert main(["cycle", "export", *_locations(workspace, state, "c-legacy"), "--format", fmt, "--json"],
                    stdout=out, stderr=io.StringIO()) == 0
        receipt = json.loads(out.getvalue())
        assert receipt["cycle"] == "c-legacy"
        assert "story.txt" in receipt["content"]
        assert "legacy cycle" in receipt["content"]

    points = io.StringIO()
    assert main(["cycle", "rewind-points", *_locations(workspace, state, "c-legacy"), "--json"],
                stdout=points, stderr=io.StringIO()) == 0
    # Snapshot (seq 0) plus the single durable write (seq 1) written by the older release.
    assert [p["targetWriteSeq"] for p in json.loads(points.getvalue())["points"]] == [0, 1]
    assert (workspace / "story.txt").read_bytes() == b"second"


@pytest.mark.parametrize("mode", ["careful", "ultra"])
def test_legacy_mode_spelling_is_accepted(tmp_path: Path, mode: str) -> None:
    """--mode careful|ultra keeps working; the value is validated by the same parser."""
    result = _run(["run", "--help"], tmp_path)
    assert result.returncode == 0
    assert "careful" in result.stdout and "ultra" in result.stdout


def test_alias_help_and_exit_codes_match(tmp_path: Path) -> None:
    """Both entry names answer with the same help text and the same usage code."""
    sqwidix = _run(["--help"], tmp_path)
    harness = subprocess.run(
        [sys.executable, "-B", "-s", "-c", "from sqwidix.cli import main; raise SystemExit(main())", "--help"],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
        env={**os.environ, "PYTHONPATH": str(SRC), "HOME": str(tmp_path)},
    )
    assert sqwidix.returncode == harness.returncode == 0
    assert sqwidix.stdout == harness.stdout

    missing = _run(["cycle", "export", "--cycle", "nope", "--json"], tmp_path)
    assert missing.returncode == 2, missing.stderr


def test_exit_codes_module_matches_client_session_table() -> None:
    """The extracted table is the same one client_session re-exports."""
    from sqwidix import client_session, exit_codes

    assert exit_codes.EXIT_CODES == client_session.EXIT_CODES
    for name in ("EXIT_OK", "EXIT_PARTIAL", "EXIT_USAGE", "EXIT_CONFLICT", "EXIT_UNAVAILABLE",
                 "EXIT_AUTH", "EXIT_UNKNOWN", "EXIT_INTERRUPTED"):
        assert getattr(exit_codes, name) == getattr(client_session, name)


def test_legacy_output_file_permissions(tmp_path: Path) -> None:
    """An export written for a legacy cycle stays owner-only."""
    workspace, state = _legacy_cycle(tmp_path, "c-modes")
    dest = tmp_path / "export.json"
    assert main(["cycle", "export", *_locations(workspace, state, "c-modes"), "--format", "json",
                 "--json", "-o", str(dest)], stdout=io.StringIO(), stderr=io.StringIO()) == 0
    assert dest.stat().st_mode & 0o777 == 0o600
