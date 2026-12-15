"""0.1.4.6 Z1 (W046-01..03): пресеты сессий — модуль, CLI `sqwidix presets`, `/preset` и `/checks` в чате.

Без сети и ключей: временный HOME, хранилище доверия во временной папке, mock-провайдер
на 127.0.0.1 только в CLI-smoke сценарии. Синтетические «ключи» собираются на лету,
чтобы сам репозиторий не срабатывал на secret_scan.
"""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from conftest import FakeBridge, FakeModel, make_config, make_deps
from sqwidix.cli import main
from sqwidix.session import Session
from sqwidix.trust import TRUST_STORE_ENV, TrustStore
from sqwidix.tui import chat_repl
from sqwidix.tui.chat_repl import ChatReplState, _handle_slash

from sqwidix import session_presets as sp

HARNESS = Path(__file__).resolve().parents[1]
REPO = HARNESS.parent
FAKE_KEY = "sk-" + "Zq7" * 12  # синтетика: в исходнике строка не совпадает с шаблоном ключа
FAKE_KEY2 = "gh" + "p_" + "Xy9" * 12


def _scan_lines():
    sys.path.insert(0, str(REPO))
    try:
        from dontdo.guards.secrets import scan_lines
    finally:
        sys.path.remove(str(REPO))
    return scan_lines


def _scan_dir(path: Path) -> dict[str, list]:
    scan_lines = _scan_lines()
    hits = {}
    for item in path.rglob("*"):
        if item.is_file():
            text = item.read_bytes().decode("utf-8", errors="replace")
            found = scan_lines(text.splitlines())
            if found:
                hits[str(item)] = found
    return hits


# ---- окружение -----------------------------------------------------------------------------


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv(sp.PRESETS_DIR_ENV, raising=False)
    store = TrustStore(tmp_path / "trust" / "trusted.toml")
    monkeypatch.setenv(TRUST_STORE_ENV, str(store.path))
    return {"home": home, "store": store, "tmp": tmp_path}


MESSAGES = [
    {"role": "system", "content": "system prompt"},
    {"role": "user", "content": "Почини функцию add в hello.py"},
    {"role": "assistant", "content": '{"action": "write", "params": {"path": "hello.py"}}'},
    {"role": "user", "content": "записано hello.py"},
    {"role": "assistant", "content": '{"action": "finish", "params": {"summary": "готово"}}'},
]


def make_session(sessions: Path, sid: str = "20261215-120000-abc123", messages=None, **extra) -> Path:
    session = Session(sessions, sid).create()
    session.append_step({"agent": "root", "step": 0, "kind": "start", "task": "Почини функцию add"})
    session.write_checkpoint({"role": "lead", "goal": "Почини функцию add", "step": 2, "protocol_errors": 0,
                              "messages": messages or MESSAGES, "phase": "build", "permission_mode": "full",
                              "model_route": "profile:fast", "finished": True, **extra})
    return session.dir


