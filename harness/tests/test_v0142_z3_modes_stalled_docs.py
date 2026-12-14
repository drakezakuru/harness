"""Tests for Wave 2 Zone Z3-MODES-STALLED-DOCS (Sqwidix 0.1.4.2):
- H08-S02-07: Plan -> Build structured handover block without duplicating plan-N.md
- H08-S08-02: Deterministic two-tier worker idle classifier in progress_heartbeat + web_stream
- H08-S08-04: Lazy project documentation index (`docs/harness/index.md`) with (mtime_ns, size) stat cache
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from harness_remote.web_stream import (
    IDLE_STALLED_SECONDS as WS_IDLE_STALLED_SECONDS,
    IDLE_WARN_SECONDS as WS_IDLE_WARN_SECONDS,
    WebStreamBroker,
    format_sse_event,
)
from sqwidix.context_refs import (
    DOC_INDEX_PATH as CTX_DOC_INDEX_PATH,
    DocIndexCache as CtxDocIndexCache,
    LazyDocLoader as CtxLazyDocLoader,
    parse_doc_index as ctx_parse_doc_index,
)
from sqwidix.instructions import (
    DOC_INDEX_PATH,
    DocIndexCache,
    DocIndexEntry,
    InstructionError,
    LazyDocLoader,
    doc_trigger_matches,
    parse_doc_index,
)
from sqwidix.modes import (
    PHASE_BUILD,
    PHASE_PLAN,
    PlanHandover,
    PlanModeError,
    build_plan_to_build_handover,
    format_handover_block,
    write_plan_artifact,
)
from sqwidix.progress_heartbeat import (
    IDLE_STALLED_SECONDS,
    IDLE_WARN_SECONDS,
    IdleStatus,
    WorkerIdleClassifier,
)


class FakeClock:
    def __init__(self, value: float = 0.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


# =============================================================================
# H08-S02-07: Plan -> Build structured handover block
# =============================================================================


def test_plan_to_build_handover_has_three_sections_and_does_not_duplicate_plan_text(tmp_path: Path) -> None:
    raw_plan_body = (
        "UNIQUE_RAW_PLAN_MARKER_99182\n"
        "Step 1: Inspect the entire database layer and rewrite every query.\n"
        "Step 2: Run full integration suite.\n"
    )
    artifact = write_plan_artifact(
        tmp_path / "session",
        {
            "plan": raw_plan_body,
            "summary": "Refactor session storage to atomic writes",
            "files_planned": ["src/storage.py", "tests/test_storage.py"],
            "risks": ["Concurrent writers during migration"],
            "checks": ["pytest -q tests/test_storage.py"],
        },
    )

    handover = build_plan_to_build_handover(
        artifact,
        discoveries=[
            "Existing writer uses non-atomic open('w') in storage.py",
            "Checkpoint loader already tolerates missing optional keys",
        ],
        relevant_files=["src/storage.py", "src/atomic_write.py"],
        implementation_notes=["Keep backward compatibility with v1 checkpoints"],
    )

    assert isinstance(handover, PlanHandover)
    assert handover.from_phase == PHASE_PLAN
    assert handover.to_phase == PHASE_BUILD
    assert handover.plan_id == artifact.plan_id
    assert handover.plan_path == "plan/plan-1.md"
    assert handover.relevant_files == ("src/storage.py", "tests/test_storage.py", "src/atomic_write.py")

    block = format_handover_block(handover)
    assert block == handover.format_block()
    assert "## Plan-to-Build Handover" in block
    assert f"{artifact.plan_id} (plan/plan-1.md)" in block
    assert "### Discoveries" in block
    assert "### Relevant Files" in block
    assert "### Implementation Notes" in block
    assert "Existing writer uses non-atomic open('w') in storage.py" in block
    assert "- src/atomic_write.py" in block
    assert "Keep backward compatibility with v1 checkpoints" in block
    assert "Risk: Concurrent writers during migration" in block
    assert "Check: pytest -q tests/test_storage.py" in block

    # Critical requirement: raw plan-N.md body must NOT be duplicated.
    assert "UNIQUE_RAW_PLAN_MARKER_99182" not in block
    assert raw_plan_body.strip() not in block


def test_plan_to_build_handover_accepts_checkpoint_mapping_and_sanitizes_inputs(tmp_path: Path) -> None:
    artifact = write_plan_artifact(
        tmp_path / "session",
        {
            "plan": "RAW_BODY_DO_NOT_COPY_XYZ",
            "summary": "Add idle classifier",
            "files_planned": ["src/heartbeat.py"],
        },
    )
    payload = artifact.checkpoint_payload()
    secret = "sk-" + "Z" * 32

    handover = build_plan_to_build_handover(
        payload,
        discoveries=[f"Found key {secret} in test fixture"],
        relevant_files=["../escape.py", "/etc/passwd", "src/web_stream.py"],
        implementation_notes=["Keep default thresholds 120s/600s"],
    )

    block = format_handover_block(handover)
    assert secret not in block
    assert "../escape.py" not in block
    assert "/etc/passwd" not in block
    assert "src/heartbeat.py" in handover.relevant_files
    assert "src/web_stream.py" in handover.relevant_files
    assert "RAW_BODY_DO_NOT_COPY_XYZ" not in block

    as_dict = handover.to_dict()
    assert as_dict["from_phase"] == "plan"
    assert as_dict["to_phase"] == "build"
    assert as_dict["plan_id"] == artifact.plan_id


def test_plan_to_build_handover_rejects_non_plan_to_build_transitions() -> None:
    with pytest.raises(PlanModeError):
        build_plan_to_build_handover(None, from_phase=PHASE_BUILD, to_phase=PHASE_PLAN)
    with pytest.raises(PlanModeError):
        build_plan_to_build_handover(None, from_phase=PHASE_BUILD, to_phase=PHASE_BUILD)
    with pytest.raises(PlanModeError):
        build_plan_to_build_handover(None, from_phase=PHASE_PLAN, to_phase=PHASE_PLAN)

    # Empty handover without artifact still produces all 3 sections cleanly.
    empty = build_plan_to_build_handover(None)
    block = format_handover_block(empty)
    assert block.count("- (none)") == 3


# =============================================================================
# H08-S08-02: Deterministic two-tier worker idle classifier + web_stream wiring
# =============================================================================


def test_worker_idle_classifier_two_tier_thresholds_and_sticky_stalled() -> None:
    assert IDLE_WARN_SECONDS == 120.0
    assert IDLE_STALLED_SECONDS == 600.0
    assert WS_IDLE_WARN_SECONDS == 120.0
    assert WS_IDLE_STALLED_SECONDS == 600.0

    clock = FakeClock(1000.0)
    clf = WorkerIdleClassifier(clock=clock)

    # < 120s -> active
    s0 = clf.classify()
    assert isinstance(s0, IdleStatus)
    assert s0.state == "active"
    assert s0.idle_seconds == 0.0
    assert s0.sticky_stalled is False

    clock.value = 1119.9
    s1 = clf.classify()
    assert s1.state == "active"
    assert s1.sticky_stalled is False

    # >= 120s and < 600s -> warning
    clock.value = 1120.0
    s2 = clf.classify()
    assert s2.state == "warning"
    assert s2.idle_seconds == pytest.approx(120.0)
    assert s2.sticky_stalled is False

    clock.value = 1599.9
    s3 = clf.classify()
    assert s3.state == "warning"
    assert s3.sticky_stalled is False

    # >= 600s -> sticky stalled
    clock.value = 1600.0
    s4 = clf.classify()
    assert s4.state == "stalled"
    assert s4.idle_seconds == pytest.approx(600.0)
    assert s4.sticky_stalled is True
    assert s4.stalled_since == 1600.0
    assert clf.is_stalled is True

    # Sticky stalled cannot be cleared without record_progress()
    clock.value = 1050.0
    s5 = clf.classify()
    assert s5.state == "stalled"
    assert s5.sticky_stalled is True
    assert clf.is_stalled is True

    # Cleared ONLY when record_progress() is called
    clock.value = 1650.0
    rec = clf.record_progress()
    assert rec.state == "active"
    assert rec.idle_seconds == 0.0
    assert rec.sticky_stalled is False
    assert rec.stalled_since is None
    assert rec.progress_events == 1
    assert clf.is_stalled is False

    clock.value = 1700.0
    assert clf.classify().state == "active"


@pytest.mark.parametrize(
    ("warn", "stalled"),
    [
        (0.0, 600.0),
        (-10.0, 600.0),
        (600.0, 600.0),
        (700.0, 600.0),
        (True, 600.0),
        (float("nan"), 600.0),
        (120.0, float("inf")),
    ],
)
def test_worker_idle_classifier_rejects_invalid_thresholds(warn: float, stalled: float) -> None:
    with pytest.raises(ValueError):
        WorkerIdleClassifier(warn_seconds=warn, stalled_seconds=stalled)


def test_web_stream_broker_wires_idle_status_and_events() -> None:
    clock = FakeClock(0.0)
    broker = WebStreamBroker(idle_clock=clock)

    assert broker.idle_status().state == "active"
    snap0 = broker.idle_snapshot()
    assert snap0["state"] == "active"
    assert snap0["sticky_stalled"] is False

    # No transition -> no event emitted
    st, ev = broker.check_idle()
    assert st.state == "active"
    assert ev is None

    # Advance to warning tier (120s)
    clock.value = 120.0
    st_warn, ev_warn = broker.check_idle()
    assert st_warn.state == "warning"
    assert ev_warn is not None
    assert ev_warn.kind == "status.idle"
    assert ev_warn.surface == "status"
    assert ev_warn.data["state"] == "warning"
    assert b"event: status.idle\n" in format_sse_event(ev_warn)

    # Repeated check in same tier does not spam events
    clock.value = 300.0
    st_warn2, ev_warn2 = broker.check_idle()
    assert st_warn2.state == "warning"
    assert ev_warn2 is None

    # Advance to stalled tier (600s)
    clock.value = 600.0
    st_stall, ev_stall = broker.check_idle()
    assert st_stall.state == "stalled"
    assert st_stall.sticky_stalled is True
    assert ev_stall is not None
    assert ev_stall.kind == "status.idle"
    assert ev_stall.data["state"] == "stalled"
    assert ev_stall.data["sticky_stalled"] is True

    # Publishing status.idle itself must NOT clear sticky stalled
    broker.publish_status({"note": "keepalive"}, kind="status.idle")
    assert broker.idle_status().state == "stalled"
    assert broker.idle_classifier.is_stalled is True

    # Real progress event clears sticky stalled and next check_idle emits active recovery
    clock.value = 640.0
    broker.publish_status({"step": 5})
    assert broker.idle_status().state == "active"
    assert broker.idle_classifier.is_stalled is False

    st_rec, ev_rec = broker.check_idle()
    assert st_rec.state == "active"
    assert ev_rec is not None
    assert ev_rec.kind == "status.idle"
    assert ev_rec.data["state"] == "active"
    assert ev_rec.data["sticky_stalled"] is False


# =============================================================================
# H08-S08-04: Lazy project documentation index + (mtime_ns, size) stat cache
# =============================================================================


def test_parse_doc_index_supports_russian_and_english_tables_and_rejects_escapes() -> None:
    assert DOC_INDEX_PATH == "docs/harness/index.md"
    assert CTX_DOC_INDEX_PATH == DOC_INDEX_PATH
    assert CtxDocIndexCache is DocIndexCache
    assert CtxLazyDocLoader is LazyDocLoader
    assert ctx_parse_doc_index is parse_doc_index

    md_ru = """
