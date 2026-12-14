"""Tests for 0.1.4.3 Zone Z5-PREFLIGHT-MASK: preflight, layout recovery, secret tags, edit hints."""

from __future__ import annotations

import json
import os
import pathlib

import pytest

from sqwidix.edit_hints import adapt_schema, edit_hint, edit_style, model_family
from sqwidix.layout_recovery import convert_en_to_ru, convert_ru_to_en, suggest
from sqwidix.preflight import BUDGET_MS, detect
from sqwidix.secret_tags import RestoreRefused, SecretMasker

SECRET = "tok" + "en-abc-123"
SECRET_ALT = "val" + "ue-xyz-987"


def test_detect_python(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n[tool.ruff]\n[tool.mypy]\n")
    r = detect(tmp_path)
    assert "python" in r.toolchains
    assert r.commands["test"] == ("pytest -q",)
    assert r.commands["lint"] == ("ruff check .",)
    assert r.commands["typecheck"] == ("mypy .",)
    assert r.llm_steps == 0
    assert r.elapsed_ms < BUDGET_MS
    assert r.within_budget is True
    assert r.to_dict()["llm_steps"] == 0
    assert "toolchains=python" in r.summary()
    print(f"preflight_elapsed_ms={r.elapsed_ms:.3f}")


def test_detect_node_cargo_go_make(tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test": "x", "lint": "y", "start": "z"}})
    )
    (tmp_path / "Cargo.toml").write_text("[package]\n")
    (tmp_path / "go.mod").write_text("module m\n")
    (tmp_path / "Makefile").write_text("test := ignored_var\ncheck:\n\techo\nbuild:\n\techo\n")
    r = detect(tmp_path)
    assert set(r.toolchains) == {"node", "cargo", "go", "make"}
    assert "npm test" in r.commands["test"]
    assert "npm run lint" in r.commands["lint"]
    assert "start" not in r.commands
    assert "cargo test" in r.commands["test"] and "go test ./..." in r.commands["test"]
    assert "make test" not in r.commands["test"]  # `test :=` is a variable, not a target
    assert "make check" in r.commands["check"]
    assert "make build" in r.commands["build"]
    assert r.within_budget is True


def test_detect_node_package_managers(tmp_path):
    for lockfile, expected in (
        ("pnpm-lock.yaml", "pnpm run test"),
        ("yarn.lock", "yarn test"),
        ("bun.lock", "bun run test"),
    ):
        sub = tmp_path / lockfile.replace(".", "_")
        sub.mkdir()
        (sub / "package.json").write_text(json.dumps({"scripts": {"test": "vitest"}}))
        (sub / lockfile).write_text("")
        r = detect(sub)
        assert r.commands["test"] == (expected,)


def test_detect_readonly_bounded_and_robust(tmp_path):
    (tmp_path / "package.json").write_text("{not json")
    (tmp_path / "pyproject.toml").write_text("= broken")
    big = tmp_path / "Makefile"
    big.write_text("x" * 500_000 + "\ntest:\n")
    before = {p.name: p.stat().st_mtime_ns for p in tmp_path.iterdir()}
    r = detect(tmp_path)
    assert "make" in r.toolchains and "test" not in r.commands  # target beyond read bound
    assert before == {p.name: p.stat().st_mtime_ns for p in tmp_path.iterdir()}
    assert sorted(os.listdir(tmp_path)) == ["Makefile", "package.json", "pyproject.toml"]
    assert r.llm_steps == 0
    assert r.within_budget is True


def test_detect_empty_and_missing_dir(tmp_path):
    r = detect(tmp_path)
    assert r.toolchains == () and r.commands == {} and r.within_budget
    assert "no recognized toolchain" in r.summary()
    missing = detect(tmp_path / "does-not-exist")
    assert missing.toolchains == () and missing.commands == {} and missing.llm_steps == 0


def test_layout_roundtrip_and_hint():
    assert convert_en_to_ru("ghbdtn") == "привет"
    assert convert_ru_to_en("привет") == "ghbdtn"
    h = suggest("ghbdtn")
    assert h and h.suggestion == "привет" and h.direction == "en->ru" and h.original == "ghbdtn"
    assert "привет" in h.format_side_hint()
    h2 = suggest("руддщ цщкдв")
    assert h2 and h2.suggestion == "hello world" and h2.direction == "ru->en"
    h3 = suggest("кгт еуыеы")
    assert h3 and h3.suggestion == "run tests" and h3.direction == "ru->en"
    h4 = suggest("[jhjij")
    assert h4 and h4.suggestion == "хорошо" and h4.direction == "en->ru"


def test_layout_no_false_positive_and_verbatim():
    assert suggest("please fix the build") is None
    assert suggest("привет, как дела") is None
    assert suggest("zzzz qqqq") is None
    assert suggest("mixed привет text") is None
    assert suggest("ab") is None
    prompt = "ghbdtn rfr ltkf"
    hint = suggest(prompt)
    assert hint is not None
    assert hint.original == prompt
    assert hint.suggestion == "привет как дела"
    assert prompt == "ghbdtn rfr ltkf"


def test_mask_restore_approved():
    calls = []
    m = SecretMasker(approval=lambda tag, d, t: calls.append((d, t)) or True)
    tag = m.mask(SECRET, destination="api.example.com", tool="http")
    assert SECRET not in tag
    assert m.mask_text(f"key={SECRET}") == f"key={tag}"
    assert m.restore(f"Bearer {tag}", destination="api.example.com", tool="http") == f"Bearer {SECRET}"
    assert calls == [("api.example.com", "http")]


def test_mask_validation_and_scoped_mask_text():
    m = SecretMasker(approval=lambda *a: True)
    with pytest.raises(ValueError):
        m.mask("", destination="api.example.com", tool="http")
    with pytest.raises(ValueError):
        m.mask(SECRET, destination="", tool="http")
    t1 = m.mask(SECRET, destination="host-a", tool="http")
    t2 = m.mask(SECRET_ALT, destination="host-b", tool="http")
    raw = f"{SECRET} {SECRET_ALT}"
    assert m.mask_text(raw, destination="host-a") == f"{t1} {SECRET_ALT}"
    assert m.mask_text(raw, destination="host-b") == f"{SECRET} {t2}"


def test_destination_mismatch_refuses():
    m = SecretMasker(approval=lambda *a: True)
    tag = m.mask(SECRET, destination="api.example.com", tool="http")
    with pytest.raises(RestoreRefused):
        m.restore(tag, destination="evil.example.com", tool="http")
    with pytest.raises(RestoreRefused):
        m.restore(tag, destination="api.example.com", tool="shell")


def test_restore_args_nested_and_fail_closed():
    m = SecretMasker(approval=lambda *a: True)
    t1 = m.mask(SECRET, destination="api.example.com", tool="http")
    t2 = m.mask(SECRET_ALT, destination="other.example.com", tool="http")
    payload = {"headers": {"Authorization": f"Bearer {t1}"}, "items": [t1, 42]}
    restored = m.restore_args(payload, destination="api.example.com", tool="http")
    assert restored == {"headers": {"Authorization": f"Bearer {SECRET}"}, "items": [SECRET, 42]}
    # Partial mismatch in nested structure refuses cleanly
    with pytest.raises(RestoreRefused):
        m.restore_args({"a": t1, "b": t2}, destination="api.example.com", tool="http")


def test_fail_closed_without_or_denied_approval():
    m = SecretMasker()
    tag = m.mask(SECRET, destination="h", tool="t")
    with pytest.raises(RestoreRefused):
        m.restore(tag, destination="h", tool="t")

    for bad_return in (False, None, 1, "yes"):
        m2 = SecretMasker(approval=lambda *a, r=bad_return: r)  # type: ignore[misc]
        tag2 = m2.mask(SECRET, destination="h", tool="t")
        with pytest.raises(RestoreRefused):
            m2.restore(tag2, destination="h", tool="t")

    def boom(*a):
        raise RuntimeError("x")

    m3 = SecretMasker(approval=boom)
    tag3 = m3.mask(SECRET, destination="h", tool="t")
    with pytest.raises(RestoreRefused):
        m3.restore(tag3, destination="h", tool="t")


def test_no_tags_does_not_invoke_approval():
    called = False

    def hook(*a):
        nonlocal called
        called = True
        return False

    m = SecretMasker(approval=hook)
    assert m.restore("plain text without tags", destination="h", tool="t") == "plain text without tags"
    assert called is False


def test_unknown_tag_and_per_runtime_keys():
    a, b = SecretMasker(approval=lambda *x: True), SecretMasker(approval=lambda *x: True)
    ta = a.mask(SECRET, destination="h", tool="t")
    tb = b.mask(SECRET, destination="h", tool="t")
    assert ta != tb  # random per-process key
    with pytest.raises(RestoreRefused):
        b.restore(ta, destination="h", tool="t")
    a.clear()
    with pytest.raises(RestoreRefused):
        a.restore(ta, destination="h", tool="t")


def test_no_key_persisted(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    m = SecretMasker(approval=lambda *a: True)
    m.restore(m.mask(SECRET, destination="h", tool="t"), destination="h", tool="t")
    assert list(tmp_path.iterdir()) == []
    src = (pathlib.Path(__file__).resolve().parents[1] / "src/harness/secret_tags.py").read_text()
    assert "open(" not in src and "write_text" not in src and "pickle" not in src


def test_edit_hints():
    assert model_family("anthropic/claude-sonnet-4") == "claude"
    assert model_family("GPT-5-codex") == "gpt"
    assert model_family("openai/o3-mini") == "gpt"
    assert model_family("o1") == "gpt"
    assert model_family("gemini-2.5-pro") == "gemini"
    assert model_family("qwen2.5-coder") == "qwen"
    assert model_family("deepseek-r1") == "deepseek"
    assert model_family("meta-llama-3.3") == "llama"
    assert model_family("demo1-custom") == "default"
    assert model_family("mystery-model") == "default"
    assert model_family("") == "default"
    assert edit_hint("gpt-4o") != edit_hint("claude-opus")
    assert edit_style("gpt-4o") == "patch"
    base = {"name": "edit", "description": "Edit a file."}
    out = adapt_schema(base, "claude-3")
    assert out["description"].startswith("Edit a file. ") and out["x_edit_style"] == "string_replace"
    assert adapt_schema(out, "claude-3")["description"] == out["description"]  # idempotent
    assert base == {"name": "edit", "description": "Edit a file."}
