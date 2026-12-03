"""Exercise the generator CLI in an isolated checkout with a synthetic policy."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path("scripts/gen_secret_paths.py")
SOURCE = Path("harness/src/harness/secret_paths.json")
TS = Path("harness-app/src/shared/secretPaths.generated.ts")
RS = Path("harness-app/src-tauri/src/secret_paths_generated.rs")


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    for path in (SCRIPT, SOURCE, TS, RS):
        (tmp_path / path).parent.mkdir(parents=True)
    generator = Path(__file__).resolve().parents[2] / SCRIPT
    (tmp_path / SCRIPT).write_bytes(generator.read_bytes())
    (tmp_path / SOURCE).write_text(
        json.dumps({
            "version": 7,
            "components": ["fixture-marker"],
            "prefixes": [],
            "suffixes": [],
            "exact_names": [],
            "read_allowlist_exact": [],
            "read_allowlist_suffixes": [],
            "vcs_and_config_components": [],
            "vcs_and_config_exact": [],
        }),
        encoding="utf-8",
    )
    return tmp_path


def _run(checkout: Path, *flags: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(checkout / SCRIPT), *flags],
        cwd=checkout,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


def _outputs(checkout: Path) -> dict[Path, tuple[bytes, int, int, int]]:
    result = {}
    for rel in (TS, RS):
        path = checkout / rel
        stat = path.stat()
        result[rel] = (path.read_bytes(), stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino)
    return result


def test_check_clean_without_rewriting(checkout: Path) -> None:
    generated = _run(checkout, "--write")
    assert generated.returncode == 0, generated.stderr
    before = _outputs(checkout)

    checked = _run(checkout, "--check")

    assert checked.returncode == 0, checked.stderr
    assert _outputs(checkout) == before


@pytest.mark.parametrize(
    ("target", "original", "replacement"),
    [(TS, b"= 7 as const", b"= 8 as const"), (RS, b"\n", b"\r\n")],
    ids=["ts-one-character", "rust-line-ending"],
)
def test_check_reports_drift_without_repairing(
    checkout: Path, target: Path, original: bytes, replacement: bytes,
) -> None:
    generated = _run(checkout, "--write")
    assert generated.returncode == 0, generated.stderr
    path = checkout / target
    clean = path.read_bytes()
    changed = clean.replace(original, replacement, 1)
    assert changed != clean
    path.write_bytes(changed)
    drifted = _outputs(checkout)

    checked = _run(checkout, "--check")

    assert checked.returncode == 1
    assert target.as_posix() in checked.stderr
    unaffected = RS if target == TS else TS
    assert unaffected.as_posix() not in checked.stderr
    assert "--write" in checked.stderr
    assert _outputs(checkout) == drifted


def test_check_does_not_create_missing_outputs(checkout: Path) -> None:
    checked = _run(checkout, "--check")

    assert checked.returncode == 1
    for output in (TS, RS):
        assert output.as_posix() in checked.stderr
        assert not (checkout / output).exists()


def test_write_restores_stale_and_missing_outputs(checkout: Path) -> None:
    generated = _run(checkout, "--write")
    assert generated.returncode == 0, generated.stderr
    ts, rs = checkout / TS, checkout / RS
    expected = (ts.read_bytes(), rs.read_bytes())
    assert all(b"fixture-marker" in output for output in expected)
    ts.write_bytes(b"stale fixture\n")
    rs.unlink()

    rewritten = _run(checkout, "--write")

    assert rewritten.returncode == 0, rewritten.stderr
    assert (ts.read_bytes(), rs.read_bytes()) == expected


@pytest.mark.parametrize("flags", [(), ("--writ",), ("--unknown",), ("--check", "--write")])
def test_requires_exactly_one_explicit_mode(checkout: Path, flags: tuple[str, ...]) -> None:
    invalid = _run(checkout, *flags)

    assert invalid.returncode == 2
    assert not (checkout / TS).exists()
    assert not (checkout / RS).exists()
