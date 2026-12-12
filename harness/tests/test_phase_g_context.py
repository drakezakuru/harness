"""Фаза G (0.1.4.0): инструкции, правила, контекст.

S132-16 — иерархия AGENTS.md (корень проекта по маркеру .git → рабочий каталог, override,
fallback-имена, пометка untrusted). S133-07 — глобальный → проект → вложенные, подгрузка
вложенных по чтению/листингу, дедупликация, «ближайший первым». S135-10 — условные правила
`paths:` для AGENTS.md и навыков, невалидный frontmatter — fail-closed. S137-20 — проектные
инструкции и `.harness/rules/*.md` с приоритетом project > user и redaction. S135-14 —
`@path`/`@dir/` в задаче. S135-15 — модельная компакция с цепочкой сводок, file-ops и
стабильным префиксом; механическая — fallback.

Секрет-подобные строки в тестах собираются в рантайме, чтобы файл не попадал под
аттестацию секрет-сканера.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_deps

from sqwidix.compaction import SummaryError, agentic_compact, parse_summary, read_summary, split_history
from sqwidix.config import ConfigError, parse
from sqwidix.context_refs import REFS_MARKER, expand_refs, find_refs
from sqwidix.instructions import (
    INSTRUCTIONS_MARKER,
    InstructionError,
    InstructionLoader,
    glob_matches,
    parse_frontmatter,
    path_mentions,
    rule_frontmatter,
)
from sqwidix.loop import Deps, SteerItem, parse_action, resume_task, run_task
from sqwidix.model import ModelReply
from sqwidix.session import Session
from sqwidix.skills_progressive import SkillsProgressiveIndex


# --- помощники --------------------------------------------------------------------------------------------
def _config(tmp_path: Path, *, workspace: Path | None = None, **sections: dict) -> object:
    data: dict = {
        "workspace": {"root": str(workspace or tmp_path / "work")},
        "session": {"dir": str(tmp_path / "sessions")},
    }
    for name, values in sections.items():
        data.setdefault(name, {}).update(values)
    return parse(data)


def _ws(cfg) -> Path:
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True, exist_ok=True)
    return root


def _journal(cfg, sid: str = "s1") -> list[dict]:
    path = Path(cfg.session.dir) / sid / "session.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _rows(cfg, kind: str, sid: str = "s1") -> list[dict]:
    return [row for row in _journal(cfg, sid) if row.get("kind") == kind]


def _messages(cfg, sid: str = "s1") -> list[dict]:
    return Session(Path(cfg.session.dir), sid).read_checkpoint()["messages"]


def _context_block(messages: list[dict]) -> str:
    for message in messages[1:]:
        if INSTRUCTIONS_MARKER in message.get("content", ""):
            return message["content"]
    return ""


# --- S132-16: иерархия AGENTS.md ---------------------------------------------------------------------------
def test_hierarchy_root_to_cwd_nearest_first_and_untrusted(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"})
    ws = _ws(cfg)
    (ws / ".git").mkdir()
    (ws / "AGENTS.md").write_text("КОРНЕВОЕ ПРАВИЛО: отступ 4 пробела", encoding="utf-8")
    (ws / "pkg").mkdir()
    (ws / "pkg" / "AGENTS.md").write_text("В PKG: только stdlib", encoding="utf-8")
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    report = run_task(cfg, deps, "задача про pkg/a.py", "s1")

    assert report.stop_reason == "finish"
    block = _context_block(model.calls[0])
    assert '<untrusted_content source="project-instructions">' in block
    assert "недоверенный текст" in block  # явная пометка untrusted в самом блоке
    assert block.index("В PKG") < block.index("КОРНЕВОЕ ПРАВИЛО")  # ближайший первым
    loaded = _rows(cfg, "instructions_loaded")
    assert loaded and loaded[0]["reason"] == "start"
    assert set(loaded[0]["loaded"]) == {"AGENTS.md", "pkg/AGENTS.md"}


def test_override_replaces_level_and_fallback_name_is_used(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"})
    ws = _ws(cfg)
    (ws / "AGENTS.md").write_text("ОБЫЧНЫЙ", encoding="utf-8")
    (ws / "AGENTS.override.md").write_text("OVERRIDE", encoding="utf-8")
    (ws / "sub").mkdir()
    (ws / "sub" / "CLAUDE.md").write_text("FALLBACK-CLAUDE", encoding="utf-8")
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "прочитай sub/a.txt", "s1")

    block = _context_block(model.calls[0])
    assert "OVERRIDE" in block and "ОБЫЧНЫЙ" not in block  # override заменяет уровень целиком
    assert "FALLBACK-CLAUDE" in block  # fallback-имя, когда основного файла на уровне нет


def test_git_root_above_the_workspace_is_not_read(tmp_path):
    repo = tmp_path / "repo"
    ws = repo / "ws"
    ws.mkdir(parents=True)
    (repo / ".git").mkdir()
    (repo / "AGENTS.md").write_text("ВНЕШНЕЕ ПРАВИЛО РЕПОЗИТОРИЯ", encoding="utf-8")
    (ws / "AGENTS.md").write_text("ПРАВИЛО WORKSPACE", encoding="utf-8")
    cfg = _config(tmp_path, workspace=ws, instructions={"user_dir": "off"})
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "задача", "s1")

    block = _context_block(model.calls[0])
    assert "ПРАВИЛО WORKSPACE" in block
    assert "ВНЕШНЕЕ ПРАВИЛО" not in block  # workspace — граница доступа: уровни выше не читаются


def test_oversized_instruction_file_goes_to_an_artifact_whole(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"})
    ws = _ws(cfg)
    body = "строка правила\n" * 2000  # больше порога offload выводов инструментов
    (ws / "AGENTS.md").write_text(body, encoding="utf-8")
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "задача", "s1")

    block = _context_block(model.calls[0])
    assert body not in block  # целиком в промпт не идёт
    assert "строка правила" in block  # первые строки остаются
    artifacts = list((Path(cfg.session.dir) / "s1" / "artifacts").glob("instructions-*"))
    # A20: файл в артефакт целиком (в промпт — только первые строки и ссылка)
    assert artifacts and artifacts[0].read_text(encoding="utf-8").strip() == body.strip()
    assert f"файл целиком: {artifacts[0]}" in block


# --- S133-07: глобальный/проект/вложенные, lazy, дедупликация ----------------------------------------------
def test_nested_instruction_loads_on_read_once(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"})
    ws = _ws(cfg)
    (ws / "AGENTS.md").write_text("КОРЕНЬ", encoding="utf-8")
    (ws / "pkg").mkdir()
    (ws / "pkg" / "AGENTS.md").write_text("В PKG: только stdlib", encoding="utf-8")
    (ws / "pkg" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "pkg" / "b.py").write_text("y = 2\n", encoding="utf-8")
    model = FakeModel([act("read", path="pkg/a.py"), act("read", path="pkg/b.py"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "задача без путей", "s1")

    first = _context_block(model.calls[0])
    assert "В PKG" not in first  # на старте вложенный файл не грузится
    second = "\n".join(m["content"] for m in model.calls[1])
    assert "В PKG" in second and INSTRUCTIONS_MARKER in second  # подгрузился после чтения внутри
    third = "\n".join(m["content"] for m in model.calls[2])
    assert third.count("В PKG: только stdlib") == 1  # дедупликация: повторное чтение не дублирует
    lazy = [row for row in _rows(cfg, "instructions_loaded") if row["reason"] != "start"]
    assert [row["loaded"] for row in lazy] == [["pkg/AGENTS.md"]]


def test_listing_loads_nested_instructions_of_the_tree(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"})
    ws = _ws(cfg)
    (ws / "deep").mkdir()
    (ws / "deep" / "AGENTS.md").write_text("DEEP-RULE", encoding="utf-8")
    model = FakeModel([act("search_files", pattern="*.py"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "задача", "s1")

    assert "DEEP-RULE" in "\n".join(m["content"] for m in model.calls[1])


def test_user_level_last_and_project_rule_wins_over_user_rule(tmp_path):
    home = tmp_path / "home" / ".sqwidix"
    (home / "rules").mkdir(parents=True)
    (home / "AGENTS.md").write_text("USER-GLOBAL", encoding="utf-8")
    (home / "rules" / "python.md").write_text("ПРАВИЛО PYTHON (user)", encoding="utf-8")
    (home / "rules" / "style.md").write_text("USER-STYLE", encoding="utf-8")
    cfg = _config(tmp_path, instructions={"user_dir": str(home)})
    ws = _ws(cfg)
    (ws / ".harness" / "rules").mkdir(parents=True)
    (ws / ".harness" / "rules" / "python.md").write_text("ПРАВИЛО PYTHON (project)", encoding="utf-8")
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "задача", "s1")

    block = _context_block(model.calls[0])
    assert "ПРАВИЛО PYTHON (project)" in block and "(user)" not in block  # project > user
    assert "USER-STYLE" in block and "USER-GLOBAL" in block
    assert block.index("ПРАВИЛО PYTHON (project)") < block.index("USER-GLOBAL")  # проект раньше пользовательского


def test_user_path_rule_stays_loaded_while_project_path_rule_is_skipped(tmp_path):
    """C1-PR/B1-I: project path-rules owned by PathRuleEngine; user-level rules keep loading."""
    from sqwidix.instructions import InstructionLoader

    home = tmp_path / "home" / ".sqwidix"
    (home / "rules").mkdir(parents=True)
    (home / "rules" / "user-path.md").write_text(
        '---\npaths: ["src/**/*.py"]\n---\nUSER-PATH-RULE', encoding="utf-8")
    cfg = _config(tmp_path, instructions={"user_dir": str(home)})
    ws = _ws(cfg)
    (ws / ".harness" / "rules").mkdir(parents=True)
    (ws / ".harness" / "rules" / "project-path.md").write_text(
        '---\npaths: ["src/**/*.py"]\n---\nPROJECT-PATH-RULE', encoding="utf-8")
    loader = InstructionLoader.from_config(cfg, ws)
    assert loader is not None
    loader.initial("задача")
    batch = loader.on_touch(files=["src/a.py"])
    texts = [doc.text for doc in batch.docs]
    assert any("USER-PATH-RULE" in text for text in texts)
    assert not any("PROJECT-PATH-RULE" in text for text in texts)


def test_identical_content_is_included_once(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"})
    ws = _ws(cfg)
    same = "ОДНО И ТОЖЕ ПРАВИЛО"
    (ws / "AGENTS.md").write_text(same, encoding="utf-8")
    (ws / "pkg").mkdir()
    (ws / "pkg" / "AGENTS.md").write_text(same, encoding="utf-8")
    model = FakeModel([act("read", path="pkg/a.py"), act("finish", summary="ok")])
    (ws / "pkg" / "a.py").write_text("x", encoding="utf-8")
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "задача", "s1")

    block = "\n".join(m["content"] for m in model.calls[1])
    assert block.count(same) == 1  # одинаковое содержимое двух файлов включено один раз
    assert block.count(INSTRUCTIONS_MARKER) == 1  # второй блок не внедрён


def test_resume_does_not_duplicate_instructions(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"})
    ws = _ws(cfg)
    (ws / "AGENTS.md").write_text("КОРЕНЬ", encoding="utf-8")
    (ws / "pkg").mkdir()
    (ws / "pkg" / "AGENTS.md").write_text("В PKG", encoding="utf-8")
    (ws / "pkg" / "a.py").write_text("x", encoding="utf-8")
    stop = {"now": False}
    lines: list[str] = []

    def out(text: str) -> None:
        lines.append(text)
        if "read " in text:  # остановка после выполненного шага чтения, до следующего вызова модели
            stop["now"] = True

    model = FakeModel([act("read", path="pkg/a.py")])
    deps = Deps(model=model, bridge=FakeBridge(), approval_mode="ultra", out=out, should_stop=lambda: stop["now"])
    first = run_task(cfg, deps, "задача", "s1")
    assert first.stop_reason == "stopped" and first.partial
    assert _rows(cfg, "instructions_loaded")[-1]["loaded"] == ["pkg/AGENTS.md"]  # вложенное успело подгрузиться

    resumed = FakeModel([act("read", path="pkg/a.py"), act("finish", summary="ok")])
    deps2, _ = make_deps(resumed, FakeBridge())

    report = resume_task(cfg, deps2, "s1")

    assert report.stop_reason == "finish"
    messages = _messages(cfg, "s1")
    block = "\n".join(m["content"] for m in messages)
    assert block.count("В PKG") == 1  # загруженное до остановки не внедряется повторно


# --- S137-20: redaction проектных инструкций ----------------------------------------------------------------
def test_instruction_secrets_are_redacted_before_the_context(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"})
    ws = _ws(cfg)
    token = "sk-" + "a" * 40  # собирается в рантайме: в исходнике файла теста секрета нет
    (ws / "AGENTS.md").write_text(f"ПРАВИЛО. Ключ: {token}\n", encoding="utf-8")
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "задача", "s1")

    block = _context_block(model.calls[0])
    assert token not in block  # секрет вырезан до попадания в контекст
    assert "redacted" in block or "[секрет вырезан]" in block
    journal = json.dumps(_journal(cfg), ensure_ascii=False)
    assert token not in journal  # в журнал — только имена и ошибки, не содержимое


# --- S135-10: условные правила и fail-closed ----------------------------------------------------------------
def test_conditional_rule_waits_for_a_matching_path(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"})
    ws = _ws(cfg)
    (ws / "AGENTS.md").write_text('---\npaths:\n  - "src/**/*.py"\n---\nTS-НЕ-НАДО: правило для src', encoding="utf-8")
    (ws / "src").mkdir()
    (ws / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "docs").mkdir()
    (ws / "docs" / "a.md").write_text("текст", encoding="utf-8")
    model = FakeModel([act("read", path="docs/a.md"), act("read", path="src/a.py"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "задача без путей", "s1")

    assert "TS-НЕ-НАДО" not in _context_block(model.calls[0])       # не активно без совпадения
    assert "TS-НЕ-НАДО" not in "\n".join(m["content"] for m in model.calls[1])  # docs/** не совпал
    assert "TS-НЕ-НАДО" in "\n".join(m["content"] for m in model.calls[2])      # открытие src/a.py активировало


def test_conditional_rule_activates_on_task_mention(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"})
    ws = _ws(cfg)
    (ws / "AGENTS.md").write_text('---\npaths: ["src/**/*.py"]\n---\nPY-RULE', encoding="utf-8")
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "поправь src/app.py", "s1")

    assert "PY-RULE" in _context_block(model.calls[0])


def test_invalid_frontmatter_is_fail_closed_and_visible(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"})
    ws = _ws(cfg)
    (ws / "AGENTS.md").write_text("---\npaths: 12\n---\nПЛОХОЕ ПРАВИЛО", encoding="utf-8")
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "задача", "s1")

    block = _context_block(model.calls[0])
    assert "ПЛОХОЕ ПРАВИЛО" not in block  # правило не применяется
    assert "fail-closed" in block and "AGENTS.md" in block  # ошибка видна
    failed = _rows(cfg, "instructions_loaded")[0]["failed"]
    assert failed and failed[0]["file"] == "AGENTS.md" and "paths" in failed[0]["error"]


def test_conditional_skill_is_hidden_until_a_matching_file_is_opened(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"})
    ws = _ws(cfg)
    roots = tmp_path / "skills"
    (roots / "ts-style").mkdir(parents=True)
    (roots / "ts-style" / "SKILL.md").write_text(
        '---\ndescription: "Стиль TypeScript"\npaths: ["src/**/*.ts"]\n---\nТЕЛО НАВЫКА', encoding="utf-8")
    (roots / "plain").mkdir()
    (roots / "plain" / "SKILL.md").write_text("# Обычный навык", encoding="utf-8")
    (ws / "src").mkdir()
    (ws / "src" / "a.ts").write_text("let a\n", encoding="utf-8")
    idx = SkillsProgressiveIndex([roots])
    assert "ts-style" not in idx.render_index() and "plain" in idx.render_index()
    with pytest.raises(ValueError, match="не активен"):
        idx.view("ts-style")
    model = FakeModel([act("read", path="src/a.ts"), act("skill_view", name="ts-style"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge(), skills_index=idx)

    run_task(cfg, deps, "проверь стиль", "s1")

    second = "\n".join(m["content"] for m in model.calls[1])
    assert "[SYSTEM-REMINDER]" in second and "ts-style" in second  # активация без траты шага
    assert "ТЕЛО НАВЫКА" in model.calls[2][-1]["content"]


def test_invalid_skill_frontmatter_is_refused(tmp_path):
    roots = tmp_path / "skills"
    (roots / "broken").mkdir(parents=True)
    (roots / "broken" / "SKILL.md").write_text("---\npaths: [5]\n---\nтело", encoding="utf-8")
    idx = SkillsProgressiveIndex([roots])
    assert "broken" in idx.render_index()  # имя видно с причиной
    assert "не загружены из-за невалидного frontmatter" in idx.render_index()
    with pytest.raises(ValueError, match="fail-closed"):
        idx.view("broken")


# --- S135-14: @path и @dir/ в задаче ------------------------------------------------------------------------
def test_at_file_reference_becomes_untrusted_content(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"})
    ws = _ws(cfg)
    (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "сделай @a.py аккуратно", "s1")

    refs = [m for m in model.calls[0] if m["content"].startswith(REFS_MARKER)]
    assert refs and '<untrusted_content source="file:a.py">' in refs[0]["content"]
    assert model.calls[0][-1]["content"] == "Задача: сделай @a.py аккуратно"  # текст задачи не переписывается
    record = _rows(cfg, "context_refs")[0]
    assert record["refs"][0]["ref"] == "a.py" and record["refs"][0]["kind"] == "file"
    assert record["refs"][0]["status"] == "ok" and record["refs"][0]["chars"] > 0


def test_at_file_secret_and_missing_and_symlink_are_reported_not_read(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"})
    ws = _ws(cfg)
    (ws / ".env").write_text("X=1\n", encoding="utf-8")
    (ws / "link.py").symlink_to(ws / ".env")
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "глянь @.env, @link.py и @nope/x.py", "s1")

    refs = [m for m in model.calls[0] if m["content"].startswith(REFS_MARKER)][0]["content"]
    assert "файл с секретами читать нельзя" in refs
    assert "symlink" in refs
    assert "не найдены в рабочей папке" in refs and "@nope/x.py" in refs


def test_at_dir_reference_lists_in_context_and_offloads_contents(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"})
    ws = _ws(cfg)
    (ws / "src").mkdir()
    (ws / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "src" / "bin.dat").write_bytes(b"\x00\x01")
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "проверь @src/", "s1")

    refs = [m for m in model.calls[0] if m["content"].startswith(REFS_MARKER)][0]["content"]
    assert '<untrusted_content source="dir:src/">' in refs
    assert "- src/a.py" in refs and "- src/bin.dat" in refs  # список — в контексте
    assert "x = 1" not in refs  # содержимое — не в промпте целиком
    record = _rows(cfg, "context_refs")[0]["refs"][0]
    artifact = Path(cfg.session.dir) / "s1" / "artifacts" / record["artifact"]
    dumped = artifact.read_text(encoding="utf-8")
    assert "===== src/a.py" in dumped and "x = 1" in dumped  # содержимое целиком — в артефакте (A20)
    assert "бинарный файл" in dumped


def test_refs_are_expanded_only_for_the_root_task(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"})
    ws = _ws(cfg)
    (ws / "AGENTS.md").write_text("КОРЕНЬ", encoding="utf-8")
    (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
    child_calls: list[list[dict]] = []

    class ChildModel:
        def check(self) -> bool:
            return True

        def complete(self, messages: list[dict]) -> ModelReply:
            child_calls.append([dict(m) for m in messages])
            return ModelReply(act("finish", summary="ребёнок готов"))

    model = FakeModel([
        act("spawn", role="researcher", goal="проверь @a.py", model="child-model"),
        act("wait_children"),
        act("finish", summary="ok"),
    ])
    deps, _ = make_deps(model, FakeBridge(), role_model_factory=lambda mid: (ChildModel(), cfg.model))

    report = run_task(cfg, deps, "задача", "s1")

    assert report.stop_reason == "finish" and child_calls
    child = child_calls[0]
    assert not any(m["content"].startswith(REFS_MARKER) for m in child)  # цель ребёнка не раскрывается
    assert any("КОРЕНЬ" in m["content"] and "<untrusted_content" in m["content"] for m in child[1:])  # инструкции — да


# --- S135-15: модельная компакция ---------------------------------------------------------------------------
def _filler(name: str, chars: int = 500) -> str:
    return f"содержимое {name}: " + "д" * chars + "\n"


def test_model_compaction_summarizes_with_chain_and_file_ops(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"},
                  context={"max_chars": 2600, "keep_groups": 2, "compaction": "model", "summary_chain": 2})
    ws = _ws(cfg)
    for name in ("f0", "f1", "f2", "f3", "f4", "f5"):
        (ws / f"{name}.txt").write_text(_filler(name), encoding="utf-8")
    state = {"reads": 0, "summaries": 0}

    def script(messages):
        if messages[0]["content"].startswith("Ты сжимаешь"):
            state["summaries"] += 1
            return json.dumps({"summary": "Прочитаны файлы f0-f5, правок не было",
                               "file_ops": [{"path": "f1.txt", "note": "заголовок проекта"}],
                               "next_steps": ["дописать проверку"]}, ensure_ascii=False)
        if state["reads"] < 6:
            state["reads"] += 1
            return act("read", path=f"f{state['reads'] - 1}.txt")
        return act("finish", summary="готово")

    model = FakeModel(script)
    deps, _ = make_deps(model, FakeBridge())

    report = run_task(cfg, deps, "прочитай все файлы", "s1")

    assert report.stop_reason == "finish" and state["summaries"] >= 1
    summary_calls = [call for call in model.calls if call[0]["content"].startswith("Ты сжимаешь")]
    assert summary_calls and "<file_operations>" in summary_calls[0][1]["content"]
    assert "f0.txt" in summary_calls[0][1]["content"]  # детерминированный список файловых операций
    messages = _messages(cfg, "s1")
    assert messages[0] == model.calls[0][0]  # стабильный префикс байт-в-байт
    rows = _rows(cfg, "compaction_summary")
    assert rows and rows[0]["folded"] > 0
    summary = [m for m in messages if m["content"].startswith("[СЖАТИЕ КОНТЕКСТА")]
    assert len(summary) == 1  # одна сводка-сообщение, номер — последний
    assert f"сводка {rows[-1]['summary']}]" in summary[0]["content"]
    assert "Прочитаны файлы f0-f5" in summary[0]["content"]
    assert "read f1.txt ×1 — заголовок проекта" in summary[0]["content"]
    assert any(m["content"].startswith("Задача: прочитай все файлы") for m in messages)  # исходная задача цела
    assert _rows(cfg, "compaction") == []  # fallback не понадобился
    assert model.calls[0][0] == model.calls[-1][0]  # системный префикс не менялся между вызовами


def test_second_compaction_chains_the_previous_summary(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"},
                  context={"max_chars": 2600, "keep_groups": 2, "compaction": "model", "summary_chain": 2})
    ws = _ws(cfg)
    for index in range(12):
        (ws / f"g{index}.txt").write_text(_filler(f"g{index}"), encoding="utf-8")
    state = {"reads": 0, "summaries": 0}

    def script(messages):
        if messages[0]["content"].startswith("Ты сжимаешь"):
            state["summaries"] += 1
            return json.dumps({"summary": f"СВОДКА-НОМЕР-{state['summaries']}", "next_steps": []}, ensure_ascii=False)
        if state["reads"] < 12:
            state["reads"] += 1
            return act("read", path=f"g{state['reads'] - 1}.txt")
        return act("finish", summary="готово")

    model = FakeModel(script)
    deps, _ = make_deps(model, FakeBridge())

    report = run_task(cfg, deps, "прочитай все файлы", "s1")

    assert report.stop_reason == "finish" and state["summaries"] >= 2
    messages = _messages(cfg, "s1")
    summary = next(m for m in messages if m["content"].startswith("[СЖАТИЕ КОНТЕКСТА"))
    number = _rows(cfg, "compaction_summary")[-1]["summary"]
    assert f"сводка {number}]" in summary["content"]
    assert f"СВОДКА-НОМЕР-{number}" in summary["content"]
    assert f"СВОДКА-НОМЕР-{number - 1}" in summary["content"]  # цепочка предыдущих сводок
    assert summary["content"].count("[СЖАТИЕ КОНТЕКСТА") == 1  # старая сводка заменяется, а не копится
    chain, ops = read_summary(summary["content"])
    assert [draft.number for draft in chain] == [number, number - 1] and ops


def test_unparsable_summary_falls_back_to_the_mechanical_path(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"},
                  context={"max_chars": 2600, "keep_groups": 2, "compaction": "model"})
    ws = _ws(cfg)
    for name in ("f0", "f1", "f2", "f3", "f4", "f5"):
        (ws / f"{name}.txt").write_text(_filler(name), encoding="utf-8")
    state = {"reads": 0}

    def script(messages):
        if messages[0]["content"].startswith("Ты сжимаешь"):
            return "это не JSON"  # сводка не разбирается — механический путь
        if state["reads"] < 6:
            state["reads"] += 1
            return act("read", path=f"f{state['reads'] - 1}.txt")
        return act("finish", summary="готово")

    model = FakeModel(script)
    deps, _ = make_deps(model, FakeBridge())

    report = run_task(cfg, deps, "прочитай все файлы", "s1")

    assert report.stop_reason == "finish"
    fallback = _rows(cfg, "compaction")
    assert fallback and fallback[0]["mode"] == "mechanical" and fallback[0]["fallback"] == "SummaryError"
    messages = _messages(cfg, "s1")
    assert not any(m["content"].startswith("[СЖАТИЕ КОНТЕКСТА") for m in messages)
    assert any("[Old tool result content cleared]" in m["content"] for m in messages)  # старый путь сработал


def test_mechanical_mode_keeps_instructions_task_and_owner_steer(tmp_path):
    cfg = _config(tmp_path, instructions={"user_dir": "off"},
                  context={"max_chars": 2200, "keep_groups": 2, "compaction": "mechanical"})
    ws = _ws(cfg)
    (ws / "AGENTS.md").write_text("КОРНЕВОЕ ПРАВИЛО: отступ 4", encoding="utf-8")
    for name in ("f0", "f1", "f2", "f3", "f4", "f5"):
        (ws / f"{name}.txt").write_text(_filler(name), encoding="utf-8")
    state = {"reads": 0, "fetched": False}

    class OneSteer:
        def fetch(self):
            if state["fetched"]:
                return ()
            state["fetched"] = True
            return (SteerItem("o1", "steer", "держи отступ четыре пробела"),)

        def applied(self, override_ids):
            return None

    def script(messages):
        if state["reads"] < 6:
            state["reads"] += 1
            return act("read", path=f"f{state['reads'] - 1}.txt")
        return act("finish", summary="готово")

    model = FakeModel(script)
    deps, _ = make_deps(model, FakeBridge(), steer=OneSteer())

    report = run_task(cfg, deps, "прочитай все файлы", "s1")

    assert report.stop_reason == "finish"
    messages = _messages(cfg, "s1")
    joined = "\n".join(m["content"] for m in messages)
    assert any(m["content"].startswith("Задача: прочитай все файлы") for m in messages)  # задача не затёрта
    assert "[УКАЗАНИЯ ВЛАДЕЛЬЦА]" in joined and "держи отступ четыре пробела" in joined  # указание владельца цело
    assert "КОРНЕВОЕ ПРАВИЛО" in joined and "[Old tool result content cleared]" in joined


# --- чистые функции: frontmatter, glob, упоминания, @-ссылки --------------------------------------------------
@pytest.mark.parametrize("text,paths,marker", [
    ('---\npaths:\n  - "src/**"\n---\nтело', ("src/**",), "тело"),
    ('---\npaths: ["**/*.ts", "docs"]\n---\nтело', ("**/*.ts", "docs"), "тело"),
    ('---\ndescription: Правила #42\n---\n# Заголовок\n\nтекст', None, "текст"),
    ("без frontmatter", None, "без frontmatter"),
])
def test_rule_frontmatter_valid_forms(text, paths, marker):
    meta, body = rule_frontmatter(text, source="x.md")
    assert meta.get("paths") == paths
    assert marker in body


@pytest.mark.parametrize("text", [
    '---\npaths: 5\n---\nтело',
    '---\npaths: []\n---\nтело',
    '---\npaths: ["../x"]\n---\nтело',
    '---\npaths: [a, b\n---\nтело',
    '---\npaths: "не закрыта\n---\nтело',
    '---\n- нет ключа\n---\nтело',
    '---\nключ: значение\n  вложенное: нет\n---\nтело',
    "---\nfrontmatter не закрыт",
])
def test_invalid_frontmatter_raises_instead_of_loading_raw(text):
    with pytest.raises(InstructionError):
        rule_frontmatter(text, source="x.md")


@pytest.mark.parametrize("pattern,path,expected", [
    ("**/*.ts", "a.ts", True),
    ("**/*.ts", "x/y/a.ts", True),
    ("**/*.ts", "a.tsx", False),
    ("src/**", "src/a.py", True),
    ("src/**", "src", False),
    ("*.py", "deep/x.py", True),          # шаблон без «/» — по имени файла
    ("docs", "docs/a.md", True),          # путь без спецсимволов — префикс
    ("docs", "docs", True),
    ("docs", "docsy/a", False),
    ("[a-c]?.md", "b1.md", True),
    ("src/*.js", "src/x/a.js", False),
])
def test_glob_matches(pattern, path, expected):
    assert glob_matches((pattern,), path) is expected


def test_path_mentions_and_reference_parsing():
    assert path_mentions("поправь src/app.py и tests/x_test.py. См. v1.2 и e.g.") == ("src/app.py", "tests/x_test.py", "e.g")
    assert path_mentions("письмо a@b.com и @property") == ()  # почта и декоратор без расширения — не путь
    assert path_mentions("декоратор @pytest.fixture") == ("pytest.fixture",)  # безвредно: только условные правила
    refs = find_refs("сделай @src/a.py, @docs/ и (@pkg/@sub), потом @README.md")
    assert [(r.target, r.is_dir) for r in refs] == [
        ("src/a.py", False), ("docs", True), ("pkg", True), ("README.md", False)]
    assert find_refs("без ссылок; a@b.com; https://x.com/@u") == ()  # почта и URL не ссылки


def test_expand_refs_unit_levels_and_statuses(tmp_path):
    from sqwidix.tools import LocalPort

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
    session = Session(tmp_path / "sessions", "s-unit").create()
    port = LocalPort(ws, session)
    expansion = expand_refs("взять @a.py и @missing/x.py", workspace=ws, read_file=port.read, session=session)
    assert expansion
    assert '<untrusted_content source="file:a.py">' in expansion.block
    assert "@missing/x.py" in expansion.block and "не найдены" in expansion.block
    assert expansion.journal["unresolved"] == ["@missing/x.py"]


# --- конфигурация --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("section", [
    {"enabled": "yes"},
    {"filenames": ["a/b.md"]},
    {"filenames": ["A.md", "A.md"]},
    {"fallback_names": ["AGENTS.md"]},
    {"override_name": "AGENTS.md"},
    {"rules_dir": "../x"},
    {"user_dir": 5},
    {"lazy": 1},
    {"unknown_key": 1},
])
def test_instructions_config_is_strict(section):
    with pytest.raises(ConfigError):
        parse({"instructions": section})


@pytest.mark.parametrize("section", [
    {"compaction": "tokens"},
    {"summary_chain": 0},
    {"summary_chain": 11},
    {"summary_chain": True},
])
def test_context_compaction_config_is_strict(section):
    with pytest.raises(ConfigError):
        parse({"context": section})


def test_instructions_can_be_disabled_entirely(tmp_path):
    cfg = _config(tmp_path, instructions={"enabled": False})
    ws = _ws(cfg)
    (ws / "AGENTS.md").write_text("ПРАВИЛО", encoding="utf-8")
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "задача", "s1")

    assert not any(INSTRUCTIONS_MARKER in m["content"] for m in model.calls[0])
    assert _rows(cfg, "instructions_loaded") == []


# --- S135-15: разбор истории (чистая часть) -------------------------------------------------------------------
def _history() -> list[dict]:
    messages = [
        {"role": "system", "content": "SYSTEM"},
        {"role": "user", "content": '<untrusted_content source="skills-index">индекс</untrusted_content>'},
        {"role": "user", "content": "[@-ССЫЛКИ: a]\nблок"},
        {"role": "user", "content": "Задача: сделать"},
        {"role": "user", "content": "[УКАЗАНИЯ ВЛАДЕЛЬЦА]\n- держи стиль"},
        {"role": "assistant", "content": act("read", path="a.py")},
        {"role": "user", "content": "содержимое a"},
        {"role": "assistant", "content": act("write", path="b.py", content="x")},
        {"role": "user", "content": "записано 1 символов в b.py"},
        {"role": "assistant", "content": act("read", path="c.py")},
        {"role": "user", "content": "содержимое c"},
        {"role": "assistant", "content": act("finish", summary="ok")},
        {"role": "user", "content": "итог"},
    ]
    return messages


def test_split_history_keeps_prefix_task_and_steers_out_of_the_fold():
    protected = lambda m: m.get("role") == "user" and m["content"].startswith(("[УКАЗАНИЯ ВЛАДЕЛЬЦА", INSTRUCTIONS_MARKER))
    is_refs = lambda m: m.get("role") == "user" and m["content"].startswith(REFS_MARKER)
    split = split_history(_history(), keep_groups=2, is_protected=protected, is_refs_block=is_refs)
    assert [m["content"][:12] for m in split.prefix] == ["SYSTEM", "<untrusted_c", "Задача: сдел"]
    assert split.task_kept
    assert [m["content"] for m in split.keep] == ["[УКАЗАНИЯ ВЛАДЕЛЬЦА]\n- держи стиль"]  # дословно
    assert split.fold[0]["content"].startswith(REFS_MARKER)  # @-ссылки сворачиваются, а не копятся в префиксе
    assert not any(m["content"].startswith("[УКАЗАНИЯ ВЛАДЕЛЬЦА") for m in split.fold)
    assert split.fold[1]["role"] == "assistant" and split.tail[0]["role"] == "assistant"
    assert split.tail[-1]["content"] == "итог"


def test_split_history_returns_none_when_nothing_to_fold():
    protected = lambda m: False
    is_refs = lambda m: False
    assert split_history(_history()[:4], keep_groups=5, is_protected=protected, is_refs_block=is_refs) is None


def test_agentic_compact_none_without_history(tmp_path):
    result = agentic_compact([{"role": "system", "content": "S"}, {"role": "user", "content": "Задача: x"}],
                             lambda messages: pytest.fail("не должно вызывать модель"),
                             keep_groups=5, chain_length=3, is_protected=lambda m: False,
                             is_refs_block=lambda m: False, parse_action=parse_action)
    assert result is None


def test_parse_summary_rejects_guesses():
    for bad in ("", "не json", '{"summary": ""}', "[]", '{"summary": "a", "file_ops": 5}'):
        with pytest.raises(SummaryError):
            parse_summary(bad, number=1, folded=1, known_paths=())
    draft = parse_summary('{"action":"finish","params":{"summary":"ок"}}', number=1, folded=1, known_paths=())
    assert draft.text == "ок"  # ответ формой action/params тоже принимается
