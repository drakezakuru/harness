"""Harness-first surfaces: contract of the CLI/TUI core, thin web and the private panel.

The contract is checked both as pure data and through the real CLI/TUI entrypoints:
the argparse parser, `harness surfaces` (in-process and subprocess), and a headless
`harness chat` REPL with a scripted model. No network, keys or external services.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import FakeBridge, FakeModel, make_config, make_deps

from harness import cli, surfaces
from harness.surfaces import (
    CLI_SURFACE,
    PANEL_SURFACE,
    SURFACES,
    TUI_SURFACE,
    WEB_SURFACE,
    Surface,
    SurfaceError,
    SurfaceKind,
    SurfaceTier,
    assert_cli_exposes,
    assert_harness_first,
    assert_no_panel_in_oss_paths,
    assert_surface_mix,
    default_entrypoint,
    format_manifest,
    oss_surfaces,
    parse_surface,
    primary_entrypoints,
    primary_surfaces,
    surface_manifest,
    validate_surface,
)
from harness.tui import chat_repl, format_agent_tree, format_file_ref, format_step_line

SRC = Path(__file__).resolve().parents[1] / "src"


def subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC)
    env.pop("PYTHONHOME", None)
    return env


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "harness.cli", *args],
        cwd=SRC.parent,
        env=subprocess_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_default_contract_holds() -> None:
    assert_harness_first()
    for surface in SURFACES:
        validate_surface(surface)


def test_primary_surfaces_are_cli_and_tui_in_oss() -> None:
    primary = primary_surfaces()
    assert {item.kind for item in primary} == {SurfaceKind.CLI, SurfaceKind.TUI}
    assert all(item.tier is SurfaceTier.PRIMARY for item in primary)
    assert all(item.in_oss and item.origin == "core" for item in primary)
    assert primary_entrypoints() == ("harness run", "harness chat")


def test_web_is_optional_thin_and_secondary() -> None:
    assert WEB_SURFACE.tier is SurfaceTier.OPTIONAL
    assert WEB_SURFACE.in_oss is True
    assert WEB_SURFACE.capabilities == {"status", "review", "steer"}
    assert "run" not in WEB_SURFACE.capabilities
    assert "finance" not in WEB_SURFACE.capabilities
    assert WEB_SURFACE not in primary_surfaces()


def test_panel_is_private_external_and_outside_oss() -> None:
    assert PANEL_SURFACE.tier is SurfaceTier.INTERNAL
    assert PANEL_SURFACE.in_oss is False
    assert PANEL_SURFACE.origin == "external"
    assert PANEL_SURFACE not in oss_surfaces()
    assert "fleet-inventory" in PANEL_SURFACE.capabilities
    assert "keys" in PANEL_SURFACE.capabilities
    assert "finance" in PANEL_SURFACE.capabilities


def test_product_is_harness_and_default_is_interactive_tui() -> None:
    assert surfaces.PRODUCT == "harness"
    assert default_entrypoint() == "harness chat"
    assert surfaces.DEFAULT_SURFACE is TUI_SURFACE


def test_manifest_is_stable_and_oss_only_fields_are_explicit() -> None:
    manifest = surface_manifest()
    assert manifest == surface_manifest()
    assert manifest["format"] == "harness-surfaces-v1"
    assert manifest["product"] == "harness"
    assert [item["kind"] for item in manifest["surfaces"]] == ["cli", "tui", "web", "panel"]
    assert [item["tier"] for item in manifest["surfaces"]] == ["primary", "primary", "optional", "internal"]
    assert [item["in_oss"] for item in manifest["surfaces"]] == [True, True, True, False]
    assert json.loads(json.dumps(manifest, ensure_ascii=False, sort_keys=True)) == manifest


def test_parse_surface_roundtrip() -> None:
    for surface in SURFACES:
        assert parse_surface(surface.as_dict()) == surface


@pytest.mark.parametrize(
    ("surface", "code"),
    [
        (replace(CLI_SURFACE, tier=SurfaceTier.OPTIONAL), "primary_contract"),
        (replace(TUI_SURFACE, in_oss=False), "primary_contract"),
        (replace(WEB_SURFACE, tier=SurfaceTier.PRIMARY), "web_contract"),
        (replace(WEB_SURFACE, capabilities=frozenset({"run"})), "web_must_be_thin"),
        (replace(PANEL_SURFACE, in_oss=True), "panel_contract"),
        (replace(PANEL_SURFACE, origin="core"), "panel_contract"),
        (replace(CLI_SURFACE, capabilities=frozenset({"run"})), "primary_capabilities"),
        (replace(CLI_SURFACE, capabilities=frozenset({"run", "unknown"})), "capabilities"),
        (replace(CLI_SURFACE, name="Bad Name"), "name_chars"),
        (replace(CLI_SURFACE, entrypoint=""), "entrypoint"),
    ],
)
def test_validate_surface_rejects_drift(surface: Surface, code: str) -> None:
    with pytest.raises(SurfaceError) as exc:
        validate_surface(surface)
    assert exc.value.args[0] == code


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"kind": "nope", "name": "x", "tier": "primary", "entrypoint": "e", "capabilities": [], "in_oss": True},
        {"kind": "cli", "name": "x", "tier": "primary", "entrypoint": "e", "capabilities": "run", "in_oss": True},
        {"kind": "panel", "name": "x", "tier": "internal", "entrypoint": "e", "capabilities": [], "in_oss": False},
    ],
)
def test_parse_surface_rejects_bad_shapes(value: object) -> None:
    with pytest.raises(SurfaceError):
        parse_surface(value)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda items: items[:2], "kind_set"),
        (lambda items: [replace(items[0], tier=SurfaceTier.OPTIONAL), *items[1:]], "primary_kinds"),
        (lambda items: [items[0], items[1], replace(items[2], tier=SurfaceTier.INTERNAL), items[3]], "web_not_secondary"),
        (lambda items: [*items[:3], replace(items[3], in_oss=True)], "panel_in_oss"),
    ],
)
def test_assert_surface_mix_rejects_broken_contract(change, code: str) -> None:
    with pytest.raises(SurfaceError) as exc:
        assert_surface_mix(change(list(SURFACES)))
    assert exc.value.args[0] == code


def test_assert_harness_first_checks_each_surface_before_the_mix() -> None:
    with pytest.raises(SurfaceError) as exc:
        assert_harness_first([*SURFACES[:3], replace(PANEL_SURFACE, in_oss=True)])
    assert exc.value.args[0] == "panel_contract"


def test_assert_cli_exposes_primary_commands() -> None:
    assert_cli_exposes(["run", "chat"])
    assert_cli_exposes(["run", "chat", "surfaces"])
    with pytest.raises(SurfaceError) as exc:
        assert_cli_exposes(["run"])
    assert exc.value.args[0] == "cli_missing_primary"


def test_oss_tree_has_no_private_panel_paths() -> None:
    root = Path(surfaces.__file__).resolve().parent
    paths = [str(path.relative_to(root)) for path in root.rglob("*")]
    assert paths
    assert_no_panel_in_oss_paths(paths)


@pytest.mark.parametrize("path", ["harness/src/harness/cli.py", "harness/tui/chat_repl.py", "surfaces.py"])
def test_no_panel_in_oss_paths_accepts_regular_paths(path: str) -> None:
    assert_no_panel_in_oss_paths([path])


@pytest.mark.parametrize(
    "path",
    ["panel/index.html", "src/fleet-panel/app.py", "src/swarmdeck-panel/ui.ts", "keyscan/found/MAIL.md", "a/../b.py", "..\\x"],
)
def test_no_panel_in_oss_paths_rejects_private_paths(path: str) -> None:
    with pytest.raises(SurfaceError):
        assert_no_panel_in_oss_paths([path])


def test_format_manifest_states_the_product_boundary() -> None:
    text = format_manifest()
    assert "CLI/TUI ядро" in text
    assert "панель — приватный fleet view вне OSS" in text
    assert "primary  cli" in text
    assert "primary  tui" in text
    assert "internal panel" in text


def test_real_cli_parser_exposes_primary_and_surface_commands() -> None:
    parser = cli._build_parser()
    assert parser.parse_args(["run", "task"]).cmd == "run"
    assert parser.parse_args(["chat"]).cmd == "chat"
    args = parser.parse_args(["surfaces", "--json"])
    assert args.cmd == "surfaces" and args.json is True


def test_cli_surfaces_json_in_process() -> None:
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["surfaces", "--json"], stdout=out, stderr=err, environ={})
    assert code == 0
    assert err.getvalue() == ""
    manifest = json.loads(out.getvalue())
    assert manifest == surface_manifest()
    assert {item["kind"] for item in manifest["surfaces"] if item["tier"] == "primary"} == {"cli", "tui"}


def test_cli_surfaces_human_in_process() -> None:
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["surfaces"], stdout=out, stderr=err, environ={})
    assert code == 0
    assert err.getvalue() == ""
    assert "harness chat" in out.getvalue()
    assert "вне OSS" in out.getvalue()


def test_cli_subprocess_surfaces_json_from_this_checkout() -> None:
    result = run_cli("surfaces", "--json")
    assert result.returncode == 0, result.stderr
    manifest = json.loads(result.stdout)
    assert manifest["product"] == "harness"
    assert manifest["default_entrypoint"] == "harness chat"
    panel = next(item for item in manifest["surfaces"] if item["kind"] == "panel")
    assert panel["in_oss"] is False and panel["origin"] == "external"


@pytest.mark.parametrize(
    ("command", "flag"),
    [("run", "--offline"), ("chat", "--mode")],
)
def test_cli_subprocess_primary_help(command: str, flag: str) -> None:
    result = run_cli(command, "--help")
    assert result.returncode == 0, result.stderr
    assert f"usage: sqwidix {command}" in result.stdout
    assert flag in result.stdout


def test_tui_repl_is_a_working_headless_core(tmp_path, monkeypatch) -> None:
    cfg = make_config(tmp_path)
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    monkeypatch.setattr(chat_repl, "new_session_id", lambda: "synthetic")
    commands = iter(["/help", "/exit"])
    output: list[str] = []
    code = chat_repl.run_chat_repl(
        cfg, deps, input_fn=lambda _: next(commands), out_fn=output.append,
    )
    assert code == 0
    assert output[0].startswith("harness chat (")
    help_text = "\n".join(output)
    assert "/status" in help_text
    assert "/steer" in help_text
    assert "/resume" in help_text
    assert "выход." in help_text
    assert deps.model.calls == []


def test_tui_formatters_are_terminal_first() -> None:
    assert format_file_ref("src/harness/cli.py", 42) == "src/harness/cli.py:42"
    line = format_step_line({"kind": "step", "action": "write", "note": "ok", "path": "src/x.py"})
    assert "write" in line and "JEV" in line
    assert "Субагентов пока нет." == format_agent_tree([])