def make_project(tmp: Path, name: str = "proj"):
    root = tmp / name
    work = root / "work"
    work.mkdir(parents=True)
    (work / "hello.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (work / "AGENTS.md").write_text("Пиши тесты к каждой правке.\n", encoding="utf-8")
    rules = work / ".harness" / "rules"
    rules.mkdir(parents=True)
    (rules / "py.md").write_text("---\npaths: \"**/*.py\"\n---\nДокстринги обязательны.\n", encoding="utf-8")
    cfg = make_config(root, workspace={"root": str(work)}, session={"dir": str(root / "sessions")},
                      limits={"seconds": 600, "steps": 40, "cycles": 3})
    return root, work, cfg


def save(cfg, session_dir, name="base", **kw):
    req = sp.SaveRequest(name=name, session_dir=session_dir, cfg=cfg, workspace=Path(cfg.workspace.root), **kw)
    return sp.save_preset(req)


def preset_path(env, slug="base") -> Path:
    return env["home"] / ".sqwidix" / "presets" / slug


# ---- модуль: save / list / show / delete, права, контракт 1 --------------------------------


def test_save_writes_contract_manifest_with_private_modes(env):
    root, work, cfg = make_project(env["tmp"])
    sdir = make_session(Path(cfg.session.dir))
    manifest = save(cfg, sdir, name="Базовый Python")
    slug = manifest["slug"]
    pdir = preset_path(env, slug)
    assert set(manifest) == {"schema", "name", "slug", "created_at", "source", "layers", "secrets_policy"}
    assert manifest["schema"] == 1 and manifest["secrets_policy"] == "refs_only"
    assert manifest["source"] == {"session_id": sdir.name, "turn": 1}
    assert set(manifest["layers"]) == set(sp.LAYERS)
    for layer in ("conversation", "instructions", "settings", "files"):
        spec = manifest["layers"][layer]
        assert spec["included"] is True and spec["path"] == f"{layer}.json" and len(spec["sha256"]) == 64
    assert manifest["layers"]["conversation"]["mode"] == "full"
    assert manifest["layers"]["files"]["mode"] == "manifest"
    assert manifest["layers"]["desktop"] == {"included": False, "mode": None, "sha256": None, "path": None}
    assert json.loads((pdir / "preset.json").read_text(encoding="utf-8")) == manifest
    for path in [pdir.parent, pdir, *pdir.rglob("*")]:
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == (0o700 if path.is_dir() else 0o600), (path, oct(mode))
    assert [p["slug"] for p in sp.list_presets()] == [slug]
    loaded = sp.load_preset("Базовый Python")
    assert loaded.slug == slug and loaded.trust == sp.TRUST_LOCAL
    assert loaded.summary()["stats"]["messages"] == 4  # без системного промпта
    with pytest.raises(sp.PresetError) as exc:
        save(cfg, sdir, name="Базовый Python")
    assert exc.value.code == "exists"
    save(cfg, sdir, name="Базовый Python", force=True)
    assert sp.delete_preset(slug) == slug
    assert sp.list_presets() == [] and not pdir.exists()


def test_layers_turn_cut_summary_and_files_manifest_always(env):
    root, work, cfg = make_project(env["tmp"])
    sdir = make_session(Path(cfg.session.dir))
    manifest = save(cfg, sdir, name="cut", turn=0, layers=("conversation",))
    included = {k for k, v in manifest["layers"].items() if v["included"]}
    assert included == {"conversation", "files"}  # Q1: манифест файлов всегда
    conv = sp.load_preset("cut").layers["conversation"]
    assert conv["turn"] == 0 and conv["turns_total"] == 2
    assert [m["role"] for m in conv["messages"]] == ["user", "assistant"]  # ход 0 вместе с ответом
    files = sp.load_preset("cut").layers["files"]
    assert files["mode"] == "manifest"
    paths = {e["path"]: e for e in files["entries"]}
    assert "hello.py" in paths and len(paths["hello.py"]["sha256"]) == 64 and paths["hello.py"]["size"] > 0
    assert all("blob" not in e for e in files["entries"])
    assert not (preset_path(env, "cut") / sp.SNAPSHOT_DIR).exists()

    long = [MESSAGES[0]] + [{"role": r, "content": f"{r} {i} " + "x" * 50}
                            for i in range(6) for r in ("user", "assistant")]
    sdir2 = make_session(Path(cfg.session.dir), "20261215-120001-abc124", messages=long)
    save(cfg, sdir2, name="sum", conversation_mode="summary")
    summary = sp.load_preset("sum")
    assert summary.manifest["layers"]["conversation"]["mode"] == "summary"
    msgs = summary.layers["conversation"]["messages"]
    assert msgs[0]["content"].startswith("[Сжатая история:") and len(msgs) == 1 + sp.SUMMARY_KEEP_RECENT

    with pytest.raises(sp.PresetError):
        save(cfg, sdir, name="bad", turn=5)
    with pytest.raises(sp.PresetError):
        sp.parse_layers("conversation,bogus")


def test_instructions_and_settings_layers(env, monkeypatch):
    root, work, cfg = make_project(env["tmp"])
    (work / ".mcp.json").write_text(json.dumps({"mcpServers": {"docs": {"command": "docs-mcp",
                                                                          "env": {"TOKEN": FAKE_KEY2}}}}),
                                    encoding="utf-8")
    sdir = make_session(Path(cfg.session.dir))
    save(cfg, sdir, name="full", approval="ultra")
    loaded = sp.load_preset("full")
    instr = loaded.layers["instructions"]
    assert instr["role"] == "lead"
    assert any("Пиши тесты" in d["text"] for d in instr["agents_md"])
    assert [r["paths"] for r in instr["path_rules"]] == [["**/*.py"]]
    assert set(instr["skills"]) == {"enabled", "max_skills"} and "enabled" in instr["memory"]
    settings = loaded.layers["settings"]
    assert settings["llm_profile"] == "fast" and settings["approval"] == "ultra" and settings["phase"] == "build"
    assert settings["limits"] == {"seconds": 600, "steps": 40, "cycles": 3}  # A20: без токенов
    assert "tokens" not in json.dumps(settings["limits"])
    assert settings["network"]["mode"] in ("deny", "allowlist", "allow")
    assert settings["mcp"] == [{"name": "docs", "source": ".mcp.json"}]
    assert FAKE_KEY2 not in (preset_path(env, "full") / "settings.json").read_text(encoding="utf-8")


def test_desktop_layer_is_validated(env, tmp_path):
    root, work, cfg = make_project(env["tmp"])
    sdir = make_session(Path(cfg.session.dir))
    view = {"theme": "dark", "panels": {"right": "subagents", "width": 320}, "lang": "ru", "pinned": [1, 2]}
    manifest = save(cfg, sdir, name="desk", desktop=view)
    assert manifest["layers"]["desktop"]["included"] is True
    assert sp.load_preset("desk").layers["desktop"] == view
    for bad in ([1, 2], {"x": object()}, {"x": "y" * 5000}, {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": {"i": 1}}}}}}}}},
                {"token": FAKE_KEY}):
        with pytest.raises(sp.PresetError):
            sp.validate_desktop(bad)


# ---- секреты --------------------------------------------------------------------------------


def test_preset_has_no_secrets_and_planted_key_is_not_copied(env, monkeypatch):
    root, work, cfg = make_project(env["tmp"])
    key_file = env["tmp"] / "model.key"
    key_file.write_text(FAKE_KEY + "\n", encoding="utf-8")
    key_file.chmod(0o600)
    monkeypatch.setenv("PRESET_TEST_KEY", FAKE_KEY)
    cfg = make_config(root, workspace={"root": str(work)}, session={"dir": str(root / "sessions")},
                      model={"key_file": str(key_file)},
                      profiles={"fast": {"base_url": "http://127.0.0.1:9/v1", "model": "m", "key_file": "env:PRESET_TEST_KEY"},
                                "cmd": {"base_url": "http://127.0.0.1:9/v1", "model": "m",
                                        "key_file": "!echo " + FAKE_KEY}})
    (work / ".env").write_text(f"API_KEY={FAKE_KEY}\n", encoding="utf-8")
    (work / "settings_local.py").write_text(f"api_key = '{FAKE_KEY}'\n", encoding="utf-8")
    (work / "AGENTS.md").write_text(f"Ключ для теста: {FAKE_KEY}\n", encoding="utf-8")
    leaky = [*MESSAGES[:3], {"role": "user", "content": f"вот ключ {FAKE_KEY2}"}, MESSAGES[4]]
    sdir = make_session(Path(cfg.session.dir), messages=leaky)
    save(cfg, sdir, name="sec", files_mode="snapshot", desktop={"theme": "light"})
    pdir = preset_path(env, "sec")
    assert _scan_dir(pdir) == {}
    blob = "\n".join(p.read_bytes().decode("utf-8", errors="replace") for p in pdir.rglob("*") if p.is_file())
    assert FAKE_KEY not in blob and FAKE_KEY2 not in blob
    settings = sp.load_preset("sec").layers["settings"]
    assert settings["model"]["key_ref"] is None  # путь к файлу ключа не сохраняется
    assert settings["profiles"]["fast"]["key_ref"] == "env:PRESET_TEST_KEY"
    files = sp.load_preset("sec").layers["files"]
    entries = {e["path"]: e for e in files["entries"]}
    assert ".env" not in entries  # секретный путь не попадает даже в манифест
    assert "blob" not in entries["settings_local.py"]
    assert {"path": "settings_local.py", "reason": "secret_content"} in files["excluded"]
    assert "blob" in entries["hello.py"]


# ---- целостность ----------------------------------------------------------------------------


def test_layer_sha256_is_checked_on_load(env):
    root, work, cfg = make_project(env["tmp"])
    save(cfg, make_session(Path(cfg.session.dir)), name="base", files_mode="snapshot")
    pdir = preset_path(env)
    conv = pdir / "conversation.json"
    conv.write_text(conv.read_text(encoding="utf-8").replace("Почини", "Сломай"), encoding="utf-8")
    with pytest.raises(sp.PresetError) as exc:
        sp.load_preset("base")
    assert exc.value.code == "integrity"
    out, err = io.StringIO(), io.StringIO()
    assert main(["presets", "show", "base", "--json"], stdout=out, stderr=err) != 0
    assert json.loads(out.getvalue())["error"] == "integrity"


def test_snapshot_blob_corruption_is_detected(env):
    root, work, cfg = make_project(env["tmp"])
    save(cfg, make_session(Path(cfg.session.dir)), name="base", files_mode="snapshot")
    blob = next((preset_path(env) / sp.SNAPSHOT_DIR).iterdir())
    blob.write_bytes(b"tampered")
    with pytest.raises(sp.PresetError) as exc:
        sp.load_preset("base")
    assert exc.value.code == "integrity"


# ---- apply ----------------------------------------------------------------------------------


def test_apply_requires_trusted_workdir_and_creates_session_with_prefix(env):
    root, work, cfg = make_project(env["tmp"])
    save(cfg, make_session(Path(cfg.session.dir)), name="base", approval="smart")
    target = env["tmp"] / "new"
    target.mkdir()
    with pytest.raises(sp.PresetError) as exc:
        sp.apply_preset("base", target)
    assert exc.value.code == "untrusted_workdir" and "sqwidix trust allow" in str(exc.value)
    env["store"].trust(target)
    result = sp.apply_preset("base", target, task="Добавь функцию sub")
    cp = Session(target / ".harness" / "sessions", result.session_id).read_checkpoint()
    contents = [m["content"] for m in cp["messages"]]
    assert cp["messages"][0]["role"] == "system"
    assert "Почини функцию add в hello.py" in contents and contents[-1] == "Добавь функцию sub"
    assert any("preset-instructions" in c and "Пиши тесты" in c for c in contents)
    assert cp["role"] == "lead" and cp["phase"] == "build" and not cp.get("finished")
    assert cp["preset"]["slug"] == "base"
    assert result.files["matches"] is False and "hello.py" in result.files["missing"]
    assert "--approval" in result.resume_command and "smart" in result.resume_command
    sdir = result.session_dir
    for path in [sdir, *sdir.rglob("*")]:
        assert stat.S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600), path


def test_apply_snapshot_only_into_empty_folder_or_with_overwrite(env):
    root, work, cfg = make_project(env["tmp"])
    save(cfg, make_session(Path(cfg.session.dir)), name="snap", files_mode="snapshot")
    target = env["tmp"] / "target"
    target.mkdir()
    env["store"].trust(target)
    ws = target / "work"
    result = sp.apply_preset("snap", target, workspace=ws)
    assert (ws / "hello.py").read_text(encoding="utf-8") == (work / "hello.py").read_text(encoding="utf-8")
    assert "hello.py" in result.files["restored"]
    (ws / "hello.py").write_text("changed\n", encoding="utf-8")
    with pytest.raises(sp.PresetError) as exc:
        sp.apply_preset("snap", target, workspace=ws)
    assert exc.value.code == "workspace_not_empty"
    sp.apply_preset("snap", target, workspace=ws, overwrite=True)
    assert (ws / "hello.py").read_text(encoding="utf-8").startswith("def add")


# ---- export / import ------------------------------------------------------------------------


def test_export_import_roundtrip_marks_imported_untrusted(env, tmp_path):
    root, work, cfg = make_project(env["tmp"])
    save(cfg, make_session(Path(cfg.session.dir)), name="base", files_mode="snapshot")
    archive = tmp_path / "base.tar"
    info = sp.export_preset("base", archive)
    with tarfile.open(archive) as tar:
        names = tar.getnames()
        sums = tar.extractfile("SHA256SUMS").read().decode()
    assert "SHA256SUMS" in names and "base/preset.json" in names
    assert all(f"  {n}" in sums for n in names if n != "SHA256SUMS")
    assert info["files"] == len(names) - 1
    sp.delete_preset("base")
    manifest = sp.import_preset(archive)
    assert manifest["trust"] == sp.TRUST_IMPORTED_UNTRUSTED
    assert sp.list_presets()[0]["trust"] == sp.TRUST_IMPORTED_UNTRUSTED
    pdir = preset_path(env)
    for path in [pdir, *pdir.rglob("*")]:
        assert stat.S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600)
    target = tmp_path / "t"
    target.mkdir()
    env["store"].trust(target)
    with pytest.raises(sp.PresetError) as exc:
        sp.apply_preset("base", target)
    assert exc.value.code == "untrusted_preset" and "--trust" in str(exc.value)
    sp.apply_preset("base", target, trust_imported=True)
    assert sp.load_preset("base").trust == sp.TRUST_IMPORTED_TRUSTED
    with pytest.raises(sp.PresetError) as exc:
        sp.import_preset(archive)
    assert exc.value.code == "exists"


