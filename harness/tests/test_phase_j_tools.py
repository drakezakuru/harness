"""Phase J (0.1.4.0): code-map, SEARCH/REPLACE edit, background tools, skill base dir, auto-commit.

S135-01 code_map (symbols, reference graph, PageRank, top-N signatures, artifact offload),
S135-02 edit action (exact match, leading-indent tolerance, Did-you-mean, failure counter,
write fallback), S139-03 run_background/stop_background with a completion event, S139-17
skill_view returns the skill base directory, S135-04 optional auto-commit (off by default).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, FakeWeb, act, make_config, make_deps
from sqwidix.actions import ACTIONS, BACKGROUND_ACTIONS, ProtocolError, validate
from sqwidix.background import BackgroundLimitError, BackgroundTasks, format_background_event
from sqwidix.code_map import build_code_map, pagerank
from sqwidix.config import ConfigError, GitConfig, parse
from sqwidix.config_dump import dump_json
from sqwidix.edit_blocks import (
    EditProtocolError,
    SearchReplaceError,
    apply_search_replace,
    format_edit_error,
    normalize_edit_blocks,
)
from sqwidix.loop import MUTATING_ACTIONS, run_task
from sqwidix.safety import READ_ONLY_TOOLS
from sqwidix.session import Session
from sqwidix.skills_progressive import SkillsProgressiveIndex
from sqwidix.tool_passport import PASSPORTS
from sqwidix.tools import LocalPort

GIT = shutil.which("git") is not None
needs_git = pytest.mark.skipif(not GIT, reason="git CLI is required")


def _workspace(cfg) -> Path:
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def _journal(cfg, sid: str = "s1") -> list[dict]:
    path = Path(cfg.session.dir) / sid / "session.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _rows(cfg, kind: str, sid: str = "s1") -> list[dict]:
    return [row for row in _journal(cfg, sid) if row.get("kind") == kind]


def _all_observations(model: FakeModel) -> str:
    return "\n".join(message["content"] for call in model.calls for message in call)


def _run_background(inner: str, **params) -> str:
    """`act()` owns the keyword `action`, so the nested background call is built explicitly."""
    return json.dumps({"action": "run_background", "params": {"action": inner, "params": params}})


def _observations(cfg, sid: str = "s1") -> str:
    path = Path(cfg.session.dir) / sid / "transcript.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return "\n".join(row["content"] for row in rows if row.get("role") == "observation")


def _git_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@t"),
                       ("GIT_COMMITTER_NAME", "t"), ("GIT_COMMITTER_EMAIL", "t@t")):
        monkeypatch.setenv(key, value)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)


def _git(ws: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=ws, capture_output=True, text=True, check=True, timeout=30).stdout


def _init_repo(ws: Path) -> None:
    _git(ws, "init", "-q")
    (ws / "base.py").write_text("base = 1\n", encoding="utf-8")
    _git(ws, "add", "base.py")
    _git(ws, "commit", "-q", "-m", "base")


# --- S135-01: code-map -----------------------------------------------------------------------

def test_code_map_ranks_referenced_file_and_renders_signatures(tmp_path: Path) -> None:
    ws = tmp_path / "src"
    ws.mkdir()
    (ws / "billing.py").write_text(
        "class Invoice:\n"
        "    def total(self, items):\n"
        "        return sum(i.price for i in items)\n\n"
        "def calculate_invoice_total(items):\n"
        "    return sum(i.price for i in items)\n",
        encoding="utf-8",
    )
    (ws / "app.py").write_text(
        "from billing import calculate_invoice_total\n\n"
        "def main(items):\n"
        "    return calculate_invoice_total(items)\n",
        encoding="utf-8",
    )
    (ws / "unrelated.py").write_text("def unrelated_helper():\n    return 1\n", encoding="utf-8")

    cmap = build_code_map(ws, query="invoice total", top=5)

    assert cmap.files_scanned == 3 and cmap.edges >= 1
    by_path = {entry.path: entry for entry in cmap.entries}
    assert by_path["billing.py"].rank > by_path["unrelated.py"].rank
    rendered = cmap.render()
    assert "calculate_invoice_total" in rendered
    assert "def calculate_invoice_total(items):" in rendered  # signature, not the body
    assert "return sum(i.price for i in items)" not in rendered


def test_code_map_full_word_match_survives_short_preview_and_write(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = _workspace(cfg)
    prefix = "".join(f"def invoiceItem{i}():\n    pass\n" for i in range(6))
    original = prefix + "def calculateInvoiceTotal(items):\n    return sum(items)\n"
    (ws / "billing.py").write_text(original)
    updated = original.replace("calculateInvoiceTotal", "calculateInvoiceAmount")
    model = FakeModel([
        act("search_files", pattern="bill*.py"),
        act("code_map", query="calculate invoice total", top=1),
        act("search_text", pattern="return sum(items)"),
        act("read", path="billing.py"), act("read", path="billing.py"),
        act("write", path="billing.py", content=updated), act("read", path="billing.py"),
        act("code_map", query="calculate invoice amount", top=1), act("finish", summary="ok"),
    ])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "найди функцию и переименуй", "symbols")
    assert report.stop_reason == "finish" and len(model.calls) == 9
    outputs = [messages[-1]["content"] for messages in model.calls[1:]]
    assert "billing.py" in outputs[0] and "billing.py:14:" in outputs[2]
    assert "billing.py" in outputs[1] and "calculateInvoiceTotal [13-14]" in outputs[1]
    assert "return sum(items)" not in outputs[1] and "read cache hit" in outputs[4]
    for observation in outputs[6:]:
        assert "calculateInvoiceAmount" in observation and "calculateInvoiceTotal" not in observation
        assert "read cache hit" not in observation


def test_code_map_reports_mechanical_truncation(tmp_path: Path) -> None:
    for name in ("a.py", "b.py", "c.py"):
        (tmp_path / name).write_text(f"def {name[:-3]}():\n    return 1\n", encoding="utf-8")
    cmap = build_code_map(tmp_path, max_files=2)
    assert cmap.truncated is True
    assert "карта неполная" in cmap.render()


def test_pagerank_is_a_distribution_and_handles_dangling_nodes() -> None:
    ranks = pagerank(["a", "b", "c"], {"a": {"b": 1}}, {"a": 1.0, "b": 1.0, "c": 1.0})
    assert abs(sum(ranks.values()) - 1.0) < 1e-6
    assert ranks["b"] > ranks["a"]


def test_code_map_on_this_repository_matches_real_files(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[2] / "harness" / "src" / "harness"
    cmap = build_code_map(repo, query="config parse limits", top=100, max_files=80)
    assert cmap.entries, "the map must find files in the real harness package"
    assert all((repo / entry.path).is_file() for entry in cmap.entries)
    by_path = {entry.path: entry for entry in cmap.entries}
    assert "config.py" in by_path
    config_symbols = {symbol.name: symbol.signature for symbol in by_path["config.py"].symbols}
    assert config_symbols["Config"].startswith("class Config")
    assert "class ModelConfig" in cmap.render()


def test_code_map_tool_is_read_only_and_offloads_a_large_map(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "code_map" in ACTIONS and "code_map" in READ_ONLY_TOOLS
    assert PASSPORTS["code_map"].read_only is True
    cfg = make_config(tmp_path)
    ws = _workspace(cfg)
    for index in range(6):
        (ws / f"mod_{index}.py").write_text(
            f"def function_{index}(value):\n    return value + {index}\n", encoding="utf-8"
        )
    session = Session(Path(cfg.session.dir), "s1").create()
    port = LocalPort(ws, session)
    monkeypatch.setattr("sqwidix.tools.OUTPUT_LIMIT", 80)
    result = port.code_map(query="function")
    assert "вынесен в артефакт" in result
    artifact = re.search(r"артефакт: ([^\]\n]+)", result)
    assert artifact is not None and Path(artifact.group(1)).is_file()


# --- S135-02: SEARCH/REPLACE edit ------------------------------------------------------------

def test_edit_exact_block_is_applied_with_journal_and_syntax_note(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = _workspace(cfg)
    (ws / "a.py").write_text("def f():\n    x = 1\n    return x\n", encoding="utf-8")
    model = FakeModel([
        act("edit", path="a.py", search="    x = 1\n    return x", replace="    x = 2\n    return x"),
        act("finish", summary="ok"),
    ])
    deps, _ = make_deps(model, FakeBridge())

    report = run_task(cfg, deps, "правка", "s1")

    assert report.stop_reason == "finish"
    assert (ws / "a.py").read_text(encoding="utf-8") == "def f():\n    x = 2\n    return x\n"
    edited = [row for row in _journal(cfg) if row.get("tool") == "edit"]
    assert edited and edited[0]["ok"] is True and edited[0]["blocks"] == 1
    assert "синтаксис: ok" in _all_observations(model)


def test_edit_tolerates_leading_indent_and_one_blank_first_line(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "mod.py").write_text("def f():\n\tvalue = 1\n\treturn value\n", encoding="utf-8")
    blocks = normalize_edit_blocks({"search": "\n        value = 1\n        return value",
                                    "replace": "        value = 3\n        return value"})
    result = apply_search_replace((ws / "mod.py").read_text(encoding="utf-8"), blocks)
    # The replacement is inserted as given (indentation is not re-applied to it).
    assert "        value = 3\n        return value" in result
    assert "value = 1" not in result


def test_edit_preserves_crlf_newlines() -> None:
    text = "def f():\r\n    x = 1\r\n    return x\r\n"
    blocks = normalize_edit_blocks({"search": "    x = 1\n    return x", "replace": "    x = 5\n    return x"})
    assert apply_search_replace(text, blocks) == "def f():\r\n    x = 5\r\n    return x\r\n"


def test_edit_reports_did_you_mean_ambiguity_and_no_change() -> None:
    text = "def f():\n    target = 1\n    return target\n"
    with pytest.raises(SearchReplaceError) as missing:
        apply_search_replace(text, normalize_edit_blocks({"search": "    target = 9", "replace": "x"}))
    assert missing.value.kind == "not_found"
    formatted = format_edit_error(missing.value, failures=1)
    assert "Did you mean" in formatted and "строка 2" in formatted and "1/3" in formatted

    ambiguous_text = "x = 1\ny = 2\nx = 1\n"
    with pytest.raises(SearchReplaceError) as ambiguous:
        apply_search_replace(ambiguous_text, normalize_edit_blocks({"search": "x = 1", "replace": "x = 2"}))
    assert ambiguous.value.kind == "ambiguous"
    assert "неоднозначно" in str(ambiguous.value)

    with pytest.raises(SearchReplaceError) as unchanged:
        apply_search_replace("a = 1\n", normalize_edit_blocks({"search": "a = 1", "replace": "a = 1"}))
    assert unchanged.value.kind == "no_change"


def test_edit_three_failures_reach_the_write_fallback(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = _workspace(cfg)
    (ws / "a.py").write_text("def f():\n    value = 1\n", encoding="utf-8")
    model = FakeModel([
        act("edit", path="a.py", search="value = 9", replace="value = 2"),
        act("edit", path="a.py", search="value = 8", replace="value = 2"),
        act("edit", path="a.py", search="value = 7", replace="value = 2"),
        act("finish", summary="не вышло"),
    ])
    deps, _ = make_deps(model, FakeBridge())

    report = run_task(cfg, deps, "правка", "s1")

    assert report.stop_reason == "finish"
    observations = _observations(cfg)
    assert observations.count("Did you mean") >= 2
    assert "Неудачных edit подряд: 3/3" in observations
    assert "перепиши файл целиком действием write" in observations
    failures = _rows(cfg, "edit_failed")
    assert [row["consecutive"] for row in failures] == [1, 2, 3]
    assert (ws / "a.py").read_text(encoding="utf-8") == "def f():\n    value = 1\n"


def test_edit_validation_rejects_bad_blocks_and_secret_paths(tmp_path: Path) -> None:
    assert validate("edit", {"path": "a.py", "search": "a", "replace": "b"}).params["blocks"]
    with pytest.raises(ProtocolError):
        validate("edit", {"path": "a.py", "search": "a", "replace": "b", "blocks": []})
    with pytest.raises(ProtocolError):
        validate("edit", {"path": "a.py", "blocks": [{"search": "", "replace": "b"}]})
    with pytest.raises(EditProtocolError):
        normalize_edit_blocks({"blocks": [{"search": "a", "replace": "b", "extra": 1}]})
    with pytest.raises(EditProtocolError):
        normalize_edit_blocks({"search": "\n", "replace": "x"})

    ws = tmp_path / "ws"
    ws.mkdir()
    port = LocalPort(ws)
    (ws / ".env").write_text("A=1\n", encoding="utf-8")
    from sqwidix.port import ToolError

    with pytest.raises(ToolError):
        port.edit(".env", "A=1", "A=2")
    binary = ws / "blob.bin"
    binary.write_bytes(b"a\0b")
    with pytest.raises(ToolError):
        port.edit("blob.bin", "a", "b")
    (ws / "ok.py").write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(ToolError, match="Did you mean"):
        port.edit("ok.py", "x = 9", "x = 2")


def test_edit_mutating_action_stays_in_the_mutating_set() -> None:
    assert "edit" in MUTATING_ACTIONS


# --- S139-03: background tool runs -----------------------------------------------------------

class _SignalledWeb(FakeWeb):
    """Fake network client that signals completion (and can block until released)."""

    def __init__(self, done: threading.Event, release: threading.Event | None = None) -> None:
        self.done, self.release = done, release

    def fetch(self, url: str) -> str:
        if self.release is not None:
            self.release.wait(5.0)
        result = f"содержимое {url}"
        self.done.set()
        return result


def test_background_completion_is_journaled_chatted_and_observed(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = _workspace(cfg)
    (ws / "b.txt").write_text("bee\n", encoding="utf-8")
    done = threading.Event()

    def script(messages: list[dict[str, str]]) -> str:
        number = len(model.calls)  # called after FakeModel recorded this call
        if number == 1:
            return _run_background("web_fetch", url="https://example.test/x")
        if number == 2:
            assert done.wait(5.0)
            time.sleep(0.1)  # let the background thread enqueue its completion event
            return act("read", path="b.txt")
        return act("finish", summary="ok")

    model = FakeModel(script)
    deps, lines = make_deps(model, FakeBridge(), web=_SignalledWeb(done))

    report = run_task(cfg, deps, "фон", "s1")

    assert report.stop_reason == "finish"
    started = _rows(cfg, "background_start")
    completed = _rows(cfg, "background_complete")
    assert started and re.fullmatch(r"bg-[0-9a-f]{32}-1", started[0]["task_id"])
    task_id = started[0]["task_id"]
    assert completed and completed[0]["task_id"] == task_id and completed[0]["ok"] is True
    assert any(f"фон {task_id}: завершён" in line for line in lines)
    assert "содержимое https://example.test/x" in _all_observations(model)


def test_background_stop_discards_the_late_result(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    _workspace(cfg)
    release, done = threading.Event(), threading.Event()

    def script(messages: list[dict[str, str]]) -> str:
        number = len(model.calls)
        if number == 1:
            return _run_background("web_fetch", url="https://example.test/slow")
        if number == 2:
            joined = "\n".join(message["content"] for message in messages)
            task_id = re.search(r"bg-[0-9a-f]{32}-\d+", joined)
            assert task_id is not None
            return act("stop_background", task_id=task_id.group(0))
        release.set()
        return act("finish", summary="ok")

    model = FakeModel(script)
    deps, lines = make_deps(model, FakeBridge(), web=_SignalledWeb(done, release))
    try:
        report = run_task(cfg, deps, "фон", "s1")
    finally:
        release.set()

    assert report.stop_reason == "finish"
    stop_rows = _rows(cfg, "background_stop")
    assert stop_rows and stop_rows[0]["state"] == "running"
    assert "поздний результат будет отброшен" in _all_observations(model)
    assert any(f"фон {stop_rows[0]['task_id']}: остановка" in line for line in lines)
    assert not [row for row in _rows(cfg, "background_complete") if row.get("ok")]


def test_background_rejects_mutating_actions_and_limits_live_tasks() -> None:
    with pytest.raises(ProtocolError):
        validate("run_background", {"action": "write", "params": {"path": "a", "content": "x"}})
    with pytest.raises(ProtocolError):
        validate("run_background", {"action": "not_a_tool"})
    assert "read" in BACKGROUND_ACTIONS and "code_map" in BACKGROUND_ACTIONS

    gate = threading.Event()
    tasks = BackgroundTasks(max_tasks=2)
    try:
        tasks.start("read", {}, lambda: gate.wait(5) or "late")
        tasks.start("read", {}, lambda: gate.wait(5) or "late")
        with pytest.raises(BackgroundLimitError):
            tasks.start("read", {}, lambda: "third")
    finally:
        tasks.cancel_all()
        gate.set()


def test_background_failure_event_is_an_honest_error() -> None:
    tasks = BackgroundTasks()
    tasks.start("read", {"path": "missing"}, lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    events = tasks.drain(join_s=2.0)
    assert len(events) == 1 and events[0].ok is False
    assert "boom" in format_background_event(events[0])


# --- S139-17: skill base directory -----------------------------------------------------------

def test_skill_view_returns_base_dir_and_read_resolves_it(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    ws = _workspace(cfg)
    roots = tmp_path / "skills"
    skill_dir = roots / "group" / "alpha"
    (skill_dir / "scripts").mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# Alpha\n\nЗапусти scripts/run.sh\n", encoding="utf-8")
    (skill_dir / "scripts" / "run.sh").write_text("echo alpha\n", encoding="utf-8")
    index = SkillsProgressiveIndex([roots])

    assert index.base_dir("alpha") == skill_dir.resolve()
    viewed = index.view("alpha")
    assert "каталог навыка" in viewed and str(skill_dir.resolve()) in viewed

    port = LocalPort(ws, skill_roots=tuple(index.roots))
    observed = port.read(str(skill_dir / "scripts" / "run.sh"))
    assert "echo alpha" in observed and 'source="skill:' in observed and "run.sh" in observed
    from sqwidix.port import ToolError

    with pytest.raises(ToolError):
        port.write(str(skill_dir / "scripts" / "run.sh"), "echo hacked\n")


def test_skill_view_base_dir_is_usable_from_the_loop(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    _workspace(cfg)
    roots = tmp_path / "skills"
    (roots / "alpha").mkdir(parents=True)
    (roots / "alpha" / "SKILL.md").write_text("# Alpha\n", encoding="utf-8")
    script = roots / "alpha" / "scripts" / "run.sh"
    script.parent.mkdir()
    script.write_text("echo loop-skill\n", encoding="utf-8")
    index = SkillsProgressiveIndex([roots])
    model = FakeModel([
        act("skill_view", name="alpha"),
        act("read", path=str(script)),
        act("finish", summary="ok"),
    ])
    deps, _ = make_deps(model, FakeBridge(), skills_index=index)

    report = run_task(cfg, deps, "навык", "s1")

    assert report.stop_reason == "finish"
    assert "echo loop-skill" in _all_observations(model)


# --- S135-04: optional auto-commit -----------------------------------------------------------

def _git_replies(ws: Path) -> list[str]:
    return [act("write", path="a.py", content="a = 1\n"), act("finish", summary="ok")]


@needs_git
def test_auto_commit_is_off_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _git_env(monkeypatch)
    cfg = make_config(tmp_path)
    ws = _workspace(cfg)
    _init_repo(ws)
    model = FakeModel(_git_replies(ws))
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "запись", "s1")

    assert (ws / "a.py").is_file()
    assert _git(ws, "rev-list", "--count", "HEAD").strip() == "1"
    assert not _rows(cfg, "auto_commit")


@needs_git
def test_auto_commit_per_step_commits_only_the_agents_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _git_env(monkeypatch)
    cfg = make_config(tmp_path, model={"model": "fake-model"},
                      git={"auto_commit": "per_step", "trailer": True})
    ws = _workspace(cfg)
    _init_repo(ws)
    (ws / "base.py").write_text("base = 2  # user edit\n", encoding="utf-8")  # dirty before the run
    model = FakeModel([
        act("write", path="base.py", content="base = 3\n"),  # the agent must not commit a pre-dirty file
        act("write", path="a.py", content="a = 1\n"),
        act("finish", summary="ok"),
    ])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "запись", "s1")

    assert _git(ws, "rev-list", "--count", "HEAD").strip() == "2"
    subject = _git(ws, "log", "-1", "--format=%s").strip()
    assert subject == "sqwidix: write a.py"
    body = _git(ws, "log", "-1", "--format=%b")
    assert "Co-authored-by: sqwidix (fake-model)" in body
    committed = _git(ws, "show", "--name-only", "--format=", "HEAD").split()
    assert committed == ["a.py"]
    assert "base.py" in _git(ws, "status", "--porcelain")
    skipped = [row for row in _rows(cfg, "auto_commit") if row.get("skipped")]
    assert skipped and skipped[0]["skipped"] == "dirty_before_write" and skipped[0]["path"] == "base.py"


@needs_git
def test_auto_commit_per_task_waits_for_finish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _git_env(monkeypatch)
    cfg = make_config(tmp_path, git={"auto_commit": "per_task", "trailer": False})
    ws = _workspace(cfg)
    _init_repo(ws)
    model = FakeModel([
        act("write", path="a.py", content="a = 1\n"),
        act("write", path="b.py", content="b = 1\n"),
        act("finish", summary="ok"),
    ])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "запись", "s1")

    assert _git(ws, "rev-list", "--count", "HEAD").strip() == "2"
    committed = sorted(_git(ws, "show", "--name-only", "--format=", "HEAD").split())
    assert committed == ["a.py", "b.py"]
    assert "Co-authored-by" not in _git(ws, "log", "-1", "--format=%b")
    event = _rows(cfg, "auto_commit")[-1]
    assert event["ok"] is True and event["mode"] == "per_task"


@needs_git
def test_auto_commit_skips_gitignored_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _git_env(monkeypatch)
    cfg = make_config(tmp_path, git={"auto_commit": "per_step"})
    ws = _workspace(cfg)
    _init_repo(ws)
    (ws / ".gitignore").write_text("*.log\n", encoding="utf-8")
    model = FakeModel([
        act("write", path="debug.log", content="noise\n"),
        act("write", path="kept.py", content="kept = 1\n"),
        act("finish", summary="ok"),
    ])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "запись", "s1")

    committed = _git(ws, "show", "--name-only", "--format=", "HEAD").split()
    assert committed == ["kept.py"]
    skipped = [row for row in _rows(cfg, "auto_commit") if row.get("skipped") == "gitignored"]
    assert skipped and skipped[0]["paths"] == ["debug.log"]


@needs_git
def test_auto_commit_covers_the_edit_action(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _git_env(monkeypatch)
    cfg = make_config(tmp_path, git={"auto_commit": "per_step"})
    ws = _workspace(cfg)
    (ws / "a.py").write_text("value = 1\n", encoding="utf-8")
    _git(ws, "init", "-q")
    _git(ws, "add", "a.py")
    _git(ws, "commit", "-q", "-m", "base")
    model = FakeModel([
        act("edit", path="a.py", search="value = 1", replace="value = 2"),
        act("finish", summary="ok"),
    ])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "правка", "s1")

    assert _git(ws, "rev-list", "--count", "HEAD").strip() == "2"
    assert _git(ws, "log", "-1", "--format=%s").strip() == "sqwidix: edit a.py"
    assert "value = 2" in _git(ws, "show", "HEAD:a.py")


@needs_git
def test_auto_commit_without_a_repository_is_journaled_not_fatal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _git_env(monkeypatch)
    cfg = make_config(tmp_path, git={"auto_commit": "per_step"})
    ws = _workspace(cfg)  # no git init
    model = FakeModel([act("write", path="a.py", content="a = 1\n"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    report = run_task(cfg, deps, "запись", "s1")

    assert report.stop_reason == "finish" and (ws / "a.py").is_file()
    skipped = [row for row in _rows(cfg, "auto_commit") if row.get("skipped")]
    assert skipped and skipped[0]["skipped"] == "not_a_git_repo"


@needs_git
def test_auto_commit_message_template_is_deterministic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _git_env(monkeypatch)
    cfg = make_config(tmp_path, git={"auto_commit": "per_step",
                                     "message": "chore: {action} {paths}"})
    ws = _workspace(cfg)
    _init_repo(ws)
    model = FakeModel([act("write", path="a.py", content="a = 1\n"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "запись", "s1")

    assert _git(ws, "log", "-1", "--format=%s").strip() == "chore: write a.py"


def test_git_config_is_strict_and_round_trips_through_the_dump() -> None:
    cfg = parse({"git": {"auto_commit": "per_task", "message": "auto", "trailer": False}})
    assert cfg.git == GitConfig(auto_commit="per_task", message="auto", trailer=False)
    dumped = json.loads(dump_json(cfg))
    assert dumped["git"]["auto_commit"] == "per_task"
    assert parse(dumped).git == cfg.git
    for bad in ({"auto_commit": "sometimes"}, {"message": ""}, {"message": "fixed without placeholders"},
                {"message": "{action} {unknown}"}, {"trailer": "yes"}):
        with pytest.raises(ConfigError):
            parse({"git": bad})
