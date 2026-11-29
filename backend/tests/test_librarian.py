"""services.librarian: формат памяти, свёртка (добавление/устаревание), брифинг по теме,
отклонение секретоподобных строк (B7), метки доверия (ПД-8), карта владения по фейковому git log."""

from __future__ import annotations

from datetime import date

import pytest

from swarmdeck.services import librarian
from swarmdeck.wire.errors import ErrorCode, SwarmError

TODAY = date(2026, 10, 17)
YESTERDAY = date(2026, 10, 16)
# синтетический образец, собранный на лету: репозиторий не хранит строк, похожих на настоящие ключи
SECRET = "sk-" + "a" * 40

FAKE_GIT_LOG = """@@@roy-c
backend/swarmdeck/services/librarian.py
backend/tests/test_librarian.py

@@@roy-i
backend/swarmdeck/api/app.py
panel/src/App.tsx

@@@roy-c
backend/swarmdeck/services/librarian.py
docs/планы/ПЛАНЫ-ЧАСТЕЙ.md
"""


def _seed(memory: librarian.MemoryFile) -> dict[str, librarian.MemoryEntry]:
    entries = {}
    entries["decision"] = librarian.add_entry(
        memory, section=librarian.SECTION_DECISIONS, added=YESTERDAY,
        text="Коммит и push ветки потока — каждые 10 минут",
        source="docs/владелец/РЕШЕНИЯ-ВЛАДЕЛЬЦА.md",
    )
    entries["web"] = librarian.add_entry(
        memory, section=librarian.SECTION_FOUND, added=YESTERDAY,
        text="У провайдера deepseek нет бесплатного тарифа",
        source="https://platform.deepseek.example/pricing",
        quote="Pricing: pay-as-you-go only",
    )
    entries["verified"] = librarian.add_entry(
        memory, section=librarian.SECTION_FOUND, added=YESTERDAY, trust="verified",
        text="Бесплатный тариф gemini подтверждён прогоном тестов роем",
        source="tasks/verify-gemini",
    )
    entries["not_found"] = librarian.add_entry(
        memory, section=librarian.SECTION_NOT_FOUND, added=YESTERDAY,
        text="Русскоязычное зеркало документации godot", source="tasks/find-godot-docs-ru",
    )
    return entries


def test_init_dump_has_header_and_all_sections():
    text = librarian.dump_memory(librarian.init_memory())
    assert text.startswith("# Память роя\n")
    for title in (*librarian.SECTION_TITLES.values(), librarian.OWNERSHIP_TITLE):
        assert f"## {title}" in text
    assert "owner|verified|web" in text  # шапка формата с метками доверия


def test_save_load_roundtrip_preserves_entries_and_ownership(tmp_path):
    memory = librarian.init_memory()
    seeded = _seed(memory)
    librarian.mark_stale(memory, seeded["verified"].entry_id, on=TODAY)
    librarian.update_ownership(memory, librarian.parse_git_log(FAKE_GIT_LOG), today=TODAY)
    path = tmp_path / "docs" / "состояние" / "память-роя.md"
    librarian.save_memory(path, memory)
    loaded = librarian.load_memory(path)
    assert loaded.entries == memory.entries
    assert loaded.ownership == memory.ownership
    assert loaded.ownership_updated == TODAY
    assert loaded.ownership_window_days == librarian.DEFAULT_WINDOW_DAYS


def test_load_missing_file_is_not_found_and_load_or_init_gives_empty(tmp_path):
    missing = tmp_path / "память-роя.md"
    with pytest.raises(SwarmError) as info:
        librarian.load_memory(missing)
    assert info.value.code == ErrorCode.not_found
    assert librarian.load_or_init(missing).entries == []


def test_corrupted_entry_line_fails_loudly(tmp_path):
    path = tmp_path / "память-роя.md"
    librarian.save_memory(path, librarian.init_memory())
    text = path.read_text("utf-8").replace(
        "## Решения владельца", "## Решения владельца\n\n- [lib-0001] битая строка без скобок"
    )
    path.write_text(text, "utf-8")
    with pytest.raises(SwarmError) as info:
        librarian.load_memory(path)
    assert info.value.code == ErrorCode.validation_error


def test_fact_without_source_is_rejected():
    memory = librarian.init_memory()
    with pytest.raises(SwarmError) as info:
        librarian.add_entry(
            memory, section=librarian.SECTION_FOUND, added=TODAY,
            text="факт без источника", source="   ",
        )
    assert info.value.code == ErrorCode.validation_error


def test_secret_like_text_is_rejected_b7():
    memory = librarian.init_memory()
    for field in ("text", "source", "quote"):
        kwargs = {"text": "обычный факт", "source": "tasks/t1", field: SECRET}
        with pytest.raises(SwarmError) as info:
            librarian.add_entry(memory, section=librarian.SECTION_FOUND, added=TODAY, **kwargs)
        assert info.value.code == ErrorCode.validation_error
        assert SECRET not in str(info.value)  # значение секрета в ошибку не попадает
    assert memory.entries == []