def _rewrite_tar(src: Path, dst: Path, mutate) -> None:
    with tarfile.open(src) as tar:
        members = [(m, tar.extractfile(m).read() if m.isreg() else None) for m in tar.getmembers()]
    with tarfile.open(dst, "w") as out:
        for member, data in mutate(members):
            out.addfile(member, io.BytesIO(data) if data is not None else None)


def test_import_rejects_corruption_traversal_and_symlinks(env, tmp_path):
    root, work, cfg = make_project(env["tmp"])
    save(cfg, make_session(Path(cfg.session.dir)), name="base")
    good = tmp_path / "good.tar"
    sp.export_preset("base", good)
    sp.delete_preset("base")

    def flip(members):
        for m, data in members:
            if m.name == "base/conversation.json":
                data = data.replace("Почини".encode(), "Сломай".encode())
                m.size = len(data)
            yield m, data

    def traversal(members):
        yield from members
        evil = tarfile.TarInfo("../evil.txt")
        evil.size = 4
        yield evil, b"evil"

    def absolute(members):
        yield from members
        evil = tarfile.TarInfo("/tmp/evil.txt")
        evil.size = 4
        yield evil, b"evil"

    def symlink(members):
        yield from members
        link = tarfile.TarInfo("base/snapshot/link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        yield link, None

    def no_sums(members):
        yield from ((m, d) for m, d in members if m.name != "SHA256SUMS")

    expected = {flip: "integrity", traversal: "unsafe_archive", absolute: "unsafe_archive",
                symlink: "unsafe_archive", no_sums: "corrupt"}
    for mutate, code in expected.items():
        bad = tmp_path / f"{mutate.__name__}.tar"
        _rewrite_tar(good, bad, mutate)
        with pytest.raises(sp.PresetError) as exc:
            sp.import_preset(bad)
        assert exc.value.code == code, (mutate.__name__, exc.value)
        assert sp.list_presets() == []
    assert not (tmp_path / "evil.txt").exists() and not (env["home"] / ".sqwidix" / "evil.txt").exists()
    garbage = tmp_path / "garbage.tar"
    garbage.write_bytes(b"not a tar at all" * 10)
    with pytest.raises(sp.PresetError):
        sp.import_preset(garbage)


# ---- CLI ------------------------------------------------------------------------------------


def _cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_cli_presets_commands(env, tmp_path, monkeypatch):
    root, work, cfg = make_project(env["tmp"])
    (root / "harness.toml").write_text(
        f'[workspace]\nroot = "{work}"\n[session]\ndir = "{root / "sessions"}"\n', encoding="utf-8")
    sdir = make_session(root / "sessions")
    desk = tmp_path / "desk.json"
    desk.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    code, out, err = _cli("presets", "save", "cli", "--workdir", str(root), "--at", "0",
                          "--layers", "conversation,settings", "--conversation", "full",
                          "--files", "manifest", "--desktop-json", str(desk), "--json")
    assert code == 0, err
    saved = json.loads(out)["preset"]
    assert saved["source"] == {"session_id": sdir.name, "turn": 0}
    assert saved["layers"]["desktop"]["included"] and not saved["layers"]["instructions"]["included"]
    code, out, _ = _cli("presets", "list", "--json")
    assert code == 0 and [p["slug"] for p in json.loads(out)["presets"]] == ["cli"]
    code, out, _ = _cli("presets", "list")
    assert code == 0 and out.startswith("cli  cli  ")
    code, out, _ = _cli("presets", "show", "cli", "--json")
    shown = json.loads(out)
    assert code == 0 and shown["slug"] == "cli" and shown["trust"] == "local" and shown["stats"]["messages"] == 2
    code, out, _ = _cli("presets", "show", "cli")
    assert code == 0 and "пресет: cli" in out
    target = tmp_path / "newproj"
    target.mkdir()
    code, _, err = _cli("presets", "apply", "cli", "--workdir", str(target))
    assert code != 0 and "untrusted_workdir" in err and "sqwidix trust allow" in err
    env["store"].trust(target)
    code, out, err = _cli("presets", "apply", "cli", "--workdir", str(target), "--json")
    assert code == 0, err
    applied = json.loads(out)
    assert applied["ok"] and (Path(applied["session_dir"]) / "checkpoint.json").is_file()
    archive = tmp_path / "cli.tar"
    code, out, err = _cli("presets", "export", "cli", "-o", str(archive))
    assert code == 0 and archive.is_file(), err
    code, out, _ = _cli("presets", "delete", "cli", "--json")
    assert code == 0 and json.loads(out) == {"ok": True, "deleted": "cli"}
    code, out, _ = _cli("presets", "import", str(archive))
    assert code == 0 and "imported_untrusted" in out
    code, _, err = _cli("presets", "apply", "cli", "--workdir", str(target))
    assert code != 0 and "untrusted_preset" in err
    code, _, err = _cli("presets", "apply", "cli", "--workdir", str(target), "--trust")
    assert code == 0, err
    code, _, err = _cli("presets", "show", "missing")
    assert code != 0 and "not_found" in err


# ---- чат: /preset и /checks ----------------------------------------------------------------


def _state(cfg, sid=None):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    from sqwidix.tui import LocalOfflineSwarmdeckClient

    return ChatReplState(cfg=cfg, deps=deps, client=LocalOfflineSwarmdeckClient(cfg), approval_mode="ultra",
                         active_session_id=sid)


def test_chat_preset_save_list_load(env):
    root, work, cfg = make_project(env["tmp"])
    sdir = make_session(Path(cfg.session.dir))
    state = _state(cfg, sdir.name)
    out: list[str] = []
    assert _handle_slash(state, "/preset save Мой контекст", out.append) == (False, 0)
    assert out[-1].startswith("пресет сохранён:")
    slug = sp.slugify("Мой контекст")
    _handle_slash(state, "/preset list", out.append)
    assert out[-1].startswith(slug)
    _handle_slash(state, f"/preset load {slug}", out.append)
    assert "untrusted_workdir" in out[-1]
    env["store"].trust(root)
    state.approval_mode = "careful"
    _handle_slash(state, f"/preset load {slug}", out.append)
    assert out[-1].startswith(f"пресет {slug} загружен: сессия ")
    new_sid = state.active_session_id
    assert new_sid != sdir.name and "/resume " + new_sid in out[-1]
    assert state.approval_mode == "ultra"  # настройки пресета применены к чату
    cp = Session(Path(cfg.session.dir), new_sid).read_checkpoint()
    assert any(m["content"] == "Почини функцию add в hello.py" for m in cp["messages"])
    _handle_slash(state, "/preset", out.append)
    assert out[-1].startswith("использование: /preset save")
    empty = _state(cfg, None)
    _handle_slash(empty, "/preset save", out.append)
    assert out[-1].startswith("Нет активной сессии")


def test_chat_checks_and_legacy_preset_form_warns(env, capsys):
    cfg = make_config(env["tmp"])
    state = _state(cfg)
    out: list[str] = []
    _handle_slash(state, "/checks pytest", out.append)
    assert out[-1] == "пресет pytest на сервере local: queued"
    assert "устарело" not in capsys.readouterr().err
    _handle_slash(state, "/preset pytest", out.append)
    assert out[-1] == "пресет pytest на сервере local: queued"
    assert chat_repl.PRESET_CHECKS_DEPRECATION in capsys.readouterr().err
    assert "/checks" in chat_repl.PRESET_CHECKS_DEPRECATION
    _handle_slash(state, "/checks", out.append)
    assert out[-1].startswith("доступные пресеты проверок:")
    _handle_slash(state, "/help", out.append)
    assert "/preset save [имя]" in out[-1] and "/preset load <имя>" in out[-1] and "/preset list" in out[-1]
    assert "/checks <имя>" in out[-1]


class _BusyWorker:
    state = "running"


def test_chat_preset_load_rejected_while_worker_busy(env):
    root, work, cfg = make_project(env["tmp"])
    state = _state(cfg, "s-1")
    state.worker = _BusyWorker()  # type: ignore[assignment]
    out: list[str] = []
    _handle_slash(state, "/preset load base", out.append)
    assert out[-1].startswith("worker_busy: /preset") and state.active_session_id == "s-1"
    assert chat_repl._mutating_command("/preset", ["load", "x"])
    assert not chat_repl._mutating_command("/preset", ["list"])
    assert not chat_repl._mutating_command("/preset", ["save"])


# ---- CLI smoke на mock-провайдере ----------------------------------------------------------


def _clean_env(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
        "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"), "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_STATE_HOME": str(home / ".local/state"), "XDG_CACHE_HOME": str(home / ".cache"),
        "PYTHONPATH": os.pathsep.join([str(HARNESS / "src"), str(REPO / "harness-remote" / "src")]),
        "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8",
        "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost", "TERM": "dumb",
    }


