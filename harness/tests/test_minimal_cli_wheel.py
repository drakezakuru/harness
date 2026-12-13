"""Pytest wiring for S133-14 minimal CLI wheel static contract (`packaging_checks/minimal_cli_wheel.py`)."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tomllib
import unittest
import zipfile
from pathlib import Path

PACKAGING_DIR = Path(__file__).resolve().parents[1] / "packaging_checks"
PACKAGE_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = PACKAGE_DIR / "src"

if str(PACKAGING_DIR) not in sys.path:
    sys.path.insert(0, str(PACKAGING_DIR))

import minimal_cli_wheel  # noqa: E402
import test_minimal_cli_wheel as packaging_unit_tests  # noqa: E402


def test_packaging_checks_unittest_suite_passes() -> None:
    suite = unittest.defaultTestLoader.loadTestsFromModule(packaging_unit_tests)
    result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=1).run(suite)
    assert result.wasSuccessful(), result.errors + result.failures


def test_core_cli_and_parser_match_static_surface() -> None:
    cli_src = (SRC_DIR / "harness" / "cli.py").read_text(encoding="utf-8")
    parser_src = (SRC_DIR / "harness" / "cli_parser.py").read_text(encoding="utf-8")
    assert minimal_cli_wheel.inspect_surface(cli_src, parser_src) == []


def test_core_source_tree_has_no_extra_only_modules() -> None:
    offenders = [
        path.relative_to(SRC_DIR).as_posix()
        for path in sorted(SRC_DIR.rglob("*"))
        if path.is_file() and path.suffix in {".py", ".pyc", ".pyd", ".so"}
        and minimal_cli_wheel._extra_only(path.relative_to(SRC_DIR).as_posix().replace("/", "."))
    ]
    assert offenders == []


def test_core_pyproject_and_assembled_wheel_pass_contract() -> None:
    pyproject = tomllib.loads((PACKAGE_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    assert project["name"] == "sqwidix"
    assert project["dependencies"] == []
    assert project["scripts"] == {"sqwidix": "sqwidix.cli:main", "harness": "sqwidix.cli:main"}
    assert "entry-points" not in project

    version = project["version"]
    dist_info = f"sqwidix-{version}.dist-info"
    meta_lines = [
        "Metadata-Version: 2.3",
        f"Name: {project['name']}",
        f"Version: {version}",
    ]
    for extra, deps in project.get("optional-dependencies", {}).items():
        meta_lines.append(f"Provides-Extra: {extra}")
        for dep in deps:
            meta_lines.append(f'Requires-Dist: {dep}; extra == "{extra}"')

    entry_points = "[console_scripts]\n" + "\n".join(
        f"{name} = {target}" for name, target in project["scripts"].items()
    ) + "\n"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{dist_info}/METADATA", "\n".join(meta_lines) + "\n")
        zf.writestr(f"{dist_info}/entry_points.txt", entry_points)
        for path in sorted(SRC_DIR.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                zf.write(path, path.relative_to(SRC_DIR).as_posix())
    buf.seek(0)
    assert minimal_cli_wheel.inspect_wheel(buf) == []


def test_core_cli_without_remote_reports_actionable_unavailable(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = str(SRC_DIR)
    env["HOME"] = str(tmp_path)

    surfaces = subprocess.run(
        [sys.executable, "-I", "-B", "-S", "-c",
         f"import sys; sys.path.insert(0, {str(SRC_DIR)!r}); from sqwidix.cli import main; raise SystemExit(main(['surfaces', '--json']))"],
        cwd=tmp_path, env=env, text=True, capture_output=True, timeout=15,
    )
    assert surfaces.returncode == 0, surfaces.stderr

    remote = subprocess.run(
        [sys.executable, "-I", "-B", "-S", "-c",
         f"import sys; sys.path.insert(0, {str(SRC_DIR)!r}); from sqwidix.cli import main; raise SystemExit(main(['sync', 'preview', '--json']))"],
        cwd=tmp_path, env=env, text=True, capture_output=True, timeout=15,
    )
    assert remote.returncode == 4, (remote.returncode, remote.stdout, remote.stderr)
    assert "sqwidix-remote" in remote.stderr