# Индекс документации

| Файл | Назначение | Триггер загрузки |
| :--- | --- | ---: |
| `docs/harness/security.md` | Правила безопасности | security, `harness/src/**/safety.py` |
| [web](docs/harness/web.md) | Протокол web_stream | web_stream, `harness-remote/**` |
| `../escape.md` | Невалидный путь | always |
| `/etc/passwd` | Абсолютный путь | always |
"""
    entries = parse_doc_index(md_ru)
    assert len(entries) == 2
    assert entries[0] == DocIndexEntry(
        file="docs/harness/security.md",
        purpose="Правила безопасности",
        trigger="security, `harness/src/**/safety.py`",
        patterns=("security", "harness/src/**/safety.py"),
    )
    assert entries[1].file == "docs/harness/web.md"
    assert entries[1].patterns == ("web_stream", "harness-remote/**")

    md_en = """
| Trigger | Purpose | File |
| --- | --- | --- |
| `migrations/**`, alembic | DB schema rules | `docs/harness/db.md` |
"""
    en_entries = parse_doc_index(md_en)
    assert len(en_entries) == 1
    assert en_entries[0].file == "docs/harness/db.md"
    assert en_entries[0].purpose == "DB schema rules"
    assert en_entries[0].patterns == ("migrations/**", "alembic")


def test_lazy_doc_loader_loads_only_matching_triggers_and_caches_by_stat(tmp_path: Path) -> None:
    docs_dir = tmp_path / "docs" / "harness"
    docs_dir.mkdir(parents=True)
    index_file = docs_dir / "index.md"
    sec_file = docs_dir / "security.md"
    web_file = docs_dir / "web.md"
    db_file = docs_dir / "db.md"

    index_file.write_text(
        "| файл | назначение | триггер загрузки |\n"
        "| --- | --- | --- |\n"
        "| docs/harness/security.md | Security rules | security, src/auth/** |\n"
        "| docs/harness/web.md | Web stream rules | web_stream, harness-remote/*.py |\n"
        "| docs/harness/db.md | DB migrations | migrations/*.sql |\n",
        encoding="utf-8",
    )
    sec_file.write_text("Always validate tokens.\n", encoding="utf-8")
    web_file.write_text("Keep SSE cursor monotonic.\n", encoding="utf-8")
    db_file.write_text("Never drop columns in-place.\n", encoding="utf-8")

    read_log: list[str] = []

    def counting_reader(ws: Path, rel: str) -> bytes:
        read_log.append(rel)
        return (ws / rel).read_bytes()

    loader = LazyDocLoader(tmp_path, reader=counting_reader)

    # 1. Task matching nothing -> only index.md is read, 0 domain docs loaded
    none_loaded = loader.load_for_context(task="fix typo in README", paths=["README.md"])
    assert none_loaded == ()
    assert read_log == ["docs/harness/index.md"]

    # 2. Task matching security via keyword -> ONLY security.md is read; index.md served from cache
    sec_loaded = loader.load_for_context(task="audit security checks")
    assert len(sec_loaded) == 1
    assert sec_loaded[0].entry.file == "docs/harness/security.md"
    assert sec_loaded[0].from_cache is False
    assert "Always validate tokens." in sec_loaded[0].text
    assert read_log == ["docs/harness/index.md", "docs/harness/security.md"]

    # 3. Repeated call with unchanged files -> served from (mtime_ns, size) stat cache, 0 new reads
    sec_again = loader.load_for_context(paths=["src/auth/login.py"])
    assert len(sec_again) == 1
    assert sec_again[0].from_cache is True
    assert read_log == ["docs/harness/index.md", "docs/harness/security.md"]
    assert loader.cache.hits >= 2
    assert loader.cache.invalidations == 0

    # 4. Modify security.md on disk -> cache invalidates and reloads automatically
    sec_file.write_text("Always validate tokens and rotate keys.\n", encoding="utf-8")
    st = sec_file.stat()
    os.utime(sec_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    sec_reloaded = loader.load_for_context(task="security review")
    assert len(sec_reloaded) == 1
    assert sec_reloaded[0].from_cache is False
    assert "rotate keys" in sec_reloaded[0].text
    assert loader.cache.invalidations == 1
    assert read_log == [
        "docs/harness/index.md",
        "docs/harness/security.md",
        "docs/harness/security.md",
    ]
    # Unmatched files (web.md, db.md) were NEVER read from disk
    assert "docs/harness/web.md" not in read_log
    assert "docs/harness/db.md" not in read_log

    # 5. Glob match loads db.md lazily and renders inside <untrusted_content>
    rendered = loader.render_for_context(paths=["migrations/001_init.sql"])
    assert "<untrusted_content" in rendered
    assert "Never drop columns in-place." in rendered
    assert "docs/harness/db.md" in read_log
    assert "docs/harness/web.md" not in read_log


def test_lazy_doc_loader_reloads_when_index_changes_and_blocks_symlinks_and_secrets(tmp_path: Path) -> None:
    docs_dir = tmp_path / "docs" / "harness"
    docs_dir.mkdir(parents=True)
    index_file = docs_dir / "index.md"
    a_file = docs_dir / "a.md"
    b_file = docs_dir / "b.md"
    secret = "sk-" + "Q" * 32
    a_file.write_text(f"Rule A with leaked {secret}\n", encoding="utf-8")
    b_file.write_text("Rule B content\n", encoding="utf-8")

    # Symlink target
    outside = tmp_path / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    sym = docs_dir / "sym.md"
    sym.symlink_to(outside)

    index_file.write_text(
        "| file | purpose | trigger |\n"
        "| --- | --- | --- |\n"
        "| docs/harness/a.md | Rule A | alpha |\n"
        "| docs/harness/sym.md | Symlink | symtrig |\n",
        encoding="utf-8",
    )

    loader = LazyDocLoader(tmp_path)
    loaded_a = loader.load_for_context(task="alpha task")
    assert len(loaded_a) == 1
    assert secret not in loaded_a[0].text

    # Symlink is refused fail-closed and recorded in last_failures
    loaded_sym = loader.load_for_context(task="symtrig task")
    assert loaded_sym == ()
    assert len(loader.last_failures) == 1
    assert "symlink" in loader.last_failures[0].error

    # Update index.md to add b.md
    index_file.write_text(
        "| file | purpose | trigger |\n"
        "| --- | --- | --- |\n"
        "| docs/harness/a.md | Rule A | alpha |\n"
        "| docs/harness/b.md | Rule B | beta |\n",
        encoding="utf-8",
    )
    st = index_file.stat()
    os.utime(index_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    loaded_b = loader.load_for_context(task="beta task")
    assert len(loaded_b) == 1
    assert loaded_b[0].entry.file == "docs/harness/b.md"
    assert "Rule B content" in loaded_b[0].text

    # Secret path rejected by DocIndexCache
    (tmp_path / ".env").write_text("API_KEY=123\n", encoding="utf-8")
    with pytest.raises(InstructionError):
        loader.cache.read_cached(tmp_path, ".env")