def test_cli_smoke_save_from_mock_session_apply_in_new_folder_sees_prefix(tmp_path):
    import re

    home = tmp_path / "home"
    home.mkdir()
    env = _clean_env(home)

    def cli(*argv, cwd):
        return subprocess.run([sys.executable, "-m", "sqwidix.cli", *argv], check=False, cwd=cwd, env=env, input="",
                              capture_output=True, text=True, timeout=60)

    def project(name):
        root = tmp_path / name
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True, env=env)
        res = cli("init", cwd=root)
        assert res.returncode == 0, res.stdout + res.stderr
        return root

    def point(root, port):
        cfgp = root / "harness.toml"
        text = cfgp.read_text(encoding="utf-8")
        text = re.sub(r'base_url = "[^"]*"', f'base_url = "http://127.0.0.1:{port}/v1"', text)
        text = re.sub(r'(?m)^model = "[^"]*"', 'model = "mock"', text)
        cfgp.write_text(text, encoding="utf-8")

    def mock(script, name):
        sp_ = tmp_path / f"{name}.json"
        log = tmp_path / f"{name}.log"
        sp_.write_text(json.dumps(script), encoding="utf-8")
        log.write_text("", encoding="utf-8")
        proc = subprocess.Popen([sys.executable, "-I", str(HARNESS / "tests/fixtures/mock_provider.py"),
                                 "--script", str(sp_), "--log", str(log), "--port", "0"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        line = proc.stdout.readline()
        assert line.startswith("PORT "), line
        return proc, int(line.split()[1]), log

    def stop(proc):
        proc.terminate()
        proc.wait(timeout=5)
        proc.stdout.close()
        proc.stderr.close()

    src = project("src")
    proc, port, _log = mock([{"action": "write", "params": {"path": "hello.py", "content": "print(1)\n"}},
                             {"action": "finish", "params": {"summary": "done"}}], "first")
    try:
        point(src, port)
        res = cli("run", "--non-interactive", "--approval", "ultra", "Create hello.py printing PRESET-MARKER-42", cwd=src)
    finally:
        stop(proc)
    assert res.returncode == 0, res.stdout + res.stderr
    sid = re.search(r"сессия: (\d{8}-\d{6}-[0-9a-f]+)", res.stdout + res.stderr).group(1)

    res = cli("presets", "save", "smoke", "--from", sid, "--json", cwd=src)
    assert res.returncode == 0, res.stdout + res.stderr
    pdir = home / ".sqwidix" / "presets" / "smoke"
    assert stat.S_IMODE(pdir.stat().st_mode) == 0o700 and _scan_dir(pdir) == {}

    dst = project("dst")
    res = cli("presets", "apply", "smoke", "--workdir", str(dst), cwd=dst)
    assert res.returncode != 0 and "trust allow" in res.stderr
    res = cli("trust", "allow", str(dst), "--approve", cwd=dst)
    assert res.returncode == 0, res.stdout + res.stderr
    res = cli("presets", "apply", "smoke", "--workdir", str(dst), "--task", "Now add a test", "--json", cwd=dst)
    assert res.returncode == 0, res.stdout + res.stderr
    applied = json.loads(res.stdout)
    assert Path(applied["session_dir"]).parent == (dst / ".harness" / "sessions").resolve()

    proc, port, log = mock([{"action": "finish", "params": {"summary": "resumed with preset"}}], "second")
    try:
        point(dst, port)
        res = cli("run", "--non-interactive", "--approval", "ultra", "--resume", applied["session_id"], cwd=dst)
    finally:
        stop(proc)
    assert res.returncode == 0, res.stdout + res.stderr
    rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert rows, "mock provider saw no request"
    first = rows[0]
    # Префикс разговора + задача дошли до модели; ядро дописывает только заметку о возобновлении.
    assert applied["messages"] >= 4 and first["n_msgs"] >= applied["messages"]
    assert first["n_msgs"] <= applied["messages"] + 2
    assert "max_tokens" not in first["keys"]
