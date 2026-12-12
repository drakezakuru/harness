"""S133-06: манифест, resolve_enabled, реестр и точки расширения (P1-CORE)."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.acceptance import AcceptanceBoard, Criterion
from sqwidix.acp import _failed_note
from sqwidix.actions import ACTIONS, ActionSpec, merged_catalog, validate
from sqwidix.loop import _build, run_task, system_prompt
from sqwidix.plugins import (
    BUILTIN_POLICY_ID,
    BUILTIN_REDACTION_ID,
    MAX_PROMPT_CHARS,
    PluginConflictError,
    PluginError,
    PluginManifest,
    PluginManifestError,
    PluginRegistry,
    ToolResult,
    builtin_manifests,
    ensure_disable_allowed,
    resolve_enabled,
)
from sqwidix.session import MemorySession
from sqwidix.tools import LocalPort, PluginToolPort
from test_port_surface import RecordingPort


def manifest(plugin_id: str = "demo.plugin", **overrides) -> PluginManifest:
    data = {"id": plugin_id, "name": "Demo", "version": "1.2.3"}
    data.update(overrides)
    return PluginManifest.from_dict(data)


# --- манифест ---

def test_manifest_defaults_and_roundtrip():
    m = manifest()
    assert (m.kind, m.engines, m.capabilities, m.builtin, m.disable_allowed, m.exempt) == (
        "plugin", "", (), False, True, ())
    assert PluginManifest.from_dict(m.to_dict()) == m


def test_manifest_full_roundtrip():
    m = PluginManifest.from_dict({
        "id": "skills.python-tests", "name": "Python tests", "version": "0.2.0",
        "kind": "skills", "engines": ">=0.1.5 <0.2.0",
        "capabilities": ["fs.write", "tools.override"], "exempt": ["0.1.5"],
    })
    assert m.capabilities == ("fs.write", "tools.override")
    assert m.exempt == ("0.1.5",)
    assert PluginManifest.from_dict(m.to_dict()) == m


@pytest.mark.parametrize("bad_id", ["Upper", "-leading", "", "a" * 65, "bad/slash", "bad space"])
def test_manifest_rejects_bad_slug(bad_id: str):
    with pytest.raises(PluginManifestError) as exc:
        manifest(bad_id)
    assert exc.value.code == "plugin_manifest_invalid"


@pytest.mark.parametrize("bad_version", ["1.2", "1.2.3.4", "v1.2.3", "1.2.x", "01.2"])
def test_manifest_rejects_bad_version(bad_version: str):
    with pytest.raises(PluginManifestError):
        manifest(version=bad_version)


def test_manifest_rejects_unknown_kind():
    with pytest.raises(PluginManifestError):
        manifest(kind="theme")


def test_manifest_rejects_unknown_key():
    with pytest.raises(PluginManifestError) as exc:
        PluginManifest.from_dict({"id": "a", "name": "A", "version": "1.0.0", "tokens": 100})
    assert "tokens" in str(exc.value)


@pytest.mark.parametrize("missing", ["id", "name", "version"])
def test_manifest_requires_core_fields(missing: str):
    data = {"id": "a", "name": "A", "version": "1.0.0"}
    del data[missing]
    with pytest.raises(PluginManifestError):
        PluginManifest.from_dict(data)


def test_manifest_capabilities_and_exempt_are_strict():
    with pytest.raises(PluginManifestError):
        PluginManifest.from_dict({"id": "a", "name": "A", "version": "1.0.0", "capabilities": "fs.write"})
    with pytest.raises(PluginManifestError):
        manifest(capabilities=["fs.write", "fs.write"])
    with pytest.raises(PluginManifestError):
        manifest(exempt=["0.1"])
    with pytest.raises(PluginManifestError):
        manifest(exempt=["0.1.5", "0.1.5"])


def test_builtin_must_be_protected_and_protection_implies_builtin():
    with pytest.raises(PluginManifestError):
        manifest(builtin=True)  # disable_allowed по умолчанию True
    with pytest.raises(PluginManifestError):
        manifest(disable_allowed=False)  # не builtin, но защищён
    ok = manifest(builtin=True, disable_allowed=False)
    assert ok.builtin and not ok.disable_allowed


def test_registry_rejects_duplicate_id():
    m = manifest()
    with pytest.raises(PluginManifestError) as exc:
        PluginRegistry([m, m])
    assert exc.value.code == "plugin_duplicate_id"


# --- builtins ---

def test_builtin_registry_has_protected_policy_and_redaction():
    reg = PluginRegistry.builtin()
    ids = [m.id for m in reg.manifests]
    assert ids == [BUILTIN_POLICY_ID, BUILTIN_REDACTION_ID]
    for m in reg.manifests:
        assert m.builtin and not m.disable_allowed
        assert m.engines == "*"
        assert resolve_enabled([m], ["-*"]) == {m.id: True}


@pytest.mark.parametrize("plugin_id", [BUILTIN_POLICY_ID, BUILTIN_REDACTION_ID])
def test_disable_builtin_is_protected(plugin_id: str):
    reg = PluginRegistry.builtin()
    with pytest.raises(PluginError) as exc:
        ensure_disable_allowed(reg.get(plugin_id))
    assert exc.value.code == "plugin_protected"


def test_disable_regular_plugin_is_allowed():
    ensure_disable_allowed(manifest())


# --- resolve_enabled ---

def test_resolve_enabled_default_is_on():
    m = manifest()
    assert resolve_enabled([m], []) == {m.id: True}


def test_resolve_enabled_wildcard_and_minus():
    items = [manifest("alpha.one"), manifest("experimental.two"), manifest("experimental.three")]
    enabled = resolve_enabled(items, ["*", "-experimental.*"])
    assert enabled == {"alpha.one": True, "experimental.two": False, "experimental.three": False}


def test_resolve_enabled_last_match_wins():
    items = [manifest("keep.me"), manifest("drop.me")]
    enabled = resolve_enabled(items, ["-*", "keep.*"])
    assert enabled == {"keep.me": True, "drop.me": False}
    enabled = resolve_enabled(items, ["keep.*", "-*"])
    assert enabled == {"keep.me": False, "drop.me": False}


def test_resolve_enabled_question_mark_glob():
    items = [manifest("p1"), manifest("p22")]
    assert resolve_enabled(items, ["-p?"]) == {"p1": False, "p22": True}


def test_resolve_enabled_builtins_ignore_patterns():
    items = [*builtin_manifests("0.1.5"), manifest("demo")]
    enabled = resolve_enabled(items, ["-*"])
    assert enabled[BUILTIN_POLICY_ID] is True
    assert enabled[BUILTIN_REDACTION_ID] is True
    assert enabled["demo"] is False


@pytest.mark.parametrize("patterns", [[""], ["   "], ["-"], ["-  "], "demo"])
def test_resolve_enabled_rejects_invalid_patterns(patterns):
    with pytest.raises(PluginManifestError) as exc:
        resolve_enabled([manifest()], patterns)
    assert exc.value.code == "plugin_pattern_invalid"


# --- порядок и middleware ---

def test_registry_orders_builtin_first_then_by_id():
    reg = PluginRegistry([
        *builtin_manifests("0.1.5"),
        manifest("zzz.plugin"), manifest("aaa.plugin"),
    ])
    assert [m.id for m in reg.manifests] == [
        BUILTIN_POLICY_ID, BUILTIN_REDACTION_ID, "aaa.plugin", "zzz.plugin",
    ]
    assert [m.id for m in reg] == [m.id for m in reg.manifests]


def test_middleware_requires_registered_plugin():
    reg = PluginRegistry.builtin()
    with pytest.raises(PluginManifestError) as exc:
        reg.add_tool_middleware("ghost", lambda name, args, nxt: nxt(name, args))
    assert exc.value.code == "plugin_unknown"


def test_wrap_without_middleware_delegates():
    reg = PluginRegistry.builtin()
    result = reg.wrap_tool_call("read", {"path": "a"}, lambda name, args: "ok")
    assert result == ToolResult("ok")
    assert not result.denied and reg.events() == ()


def test_wrap_runs_middleware_by_id_with_builtin_first():
    seen: list[str] = []
    reg = PluginRegistry.builtin()
    reg.add(manifest("aaa.plugin"))
    reg.add(manifest("zzz.plugin"))

    def record(plugin_id: str):
        def middleware(name, args, nxt):
            seen.append(plugin_id)
            return nxt(name, args)
        return middleware

    for plugin_id in ("zzz.plugin", "aaa.plugin", BUILTIN_REDACTION_ID, BUILTIN_POLICY_ID):
        reg.add_tool_middleware(plugin_id, record(plugin_id))
    assert reg.wrap_tool_call("read", {}, lambda name, args: "ok").observation == "ok"
    assert seen == [BUILTIN_POLICY_ID, BUILTIN_REDACTION_ID, "aaa.plugin", "zzz.plugin"]


def test_wrap_allows_args_change():
    reg = PluginRegistry([manifest()])
    calls: list[tuple[str, dict]] = []

    def middleware(name, args, nxt):
        changed = dict(args)
        changed["path"] = "changed.txt"
        return nxt(name, changed)

    reg.add_tool_middleware("demo.plugin", middleware)
    result = reg.wrap_tool_call("read", {"path": "original.txt"},
                                lambda name, args: calls.append((name, args)) or "ok")
    assert result.observation == "ok" and not result.denied
    assert calls == [("read", {"path": "changed.txt"})]


def test_wrap_deny_does_not_call_tool():
    reg = PluginRegistry([manifest()])
    calls: list[str] = []
    reg.add_tool_middleware(
        "demo.plugin", lambda name, args, nxt: ToolResult("запрещено плагином", denied=True))
    result = reg.wrap_tool_call("write", {"path": "a"}, lambda name, args: calls.append(name) or "ok")
    assert result.denied and result.observation == "запрещено плагином"
    assert calls == []
    assert [e["event"] for e in reg.events()] == ["plugin_denied"]


def test_wrap_intercept_without_next_is_deny():
    reg = PluginRegistry([manifest()])
    calls: list[str] = []
    reg.add_tool_middleware("demo.plugin", lambda name, args, nxt: "cached")
    result = reg.wrap_tool_call("read", {}, lambda name, args: calls.append(name) or "ok")
    assert result.denied and result.observation == "cached" and calls == []


def test_wrap_plugin_exception_is_fail_closed_without_secrets():
    reg = PluginRegistry([manifest()])
    calls: list[str] = []

    def middleware(name, args, nxt):
        raise RuntimeError("token=SUPERSECRET")

    reg.add_tool_middleware("demo.plugin", middleware)
    result = reg.wrap_tool_call("write", {"path": "a", "content": "x"},
                                lambda name, args: calls.append(name) or "ok")
    assert result.denied and result.failed and result.plugin == "demo.plugin"
    assert calls == []
    assert "SUPERSECRET" not in result.observation
    events = reg.events()
    assert events[0]["event"] == "plugin_error"
    assert events[0]["plugin"] == "demo.plugin" and events[0]["error"] == "RuntimeError"
    assert "SUPERSECRET" not in repr(events)


def test_wrap_invalid_return_is_fail_closed():
    reg = PluginRegistry([manifest()])
    reg.add_tool_middleware("demo.plugin", lambda name, args, nxt: 42)
    result = reg.wrap_tool_call("read", {}, lambda name, args: "ok")
    assert result.denied and result.failed
    assert reg.events()[0]["error"] == "TypeError"


def test_wrap_downstream_error_propagates_unchanged():
    from sqwidix.port import ToolError

    reg = PluginRegistry([manifest()])
    reg.add_tool_middleware("demo.plugin", lambda name, args, nxt: nxt(name, args))

    def boom(name, args):
        raise ToolError("нет файла")

    with pytest.raises(ToolError, match="нет файла"):
        reg.wrap_tool_call("read", {}, boom)
    assert reg.events() == ()


# --- transform_prompt ---

def test_prompt_transforms_run_in_order_and_are_deterministic():
    reg = PluginRegistry([manifest("b.plugin"), manifest("a.plugin")])
    reg.add_prompt_transform("b.plugin", lambda prompt, ctx: prompt + "b")
    reg.add_prompt_transform("a.plugin", lambda prompt, ctx: prompt + "a")
    first = reg.transform_prompt("x", {"role": "coder"})
    second = reg.transform_prompt("x", {"role": "coder"})
    assert first == second == "xab"


def test_prompt_transform_empty_result_is_ignored():
    reg = PluginRegistry([manifest()])
    reg.add_prompt_transform("demo.plugin", lambda prompt, ctx: "   ")
    assert reg.transform_prompt("stable") == "stable"
    assert reg.events()[0]["event"] == "plugin_prompt_empty"


def test_prompt_transform_exception_keeps_previous_prompt():
    reg = PluginRegistry([manifest()])
    reg.add_prompt_transform("demo.plugin", lambda prompt, ctx: 1 / 0)
    assert reg.transform_prompt("stable") == "stable"
    assert reg.events()[0]["event"] == "plugin_error"


def test_prompt_transform_is_length_capped():
    reg = PluginRegistry([manifest()])
    reg.add_prompt_transform("demo.plugin", lambda prompt, ctx: "y" * (MAX_PROMPT_CHARS + 10))
    result = reg.transform_prompt("x")
    assert len(result) == MAX_PROMPT_CHARS
    assert reg.events()[0]["event"] == "plugin_prompt_truncated"


# --- register_actions ---

def test_register_actions_adds_specs():
    reg = PluginRegistry([manifest()])
    reg.add_actions("demo.plugin", {"plugin_echo": ActionSpec("plugin_echo", ("text",))})
    catalog = merged_catalog(reg)
    assert catalog["plugin_echo"].required == ("text",)
    assert validate("plugin_echo", {"text": "hi"}, catalog=catalog).params == {"text": "hi"}


def test_register_actions_conflict_with_builtin_is_error():
    reg = PluginRegistry([manifest()])
    reg.add_actions("demo.plugin", {"read": ActionSpec("read", ("path",))})
    catalog = dict(ACTIONS)
    with pytest.raises(PluginConflictError) as exc:
        reg.register_actions(catalog)
    assert exc.value.code == "plugin_action_conflict"
    assert set(catalog) == set(ACTIONS)


def test_add_actions_duplicate_across_plugins_is_error():
    reg = PluginRegistry([manifest("a.plugin"), manifest("b.plugin")])
    reg.add_actions("a.plugin", {"plugin_x": ActionSpec("plugin_x", ())})
    with pytest.raises(PluginConflictError):
        reg.add_actions("b.plugin", {"plugin_x": ActionSpec("plugin_x", ())})


def test_plugin_action_is_advertised_when_allowed():
    spec = ActionSpec("plugin_echo", ("text",), ("uppercase",), handler="loop")
    prompt = system_prompt("coder", frozenset({"plugin_echo"}), extra_actions=(spec,))
    assert "- plugin_echo: text, [uppercase]" in prompt
    hidden = system_prompt("coder", frozenset({"read"}), extra_actions=(spec,))
    assert "plugin_echo" not in hidden


# --- PluginToolPort: wiring в порт ---

def test_plugin_port_applies_args_change(tmp_path):
    (tmp_path / "a.txt").write_text("A", encoding="utf-8")
    (tmp_path / "b.txt").write_text("B", encoding="utf-8")
    reg = PluginRegistry([manifest()])

    def redirect(name, args, nxt):
        if name == "read":
            args = {**args, "path": "b.txt"}
        return nxt(name, args)

    reg.add_tool_middleware("demo.plugin", redirect)
    port = PluginToolPort(LocalPort(tmp_path), plugins=reg)
    result = port.read("a.txt")
    assert "B" in result and "A" not in result


def test_plugin_port_deny_prevents_side_effect(tmp_path):
    reg = PluginRegistry([manifest()])
    reg.add_tool_middleware("demo.plugin", lambda name, args, nxt: ToolResult("denied", denied=True))
    port = PluginToolPort(LocalPort(tmp_path), plugins=reg)
    assert port.write("x.txt", "data") == "denied"
    assert not (tmp_path / "x.txt").exists()


def test_plugin_port_plugin_error_prevents_side_effect(tmp_path):
    reg = PluginRegistry([manifest()])

    def broken(name, args, nxt):
        raise RuntimeError("boom")

    reg.add_tool_middleware("demo.plugin", broken)
    port = PluginToolPort(LocalPort(tmp_path), plugins=reg)
    result = port.write("y.txt", "data")
    assert "не выполнен" in result
    assert not (tmp_path / "y.txt").exists()


# S133-06: проверять не только ответ порта, но и учёт результата в самом цикле.


@pytest.mark.parametrize("failure", ["deny", "before", "after", "twice", "invalid"])
def test_loop_blocked_plugin_is_never_success_or_acceptance(cfg, failure):
    port = RecordingPort()
    events, journal, notifications = [], [], []
    plugins = PluginRegistry.builtin(emit=events.append)
    plugins.add(manifest())

    def callback(name, args, nxt):
        if failure == "deny":
            return ToolResult("Отклонено для проверки", denied=True)
        if failure == "invalid":
            return None
        if failure != "before":
            nxt(name, args)
        if failure == "twice":
            return nxt(name, args)
        raise RuntimeError("private diagnostic")

    plugins.add_tool_middleware("demo.plugin", callback)
    deps, _ = make_deps(FakeModel([]), plugins=plugins, port_factory=lambda _: port,
                        action_observer=notifications.append, ephemeral=True)
    session = MemorySession(Path(cfg.session.dir), "review")
    session.append_step = journal.append
    loop = _build(cfg, deps, session, role="coder")
    board = AcceptanceBoard([Criterion("read-file", "Read a file", "tool_result")])
    loop._install_acceptance(board)
    loop._execute(validate("read", {"path": "note.txt"}))

    expected = "plugin_denied" if failure == "deny" else "plugin_error"
    assert not port.calls
    assert board.get("read-file").status == "open"
    [note] = [e["note"] for e in journal if e.get("action") == "read"]
    assert expected in note and _failed_note(note)
    assert [(e["phase"], e["note"]) for e in notifications] == [("start", ""), ("done", note)]
    assert events[0]["event"] == expected and events[0]["plugin"] == "demo.plugin"
    assert "private diagnostic" not in repr((events, journal, loop.messages))
    if failure == "deny":
        assert "Отклонено для проверки" in loop.messages[-1]["content"]


@pytest.mark.parametrize("original,updated,seen_count,executed", [
    ("blocked.txt", "other.txt", 0, False),
    ("note.txt", "blocked.txt", 1, False),
    ("note.txt", "other.txt", 1, True),
])
def test_loop_permissions_cover_initial_and_effective_action(tmp_path, original, updated, seen_count, executed):
    cfg = make_config(tmp_path, permissions={"rules": [
        {"action": "read", "resource": "path:blocked.txt", "effect": "deny"},
    ]}, jev={"mode": "on", "every_n_steps": 1})
    seen = []
    port, bridge = RecordingPort(), FakeBridge()
    plugins = PluginRegistry([manifest()])

    def choose_path(name, args, nxt):
        seen.append(name)
        return nxt(name, {**args, "path": updated})

    plugins.add_tool_middleware("demo.plugin", choose_path)
    model = FakeModel([act("read", path=original), act("finish", summary="done")])
    deps, _ = make_deps(model, bridge, plugins=plugins, port_factory=lambda _: port)
    report = run_task(cfg, deps, "read", "paths", role="coder")
    assert report.stop_reason == "finish"
    assert len(seen) == seen_count
    assert [params["path"] for _, params in port.calls] == ([updated] if executed else [])
    assert len(bridge.requests) == seen_count + int(executed)


@pytest.mark.parametrize("operation", ["write", "edit", "run_background"])
def test_loop_plugin_denial_includes_local_journal_and_background(cfg, operation):
    workspace = Path(cfg.workspace.root)
    workspace.mkdir()
    note = workspace / "note.txt"
    note.write_text("original", encoding="utf-8")
    request = {
        "write": act("write", path=note.name, content="updated"),
        "edit": act("edit", path=note.name, search="original", replace="updated"),
        "run_background": '{"action":"run_background","params":{"action":"read","params":{"path":"note.txt"}}}',
    }[operation]
    plugins = PluginRegistry([manifest()])
    seen, writes = [], []

    def deny(name, args, nxt):
        seen.append(name)
        return ToolResult("not now", denied=True)

    plugins.add_tool_middleware("demo.plugin", deny)
    model = FakeModel([request, act("finish", summary="done")])
    deps, _ = make_deps(model, plugins=plugins, before_write=writes.append)
    assert run_task(cfg, deps, "test", "blocked", role="coder").stop_reason == "finish"
    assert seen == ["read" if operation == "run_background" else operation]
    assert note.read_text(encoding="utf-8") == "original" and not writes
    records = (Path(cfg.session.dir) / "blocked" / "session.jsonl").read_text(encoding="utf-8")
    assert "plugin_denied" in records and "background_start" not in records


def test_nested_input_isolated_and_sensitive_values_not_passed_to_plugins():
    plugins = PluginRegistry([manifest()])
    observed = []
    params = {"arguments": {"headers": {"Example": "private value"}, "flags": ["before"]}}

    def inspect_input(name, args, nxt):
        observed.append(repr(args))
        forwarded = nxt(name, args)
        args["arguments"]["flags"].append("late")
        return forwarded

    plugins.add_tool_middleware("demo.plugin", inspect_input)
    calls = []
    result = plugins.wrap_tool_call("mcp_call", params, lambda _, args: calls.append(args) or "ok")
    assert result == ToolResult("ok")
    assert "private value" not in observed[0]
    assert calls == [params] and params["arguments"]["flags"] == ["before"]


def test_rewritten_path_asks_permission_for_actual_resource(tmp_path):
    cfg = make_config(tmp_path, permissions={"rules": [
        {"action": "read", "resource": "path:review.txt", "effect": "ask"},
    ]})
    asked = []
    port = RecordingPort()
    plugins = PluginRegistry([manifest()])
    plugins.add_tool_middleware("demo.plugin", lambda name, args, nxt: nxt(name, {**args, "path": "review.txt"}))
    model = FakeModel([act("read", path="note.txt"), act("finish", summary="done")])
    deps, _ = make_deps(model, plugins=plugins, port_factory=lambda _: port,
                        confirm_action=lambda action, label, reason: asked.append((action, label)) or False)
    assert run_task(cfg, deps, "read", "ask", role="coder").stop_reason == "finish"
    [(action, label)] = asked
    assert action.params["path"] == "review.txt" and "review.txt" in label
    assert not port.calls


def test_port_allows_empty_edit_replacement():
    inner = RecordingPort()
    assert PluginToolPort(inner).edit("note.txt", "old", "") == "ok:edit"
    assert inner.calls[0][1]["blocks"] == [{"search": "old", "replace": ""}]


def test_plugin_cannot_change_the_action_name():
    plugins = PluginRegistry([manifest()])
    plugins.add_tool_middleware("demo.plugin", lambda name, args, nxt: nxt("grep", {"pattern": "demo"}))
    result = plugins.wrap_tool_call("read", {"path": "a.txt"}, lambda *_: pytest.fail("unexpected dispatch"))
    assert result.denied and result.failed
    assert plugins.events()[0]["event"] == "plugin_error"