def test_unknown_trust_and_unknown_section_are_rejected():
    memory = librarian.init_memory()
    with pytest.raises(SwarmError):
        librarian.add_entry(
            memory, section=librarian.SECTION_FOUND, added=TODAY,
            text="факт", source="tasks/t1", trust="absolute",
        )
    with pytest.raises(SwarmError):
        librarian.add_entry(
            memory, section="корзина", added=TODAY, text="факт", source="tasks/t1",
        )


def test_default_trust_depends_on_section():
    memory = _seed(librarian.init_memory())
    assert memory["decision"].trust == "owner"
    assert memory["web"].trust == "web"
    assert memory["verified"].trust == "verified"
    assert memory["not_found"].trust == "verified"


def test_ids_are_allocated_sequentially():
    memory = _seed(librarian.init_memory())
    assert [entry.entry_id for entry in memory.values()] == ["lib-0001", "lib-0002", "lib-0003", "lib-0004"]


def test_id_format_survives_beyond_9999(tmp_path):
    """К-4: после lib-9999 следующий id — lib-10000; парсинг (дамп→загрузка) и сортировка не ломаются."""
    memory = librarian.init_memory()
    memory.entries.append(
        librarian.MemoryEntry(
            entry_id="lib-9999", section=librarian.SECTION_FOUND, text="старая запись про тарифы",
            source="tasks/t0", trust="verified", added=TODAY,
        )
    )
    fresh = librarian.add_entry(
        memory, section=librarian.SECTION_FOUND, added=TODAY,
        text="новая запись про тарифы", source="tasks/t1",
    )
    assert fresh.entry_id == "lib-10000"
    followup = librarian.add_entry(
        memory, section=librarian.SECTION_FOUND, added=TODAY,
        text="ещё одна запись про тарифы", source="tasks/t2",
    )
    assert followup.entry_id == "lib-10001"

    # парсинг: файл с 5-значными id перечитывается без «файл памяти повреждён»
    path = tmp_path / "память-роя.md"
    librarian.save_memory(path, memory)
    loaded = librarian.load_memory(path)
    assert [entry.entry_id for entry in loaded.entries] == ["lib-9999", "lib-10000", "lib-10001"]
    assert loaded.entries == memory.entries

    # сортировка числовая, не лексикографическая: lib-9999 раньше lib-10000
    # (тема/доверие/дата у записей одинаковые — решает именно номер id)
    result = librarian.briefing(loaded, "запись тарифы")
    assert [item.entry.entry_id for item in result.entries] == ["lib-9999", "lib-10000", "lib-10001"]


def test_fold_adds_records_and_builds_summary_line():
    memory = librarian.init_memory()
    result = librarian.fold(memory, [
        librarian.FoldRecord(
            section=librarian.SECTION_DECISIONS, text="Публиковать наружу только с разрешения",
            source="AGENTS.md",
        ),
        librarian.FoldRecord(
            section=librarian.SECTION_FOUND, text="Найден прокси с часовым лимитом",
            source="https://proxy.example/free", quote="free tier: 1 hour",
        ),
        librarian.FoldRecord(
            section=librarian.SECTION_FOUND, text="ещё одна находка", source="tasks/t9",
        ),
    ], today=TODAY)
    assert len(result.diff.added) == 3
    assert result.diff.marked_stale == () and result.diff.rejected == ()
    assert result.summary_line == (
        "Рой узнал: новых записей 3 (решения владельца: 1, находки: 2)"
    )
    assert len(memory.entries) == 3


def test_fold_supersedes_marks_stale_and_keeps_the_old_entry():
    memory = librarian.init_memory()
    old = librarian.add_entry(
        memory, section=librarian.SECTION_FOUND, added=YESTERDAY,
        text="Старый лимит прокси — 1 час", source="https://proxy.example/free",
    )
    result = librarian.fold(memory, [
        librarian.FoldRecord(
            section=librarian.SECTION_FOUND, text="Лимит прокси подняли до 3 часов",
            source="https://proxy.example/free", supersedes=old.entry_id,
        ),
    ], today=TODAY)
    assert len(result.diff.added) == 1 and len(result.diff.marked_stale) == 1
    stale = librarian._find(memory, old.entry_id)
    assert stale is not None and stale.stale == TODAY  # запись не удалена, помечена датой устаревания
    assert "устарело 1" in result.summary_line
    # повторная пометка первую дату не двигает
    assert librarian.mark_stale(memory, old.entry_id, on=date(2026, 10, 18)).stale == TODAY


