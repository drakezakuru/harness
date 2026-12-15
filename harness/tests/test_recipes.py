"""S134-09: local data, validation and explicit fake execution boundaries only."""

from __future__ import annotations

import io
import json
import subprocess
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

import pytest

from sqwidix import recipes
from sqwidix.config import Config, ModelConfig, PermissionsConfig, VerificationConfig, WorkspaceConfig
from sqwidix.limits import Limits
from sqwidix.plugins import PluginManifest, PluginRegistry
from sqwidix.recipe_yaml import MAX_BYTES, RecipeYamlError
from sqwidix.recipes import (
    RecipeError, check_argv, load_recipe, make_deeplink, parse_deeplink, parse_params,
    parse_recipe, render, run_config, run_recipe, validate_extensions,
)
from sqwidix.trust import TRUST_STORE_ENV, TrustStore


def raw(**overrides):
    return {
        "version": 1, "title": "Local checks", "description": "Unit tests",
        "parameters": [{"name": "module", "required": True, "description": "local module"}, {"name": "other"}],
        "prompt": "Run {{ module }} / {{other}}", "deeplink": True,
        **overrides,
    }


@pytest.fixture
def local(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setenv(TRUST_STORE_ENV, str(tmp_path / "trust" / "trusted.toml"))
    TrustStore().trust(root)
    return Config(workspace=WorkspaceConfig(str(root)), verification=VerificationConfig({"units": ("pytest", "-q")}))


@pytest.fixture
def source(local):
    root = Path(local.workspace.root)
    relative = "recipes/локально & +.yaml"
    path = root / relative
    path.parent.mkdir()
    path.write_text(json.dumps(raw()))
    return root, relative


def test_complete_schema_and_one_pass_params():
    recipe = parse_recipe(raw(extensions=["skill:python-tests", "mcp:pytest"],
                              settings={"model": "fast", "permission_mode": "careful",
                                        "max_steps": 20, "max_seconds": 900},
                              retry={"max_retries": 1, "timeout_s": 300, "on_failure": "stop",
                                     "success_check": "shell:pytest -q"}))
    assert recipe.retry.success_check == ("pytest", "-q")
    assert recipe.settings.max_steps == 20 and recipe.settings.max_seconds == 900
    assert recipe.parameters[0].required and not recipe.parameters[1].required
    assert render(recipe, {"module": r"{{other}} \1 $value"}) == r"Run {{other}} \1 $value / "
    assert render(recipe, parse_params(["module=x=y", "other=units"])) == "Run x=y / units"
    assert parse_recipe({"version": 1, "title": "test", "prompt": "run"}).deeplink is False


def test_parameter_defaults_apply_when_absent_and_never_overridden_by_required():
    recipe = parse_recipe(raw(parameters=[
        {"name": "module", "required": True},
        {"name": "other", "default": "units"},
    ]))
    assert recipe.parameters[1].default == "units"
    assert render(recipe, {"module": "core"}) == "Run core / units"
    assert render(recipe, {"module": "core", "other": "custom"}) == "Run core / custom"
    # Non-string scalars are rendered as text; bool stays lowercase.
    recipe = parse_recipe(raw(parameters=[{"name": "module"}, {"name": "other", "default": True}]))
    assert render(recipe, {"module": "core"}) == "Run core / true"


@pytest.mark.parametrize("change", [
    {"version": 2}, {"version": True}, {"version": "1"}, {"description": None},
    {"title": " "}, {"title": 1}, {"prompt": None}, {"prompt": ""}, {"prompt": "{{bad}}"},
    {"prompt": "{{module"}, {"prompt": "{{ module | upper }}"}, {"prompt": "bad }}"},
    {"extra": 0}, {"deeplink": 1}, {"deeplink": "yes"},
    {"parameters": {}}, {"parameters": [{"name": "module"}, {"name": "module"}]},
    {"parameters": [{"name": "module", "required": 1}]},
    {"parameters": [{"name": "module", "default": []}]},
    {"parameters": [{"name": "module", "required": True, "default": "x"}]},
    {"parameters": [{"name": "module", "default": "sk-" + "live-1234567890abcdef"}]},
    {"parameters": [{"name": "x.a"}]},
    {"extensions": "mcp:foo"}, {"extensions": ["mcp:"]}, {"extensions": ["mcp:*"]},
    {"extensions": ["skill:../x"]}, {"extensions": ["unknown:x"]}, {"extensions": [1]},
    {"extensions": ["plugin:unit", "unit"]}, {"settings": []}, {"retry": None},
    {"settings": {"model": None}}, {"settings": {"model": "http://invalid"}},
    {"settings": {"permission_mode": "never"}}, {"settings": {"permission_mode": "ultra"}},
    {"settings": {"max_steps": False}}, {"settings": {"max_steps": 0}}, {"settings": {"max_steps": 501}},
    {"settings": {"max_seconds": 59}}, {"settings": {"max_seconds": 86401}},
    {"settings": {"tokens": 1}}, {"settings": {"max_kb": 1}}, {"settings": {"context_kb": 1}},
    {"settings": {"other": "ignored"}}, {"retry": {"max_retries": 6}}, {"retry": {"max_retries": -1}},
    {"retry": {"timeout_s": True}}, {"retry": {"timeout_s": 0}}, {"retry": {"timeout_s": 3601}},
    {"retry": {"on_failure": "pass"}}, {"retry": {"extra": 0}},
])
def test_schema_is_closed(change):
    with pytest.raises(RecipeError):
        parse_recipe(raw(**change))


@pytest.mark.parametrize("values", [[], ["other=units"], ["module="], ["module= "], ["module"],
                                    ["module=x", "module=y"], ["module=x", "extra=y"], ["=a"]])
def test_parameter_errors(values):
    with pytest.raises(RecipeError, match="recipe_parameter_invalid"):
        render(parse_recipe(raw()), parse_params(values))


@pytest.mark.parametrize("text", ["pytest -q", "python -m pytest -x tests/test_math.py",
                                  "ruff check .", "mypy --strict src/"])
def test_literals_become_argv(text):
    assert check_argv("shell:" + text) == tuple(text.split())


@pytest.mark.parametrize("text", [
    None, "pytest", "shell:", "shell: ", "shell:python -m other", "shell:pytest; another",
    "shell:pytest|other", "shell:pytest && other", "shell:pytest\nother", "shell:pytest $(x)",
    "shell:pytest {{ module }}", "shell:pytest -p plugin", "shell:pytest @args",
    "shell:pytest --rootdir /", "shell:pytest ../tests", "shell:pytest tests/../x",
    "shell:pytest /tmp/x", "shell:pytest .git", "shell:ruff check --fix", "shell:mypy --config-file x",
])
def test_rejected_checks(text):
    with pytest.raises(RecipeError, match="recipe_check_rejected"):
        parse_recipe(raw(retry={"success_check": text}))


def test_extensions_use_p1_registry_and_patterns():
    registry = PluginRegistry.builtin()
    registry.add(PluginManifest("unit", "Unit", "1.0.0", kind="skills"))
    registry.add(PluginManifest("old", "Old", "1.0.0", kind="mcp", engines="<0.0.1"))
    recipe = parse_recipe(raw(extensions=["skill:unit", "builtin.policy"]))
    validate_extensions(recipe, registry, ["-*", "unit"])
    with pytest.raises(RecipeError, match="recipe_extension_disabled"):
        validate_extensions(recipe, registry, ["-u*"])
    for ext in ("mcp:unit", "skill:other"):
        with pytest.raises(RecipeError, match="recipe_extension_missing"):
            validate_extensions(parse_recipe(raw(extensions=[ext])), registry)
    with pytest.raises(RecipeError, match="recipe_extension_incompatible"):
        validate_extensions(parse_recipe(raw(extensions=["mcp:old"])), registry)


def test_links_round_trip_only_declared_fields_and_no_execution(source):
    workspace, file = source
    params = {"other": "a+b & b", "module": "юнит=1"}
    url = make_deeplink(workspace, str(workspace / file), params)
    assert url.startswith("sqwidix://recipe/run?file=recipes/")
    assert str(workspace) not in url
    assert parse_deeplink(workspace, url) == (file, params)
    for bad in (url + "#fragment", url + "&file=again", url + "&extra=y", url + "&param.other=x",
                url.replace("run?", "render?"), url.replace("%2B", "%XX"), url + "&param.extra=x",
                url.replace("sqwidix:", "https:"), url + "&param.module=%ff"):
        with pytest.raises(RecipeError):
            parse_deeplink(workspace, bad)
    (workspace / file).write_text(json.dumps(raw(deeplink=False)))
    with pytest.raises(RecipeError, match="recipe_deeplink_disabled"):
        parse_deeplink(workspace, url)


@pytest.mark.parametrize("file", ["../test.yml", "/etc/example", r"..\recipe", "C:/example", "a//b",
                                  "a/../b", "%2e%2e/recipe.yaml", ".git/config", "path\x00name", ""])
def test_link_paths_cannot_escape(source, file):
    workspace, _ = source
    with pytest.raises(RecipeError, match="recipe_path_rejected"):
        parse_deeplink(workspace, "sqwidix://recipe/run?file=" + quote(file))


def test_recipe_reads_are_bounded_and_do_not_follow_links(source):
    workspace, file = source
    (workspace / "indirect").symlink_to(workspace / file)
    (workspace / "parent").symlink_to(workspace / "recipes", target_is_directory=True)
    (workspace / "hard").hardlink_to(workspace / file)
    for name in ("indirect", f"parent/{Path(file).name}", "hard", file, "recipes"):
        with pytest.raises(RecipeError, match="recipe_path_rejected"):
            load_recipe(workspace, name)
    (workspace / "big").write_bytes(b"x" * (MAX_BYTES + 1))
    with pytest.raises(RecipeYamlError):
        load_recipe(workspace, "big")


def test_non_public_or_controlled_parameters_never_enter_links(source):
    workspace, file = source
    (workspace / file).write_text(json.dumps(raw(parameters=[{"name": "api_key"}], prompt="{{api_key}}")))
    with pytest.raises(RecipeError, match="recipe_parameter_invalid"):
        make_deeplink(workspace, file, {"api_key": "demo"})
    with pytest.raises(RecipeError, match="recipe_parameter_invalid"):
        render(parse_recipe(raw()), {"module": "line\nbreak"})


def test_limits_can_only_tighten_and_no_other_route_is_selected(local):
    cfg = replace(local, limits=Limits(steps=7, seconds=900, cycles=2), model_profiles={"fast": local.model})
    recipe = parse_recipe(raw(settings={"max_steps": 500, "max_seconds": 86400, "model": "fast"}))
    adjusted = run_config(cfg, recipe.settings, max_steps=11, max_seconds=60)
    assert adjusted.limits == Limits(steps=7, seconds=60, cycles=2)
    assert adjusted.model is cfg.model and not adjusted.model_profiles
    assert cfg.limits.seconds == 900 and cfg.model_profiles == {"fast": cfg.model}
    for overrides in ({"max_steps": True}, {"max_seconds": 1}, {"max_steps": 501}):
        with pytest.raises(RecipeError):
            run_config(cfg, recipe.settings, **overrides)
    with pytest.raises(RecipeError, match="recipe_profile_rejected"):
        run_config(local, recipe.settings)
    for other in (replace(local, model=ModelConfig(base_url="https://model.invalid/v1")),
                  replace(local, fallback_model=ModelConfig(input_usd_per_mtok=1)), replace(local, server=object())):
        with pytest.raises(RecipeError, match="recipe_local_only"):
            run_config(other, parse_recipe(raw()).settings)


def checked_recipe(action="retry", attempts=2):
    return parse_recipe(raw(retry={"success_check": "shell:pytest -q", "timeout_s": 23,
                                   "max_retries": attempts, "on_failure": action}))


@pytest.mark.parametrize(("policy", "retries", "returns", "attempts", "exit_code", "status"), [
    ("stop", 2, [1], 1, 1, "check_failed"),
    ("continue", 2, [1], 1, 0, "continued_after_failure"),
    ("retry", 0, [1], 1, 1, "check_failed"),
    ("retry", 1, [1, 0], 2, 0, "passed"),
    ("retry", 2, [1, 1, 1], 3, 1, "check_failed"),
    ("retry", 1, ["timeout", 0], 2, 0, "passed"),
    ("retry", 1, ["timeout", "timeout"], 2, 1, "check_timeout"),
    ("continue", 1, [2], 1, 1, "check_error"),
    ("continue", 1, ["missing"], 1, 1, "check_unavailable"),
])
def test_retry_check_events_do_not_include_prompt_or_process_output(
    local, policy, retries, returns, attempts, exit_code, status,
):
    calls, events = [], []
    outcomes = iter(returns)

    def fake_check(workspace, argv, timeout):
        assert workspace == Path(local.workspace.root) and argv == ("pytest", "-q") and timeout == 23
        outcome = next(outcomes)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(argv, timeout, output="fixture data")
        if outcome == "missing":
            raise FileNotFoundError("fixture data")
        return outcome

    code = run_recipe(checked_recipe(policy, retries), {"module": "demo"}, local,
                      registry=PluginRegistry.builtin(), runner=lambda prompt, cfg: calls.append(prompt) or 0,
                      emit=events.append, check=fake_check)
    assert code == exit_code and calls == ["Run demo / "] * attempts
    assert [item["type"] for item in events] == ["recipe_started", *(["recipe_retry"] * (attempts - 1)),
                                               "recipe_finished"]
    assert events[-1] == {"type": "recipe_finished", "attempts": attempts, "status": status, "exit_code": code}
    assert "demo" not in json.dumps(events) and "fixture data" not in json.dumps(events)


@pytest.mark.parametrize("code", [1, 2, 4, 5, 6, 130])
def test_run_denial_or_error_never_retries_or_becomes_success(local, code):
    events = []
    result = run_recipe(checked_recipe("continue"), {"module": "core"}, local,
                        registry=PluginRegistry.builtin(), runner=lambda *_: code, emit=events.append,
                        check=lambda *_: pytest.fail("unauthorized check"))
    assert result == code and events[-1]["attempts"] == 1 and events[-1]["status"] == "run_failed"


def test_preflight_and_policy_stop_before_runner(local):
    def deny(recipe, cfg, reason):
        with pytest.raises(RecipeError, match=reason):
            run_recipe(recipe, {"module": "core"}, cfg, registry=PluginRegistry.builtin(),
                       emit=lambda *_: pytest.fail("unexpected start"), runner=lambda *_: pytest.fail("unexpected run"))

    deny(parse_recipe(raw(extensions=["skill:missing"])), local, "recipe_extension_missing")
    deny(checked_recipe(), replace(local, verification=VerificationConfig()), "recipe_check_rejected")
    for effect in ("deny", "ask"):
        policy = PermissionsConfig(({"action": "*", "resource": "any", "effect": effect},))
        deny(checked_recipe(), replace(local, permissions=policy), "recipe_permission_required")
    TrustStore().untrust(local.workspace.root)
    deny(checked_recipe(), local, "recipe_permission_required")


def test_execution_rechecks_trust_after_headless(local):
    def revoke(*_):
        TrustStore().untrust(local.workspace.root)
        return 0

    events = []
    with pytest.raises(RecipeError, match="recipe_permission_required"):
        run_recipe(checked_recipe(), {"module": "core"}, local, registry=PluginRegistry.builtin(),
                   runner=revoke, emit=events.append, check=lambda *_: pytest.fail("trust was revoked"))
    assert events[-1]["exit_code"] != 0


def test_bounded_argv_and_minimal_environment(local, monkeypatch):
    calls = []

    def fake(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(recipes.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(recipes, "run_bounded", fake)
    code = run_recipe(checked_recipe(), {"module": "core"}, local, registry=PluginRegistry.builtin(),
                      runner=lambda *_: 0, emit=lambda *_: None)
    assert code == 0 and len(calls) == 1
    argv, kwargs = calls[0]
    assert argv == ["/usr/bin/pytest", "-q"]
    assert kwargs["cwd"] == Path(local.workspace.root) and kwargs["timeout"] == 23
    assert set(kwargs["env"]) == {"PATH", "PYTHONSAFEPATH", "PYTHONNOUSERSITE", "PYTEST_DISABLE_PLUGIN_AUTOLOAD"}


def cli_call(*args):
    from sqwidix import cli

    stdout, stderr = io.StringIO(), io.StringIO()
    code = cli.main(["recipe", *args], stdin=io.StringIO(), stdout=stdout, stderr=stderr)
    return code, stdout.getvalue(), stderr.getvalue()


def test_cli_data_commands_do_not_load_config_or_run(source, monkeypatch):
    from sqwidix import cli

    root, file = source
    # W045-01: every non-data command resolves its config through `choose_config`.
    monkeypatch.setattr(cli, "choose_config", lambda *_a, **_k: pytest.fail("unexpected config"))
    monkeypatch.setattr(cli, "_cmd_run", lambda *_: pytest.fail("unexpected runner"))
    common = (file, "--workdir", str(root))
    code, out, err = cli_call("validate", *common, "--json")
    assert (code, err) == (0, "")
    assert out == '{"ok":true,"version":1,"parameters":2,"extensions":0,"deeplink":true}\n'
    assert cli_call("render", *common, "--param", "module=core") == (0, "Run core / \n", "")
    code, url, err = cli_call("deeplink", *common, "--param", "module=core")
    assert (code, err) == (0, "")
    assert parse_deeplink(root, url.strip()) == (file, {"module": "core"})
    (root / file).write_text("version: 1\nprompt: !invalid data\n")
    code, out, err = cli_call("validate", *common, "--json")
    assert code == 2 and err == ""
    assert json.loads(out) == {"ok": False, "error": "recipe_yaml_unsupported", "line": 2}


def test_cli_run_reuses_headless_without_injecting_flags(source, monkeypatch):
    from sqwidix import cli

    root, file = source
    host = root.parent / "host.toml"
    host.write_text('[workspace]\nroot = "."\n[verification.allowlist]\nunits = ["pytest", "-q"]\n')
    (root / file).write_text(json.dumps(raw(prompt="{{module}}", extensions=["builtin.policy"],
                                           settings={"max_steps": 20, "max_seconds": 600},
                                           retry={"success_check": "shell:pytest -q", "on_failure": "retry",
                                                  "max_retries": 1})))
    calls = []
    results = iter((1, 0))

    def fake_headless(env):
        assert env.args.cmd == "run" and env.args.offline and env.args.ephemeral
        assert env.args.network == "denied" and env.args.mode == "careful" and not env.args.unsafe_auto
        assert env.cfg.limits.steps == 5 and env.cfg.limits.seconds == 180
        assert Path(env.cfg.workspace.root) == root
        calls.append(env.args.prompt)
        return 0

    monkeypatch.setattr(cli, "_cmd_run", fake_headless)
    monkeypatch.setattr(cli, "_default_deps", lambda *_a, **_k: pytest.fail("provider must not start"))
    monkeypatch.setattr(recipes.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(recipes, "run_bounded", lambda argv, **kw: subprocess.CompletedProcess(argv, next(results)))
    code, out, err = cli_call("run", file, "--workdir", str(root), "--config", str(host),
                              "--param", "module=--unsafe-auto", "--max-steps", "5", "--max-seconds", "180")
    assert code == 0 and out == "" and calls == ["--unsafe-auto", "--unsafe-auto"]
    assert "--unsafe-auto" not in err
    assert [json.loads(line)["type"] for line in err.splitlines()] == [
        "recipe_started", "recipe_retry", "recipe_finished",
    ]


def test_cli_rejects_untrusted_missing_and_self_authorized_checks(source, monkeypatch):
    from sqwidix import cli

    root, file = source
    monkeypatch.setattr(cli, "_cmd_run", lambda *_: pytest.fail("unexpected runner"))
    args = ("run", file, "--workdir", str(root), "--param", "module=core")
    (root / file).write_text(json.dumps(raw(extensions=["mcp:unknown"])))
    code, out, err = cli_call(*args)
    assert code == 2 and "recipe_extension_missing" in err
    (root / file).write_text(json.dumps(raw(retry={"success_check": "shell:pytest -q"})))
    (root / "harness.toml").write_text('[workspace]\nroot = "."\n[verification.allowlist]\nunit = ["pytest", "-q"]\n')
    code, out, err = cli_call(*args)
    assert code == 2 and "recipe_check_rejected" in err
    (root / file).write_text(json.dumps(raw()))
    TrustStore().untrust(root)
    code, out, err = cli_call(*args)
    assert code == 2 and "recipe_permission_required" in err