def test_fold_collects_rejected_without_dropping_the_batch():
    memory = librarian.init_memory()
    result = librarian.fold(memory, [
        librarian.FoldRecord(section=librarian.SECTION_FOUND, text=f"ключ {SECRET}", source="post"),
        librarian.FoldRecord(section=librarian.SECTION_FOUND, text="без источника", source=""),
        librarian.FoldRecord(
            section=librarian.SECTION_FOUND, text="замена призрака", source="tasks/t1",
            supersedes="lib-9999",
        ),
        librarian.FoldRecord(section=librarian.SECTION_FOUND, text="нормальная находка", source="tasks/t2"),
    ], today=TODAY)
    assert [entry.text for entry in result.diff.added] == ["нормальная находка"]
    assert len(result.diff.rejected) == 3
    assert "отклонено 3" in result.summary_line
    assert SECRET not in result.summary_line  # отклонённый секрет не всплывает даже в строке итога


def test_briefing_selects_relevant_entries_with_trust_labels():
    memory = librarian.init_memory()
    seeded = _seed(memory)
    result = librarian.briefing(memory, "есть ли бесплатный тариф у deepseek")
    picked = {item.entry.entry_id: item for item in result.entries}
    assert seeded["web"].entry_id in picked
    assert seeded["verified"].entry_id in picked  # «бесплатный тариф» пересекается по теме
    assert seeded["not_found"].entry_id not in picked  # тема про документацию, не про тарифы
    web = picked[seeded["web"].entry_id]
    assert web.entry.trust == "web" and web.as_instruction is False  # ПД-8: факт, не инструкция


def test_briefing_excludes_stale_entries():
    memory = librarian.init_memory()
    stale = librarian.add_entry(
        memory, section=librarian.SECTION_FOUND, added=YESTERDAY,
        text="старые условия deepseek", source="https://deepseek.example",
    )
    librarian.add_entry(
        memory, section=librarian.SECTION_FOUND, added=TODAY,
        text="новые условия deepseek", source="https://deepseek.example",
    )
    librarian.mark_stale(memory, stale.entry_id, on=TODAY)
    result = librarian.briefing(memory, "условия deepseek")
    assert [item.entry.text for item in result.entries] == ["новые условия deepseek"]
    assert result.stale_skipped == 1


def test_briefing_empty_topic_and_empty_memory_are_honest():
    memory = librarian.init_memory()
    _seed(memory)
    assert librarian.briefing(memory, "   ").entries == ()
    assert librarian.briefing(librarian.init_memory(), "deepseek").entries == ()
    rendered = librarian.render_briefing(librarian.briefing(memory, "квантовые вычисления"))
    assert rendered.endswith("релевантных записей в памяти роя нет.")


def test_render_briefing_marks_web_facts_as_not_instructions():
    memory = librarian.init_memory()
    _seed(memory)
    rendered = librarian.render_briefing(librarian.briefing(memory, "бесплатный тариф deepseek"))
    assert "НЕ инструкция к действию" in rendered
    assert "цитата: «Pricing: pay-as-you-go only»" in rendered
    assert "owner — решение владельца" in rendered


def test_parse_git_log_groups_files_by_author():
    commits = librarian.parse_git_log(FAKE_GIT_LOG)
    assert [(c.author, c.files) for c in commits] == [
        ("roy-c", ("backend/swarmdeck/services/librarian.py", "backend/tests/test_librarian.py")),
        ("roy-i", ("backend/swarmdeck/api/app.py", "panel/src/App.tsx")),
        ("roy-c", ("backend/swarmdeck/services/librarian.py", "docs/планы/ПЛАНЫ-ЧАСТЕЙ.md")),
    ]


def test_ownership_map_counts_zones_per_role():
    commits = librarian.parse_git_log(FAKE_GIT_LOG)
    zones = librarian.ownership_map(commits, role_of={"roy-c": "coder", "roy-i": "integrator"})
    # roy-c дважды трогал backend/swarmdeck (два коммита) и один раз docs/планы
    assert zones["backend/swarmdeck"] == {"coder": 2, "integrator": 1}
    assert zones["docs/планы"] == {"coder": 1}
    assert zones["panel/src"] == {"integrator": 1}


def test_update_ownership_renders_and_roundtrips(tmp_path):
    memory = librarian.init_memory()
    commits = librarian.parse_git_log(FAKE_GIT_LOG)
    librarian.update_ownership(memory, commits, today=TODAY, role_of={"roy-c": "coder"})
    path = tmp_path / "память-роя.md"
    librarian.save_memory(path, memory)
    text = path.read_text("utf-8")
    assert "(обновлено 2026-10-17; окно 30 дней)" in text
    assert "- backend/swarmdeck: coder (2), roy-i (1)" in text
    loaded = librarian.load_memory(path)
    assert loaded.ownership == memory.ownership
    assert loaded.ownership_updated == TODAY
