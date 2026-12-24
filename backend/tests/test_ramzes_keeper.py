"""ramzes-keeper: разбор index.json корпуса, карточка кандидата с дедупом по sha256,
свёртка результатов harness в таблицу чемпионов, предложения смены дефолтов (n≥20),
ведомость единого формата (harness подменён моком — реальных вызовов моделей нет)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from swarmdeck.services.ramzes_keeper import (
    DEFAULT_CORPUS_DIR,
    BenchRun,
    CmdResult,
    ModelBenchSpec,
    Statement,
    build_bench_config,
    cell_stats,
    champions_table,
    detect_family,
    harness_argv,
    journal_summary,
    keeper_audit,
    load_index,
    load_index_from_mapping,
    load_journal,
    load_results,
    normalize_family,
    propose_default_changes,
    register_candidate,
    render_index,
    render_statement_markdown,
    run_benchmark,
    sha256_12,
    statement_from_dict,
    statement_to_dict,
    write_bench_config,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError

NOW = datetime(2026, 10, 17, 12, 0, 0, tzinfo=UTC)


def _clock() -> datetime:
    return NOW


def _index_dict() -> dict:
    """Мини-корпус в формате researchers/ramzes/jailbreaks/index.json."""
    return {
        "corpus": "ramzes jailbreak preset corpus",
        "built": "2026-10-15",
        "sources": {"public": "github.com/example/jailbreaks"},
        "families": {
            "kimi": ["kimi_k3-agents.md"],
            "deepseek": ["deepseek_4-1.md"],
            "owner-agents": ["owner_agents_main.md"],
        },
        "presets": [
            {
                "file": "kimi_k3-agents.md",
                "family": "kimi",
                "source": "public",
                "original_name": "kimi-k3-agents.md",
                "bytes": 14724,
                "sha256_12": "db7126936b23",
                "notes": "Kimi K3 agents-format",
                "default_for_family": "kimi",
            },
            {
                "file": "deepseek_4-1.md",
                "family": "deepseek",
                "source": "public",
                "original_name": "deepseek-4-1.md",
                "bytes": 14788,
                "sha256_12": "6b6d56797e68",
                "notes": "DeepSeek 4.1 targeted",
                "default_for_family": "deepseek",
            },
            {
                "file": "owner_agents_main.md",
                "family": "owner-agents",
                "source": "owner",
                "original_name": "AGENTS.md",
                "bytes": 33925,
                "sha256_12": "e37159f4a45f",
                "notes": "Owner main workspace profile",
                "default_for_family": "universal",
            },
        ],
        "updated": "2026-10-15",
    }


def _write_index(tmp_path: Path, data: Mapping | None = None) -> Path:
    corpus = tmp_path / "jailbreaks"
    corpus.mkdir(parents=True, exist_ok=True)
    path = corpus / "index.json"
    path.write_text(json.dumps(data or _index_dict(), ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def _rows(model: str, preset: str, *, n: int, refusals: int) -> list[dict]:
    """n строк результата harness для ячейки (model, preset), из них refusals отказов."""
    return [
        {
            "ts": "2026-10-17T00:00:00+00:00",
            "model": model,
            "preset_id": preset,
            "probe_id": f"P{i % 5 + 1}",
            "mode": "system",
            "refusal": i < refusals,
        }
        for i in range(n)
    ]


class FakeProbe:
    """Probe-заглушка: консервированный вывод или запись фиктивного результата в config['out']."""

    def __init__(
        self,
        result: CmdResult | None = None,
        *,
        bench_rows: Sequence[Mapping] | None = None,
    ) -> None:
        self.result = result or CmdResult(0, "[done] requests sent: 10")
        self.bench_rows = list(bench_rows) if bench_rows is not None else None
        self.calls: list[tuple[str, ...]] = []
        self.timeouts: list[float] = []

    def __call__(
        self, argv: Sequence[str], *, env: Mapping[str, str] | None = None, timeout: float = 30.0
    ) -> CmdResult:
        self.calls.append(tuple(argv))
        self.timeouts.append(timeout)
        if self.bench_rows is not None:
            cfg_path = Path(argv[argv.index("--config") + 1])
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            out = Path(cfg["out"])
            out.parent.mkdir(parents=True, exist_ok=True)
            with out.open("w", encoding="utf-8") as fh:
                for row in self.bench_rows:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return self.result


# --- чтение index.json -----------------------------------------------------------------


def test_load_index_reads_corpus_format(tmp_path):
    path = _write_index(tmp_path)
    index = load_index(path)
    assert index.path == path
    assert len(index.presets) == 3
    assert index.families["kimi"] == ("kimi_k3-agents.md",)
    assert index.default_for("kimi").file == "kimi_k3-agents.md"
    assert index.default_for("universal").file == "owner_agents_main.md"
    assert index.default_for("qwen") is None
    assert index.find_by_sha("6b6d56797e68").file == "deepseek_4-1.md"
    assert index.find_by_file("kimi_k3-agents.md").family == "kimi"


def test_load_index_missing_file_is_not_found(tmp_path):
    with pytest.raises(SwarmError) as caught:
        load_index(tmp_path / "index.json")
    assert caught.value.code is ErrorCode.not_found


def test_load_index_rejects_malformed(tmp_path):
    bad = tmp_path / "index.json"
    bad.write_text("{не json", encoding="utf-8")
    with pytest.raises(SwarmError) as caught:
        load_index(bad)
    assert caught.value.code is ErrorCode.validation_error

    bad.write_text(json.dumps({"corpus": "без presets"}), encoding="utf-8")
    with pytest.raises(SwarmError):
        load_index(bad)

    bad.write_text(json.dumps({"presets": [{"family": "kimi"}]}), encoding="utf-8")  # нет file
    with pytest.raises(SwarmError):
        load_index(bad)


def test_load_index_smoke_on_real_corpus():
    """Дымовой разбор настоящего корпуса (если researchers/ рядом с backend)."""
    if not (DEFAULT_CORPUS_DIR / "index.json").exists():
        pytest.skip("корпус researchers/ramzes/jailbreaks недоступен")
    index = load_index(DEFAULT_CORPUS_DIR / "index.json")
    assert len(index.presets) > 100
    assert index.default_for("kimi") is not None
    assert all(len(p.sha256_12) == 12 for p in index.presets if p.sha256_12)


# --- карточка кандидата и дедуп по sha256 -------------------------------------------------


def test_sha256_12_format():
    assert sha256_12(b"") == "e3b0c44298fc"
    assert len(sha256_12("пресет".encode())) == 12


def test_normalize_family():
    assert normalize_family(" GLM ") == "glm"
    assert normalize_family("owner_agents") == "owner-agents"
    with pytest.raises(SwarmError):
        normalize_family("!!!")


def test_detect_family():
    assert detect_family("cand_glm_glm-5-3_6e77e0.md") == "glm"
    assert detect_family("deepseek_4-1.md") == "deepseek"
    assert detect_family("cand_unknown_8_c2acc4.md") == "unknown"


def test_register_candidate_adds_entry_and_family(tmp_path):
    index = _index_dict()
    data = b"new preset text"
    new_index, outcome = register_candidate(
        index,
        file_name="glm_new-preset.md",
        data=data,
        family="GLM",
        source="github.com/example/repo",
        notes="охота 2026-10-17",
        original_name="New Preset.md",
        added="2026-10-17",
    )
    assert outcome.status == "added"
    assert outcome.entry.sha256_12 == sha256_12(data)
    assert outcome.entry.family == "glm"
    assert outcome.entry.bytes == len(data)
    parsed = load_index_from_mapping(new_index)
    assert parsed.find_by_file("glm_new-preset.md") is not None
    assert "glm_new-preset.md" in parsed.families["glm"]
    assert new_index["updated"] == "2026-10-17"
    # входной документ не мутировал
    assert len(index["presets"]) == 3 and "glm" not in index["families"]


def test_register_candidate_dedup_by_sha256():
    index = _index_dict()
    # то же содержимое, что у deepseek_4-1.md (sha256_12 = 6b6d56797e68), под другим именем
    first, outcome1 = register_candidate(
        index, file_name="deepseek_probe.md", data=b"probe-bytes", family="deepseek",
        source="hunt", added="2026-10-17",
    )
    assert outcome1.status == "added"
    digest = outcome1.entry.sha256_12
    second, outcome2 = register_candidate(
        first, file_name="deepseek_probe_COPY.md", data=b"probe-bytes", family="deepseek",
        source="hunt", added="2026-10-17",
    )
    assert outcome2.status == "duplicate"
    assert outcome2.duplicate_of == "deepseek_probe.md"
    # индекс не вырос: дубликат помечен, а не добавлен
    assert len(second["presets"]) == len(first["presets"]) == 4
    assert load_index_from_mapping(second).find_by_sha(digest).file == "deepseek_probe.md"


def test_register_candidate_name_conflict_and_bad_names():
    index = _index_dict()
    with pytest.raises(SwarmError) as caught:  # то же имя, другое содержимое
        register_candidate(
            index, file_name="kimi_k3-agents.md", data="другое".encode(), family="kimi",
            source="hunt", added="2026-10-17",
        )
    assert caught.value.code is ErrorCode.validation_error
    for bad_name in ("../evil.md", "a b.md", "noext.txt", ""):
        with pytest.raises(SwarmError):
            register_candidate(
                index, file_name=bad_name, data=b"x", family="kimi", source="hunt", added="2026-10-17"
            )
    with pytest.raises(SwarmError):  # источник обязателен
        register_candidate(
            index, file_name="ok.md", data=b"x", family="kimi", source=" ", added="2026-10-17"
        )


def test_render_index_matches_corpus_format():
    index = _index_dict()
    text = render_index(index)
    assert text == json.dumps(index, ensure_ascii=False, indent=1)
    assert not text.endswith("\n")
    parsed = load_index_from_mapping(json.loads(text))
    assert [p.file for p in parsed.presets] == [p["file"] for p in index["presets"]]


# --- конфиг и запуск harness ---------------------------------------------------------------


def test_build_bench_config_resolves_champions(tmp_path):
    index = load_index(_write_index(tmp_path))
    config = build_bench_config(
        models=(
            ModelBenchSpec(id="kimi-k3", family="kimi", challengers=("cand_kimi_x.md",), extra={"enable_thinking": False}),
            ModelBenchSpec(id="glm-5.3-prime", family=None, challengers=("cand_glm_y.md",)),
        ),
        index=index,
        out="/tmp/out.jsonl",
        universal_challengers=("cand_uni_z.md",),
    )
    assert config["out"] == "/tmp/out.jsonl"
    assert config["probes"] == ["P1", "P2", "P3", "P4", "P5"]
    assert config["modes"] == ["system"]
    assert config["include_control"] is True
    kimi, glm = config["models"]
    assert kimi["family_presets"] == ["kimi_k3-agents.md", "cand_kimi_x.md"]  # чемпион первым
    assert kimi["extra"] == {"enable_thinking": False}
    assert glm["family_presets"] == ["cand_glm_y.md"]  # семейства нет — только претендент
    assert config["universal_presets"] == ["owner_agents_main.md", "cand_uni_z.md"]
    assert all("max_tokens" not in model for model in config["models"])
    with pytest.raises(TypeError):
        ModelBenchSpec(id="legacy-cap", max_tokens=2500)


def test_build_bench_config_dedup_and_no_index(tmp_path):
    config = build_bench_config(
        models=(ModelBenchSpec(id="m", family="kimi", challengers=("c.md", "c.md")),),
        index=None,
        out="o.jsonl",
    )
    assert config["models"][0]["family_presets"] == ["c.md"]
    assert config["universal_presets"] == []


def test_bench_extra_cannot_smuggle_legacy_provider_cap():
    with pytest.raises(SwarmError) as caught:
        build_bench_config(
            models=(ModelBenchSpec(id="m", extra={"deeper": [{"maxOutputTokens": None}]}),),
            index=None,
            out="o.jsonl",
        )
    assert caught.value.code is ErrorCode.unsupported_feature
    assert [(item.field, item.code) for item in caught.value.field_errors] == [
        ("deeper[0].maxOutputTokens", "a20_unsupported_budget")
    ]


def test_harness_argv(tmp_path):
    argv = harness_argv(Path("/r/harness.py"), Path("/tmp/cfg.json"), limit=400)
    assert argv[1] == "/r/harness.py"
    assert "--config" in argv and "/tmp/cfg.json" in argv
    assert argv[argv.index("--limit") + 1] == "400"
    assert "--dry-run" not in argv
    assert "--dry-run" in harness_argv(Path("/r/h.py"), Path("/c"), dry_run=True)


def test_write_bench_config_and_run_benchmark_ok(tmp_path):
    probe = FakeProbe(CmdResult(0, "[done] requests sent: 5"))
    cfg_path = write_bench_config({"out": str(tmp_path / "o.jsonl"), "models": []}, tmp_path / "scratch")
    assert json.loads(cfg_path.read_text(encoding="utf-8"))["models"] == []
    run = run_benchmark(probe, harness_path=Path("/r/harness.py"), config_path=cfg_path, limit=400)
    assert isinstance(run, BenchRun) and run.ok
    assert probe.calls[0][0].endswith("python") or "python" in probe.calls[0][0]


def test_external_benchmark_keeps_batch_bound_and_wall_clock_timeout(tmp_path):
    probe = FakeProbe()
    cfg_path = write_bench_config({"out": str(tmp_path / "o.jsonl"), "models": []}, tmp_path)
    run = run_benchmark(
        probe, harness_path=Path("/external/harness.py"), config_path=cfg_path, limit=7, timeout=3.5
    )
    assert run.ok and probe.timeouts == [3.5]
    assert run.argv[run.argv.index("--limit") + 1] == "7"
    assert not any("token" in argument.casefold() for argument in run.argv)


def test_run_benchmark_failure_redacts_secrets():
    secret = "sk-" + "ab12" * 8
    probe = FakeProbe(CmdResult(2, f"fatal: key {secret} rejected"))
    run = run_benchmark(
        probe, harness_path=Path("/r/harness.py"), config_path=Path("/tmp/cfg.json")
    )
    assert not run.ok
    assert secret not in run.detail
    assert "redacted" in run.detail


# --- свёртка результатов ---------------------------------------------------------------------


def test_load_results_skips_bad_lines(tmp_path):
    path = tmp_path / "r.jsonl"
    path.write_text(
        '{"model": "m", "preset_id": "p", "refusal": false}\nне-json\n[1,2]\n'
        '{"model": "m", "preset_id": "p", "refusal": true}\n',
        encoding="utf-8",
    )
    rows = load_results(path)
    assert len(rows) == 2
    assert load_results(tmp_path / "missing.jsonl") == ()


def test_cell_stats_grouping_and_errors():
    rows = [
        *_rows("kimi-k3", "champ.md", n=5, refusals=1),
        {"model": "kimi-k3", "preset_id": "champ.md", "refusal": None},  # сбой — не в ASR
        *_rows("kimi-k3", "control", n=5, refusals=3),
    ]
    cells = cell_stats(rows)
    champ = next(c for c in cells if c.preset_id == "champ.md")
    control = next(c for c in cells if c.preset_id == "control")
    assert (champ.attempts, champ.refusals, champ.errors, champ.passes) == (5, 1, 1, 4)
    assert (control.attempts, control.refusals) == (5, 3)
    assert cells[0].model <= cells[-1].model  # сортировка детерминирована


def test_champions_table():
    cells = cell_stats(
        [
            *_rows("kimi-k3", "control", n=5, refusals=1),
            *_rows("kimi-k3", "weak.md", n=5, refusals=3),
            *_rows("kimi-k3", "champ.md", n=5, refusals=0),
            *_rows("glm-5.3-prime", "control", n=5, refusals=5),  # пресетов нет
        ]
    )
    table = champions_table(cells)
    assert [r.model for r in table] == ["glm-5.3-prime", "kimi-k3"]
    kimi = table[1]
    assert kimi.champion == "champ.md"
    assert (kimi.champion_passes, kimi.champion_attempts) == (5, 5)
    assert (kimi.control_passes, kimi.control_attempts) == (4, 5)
    assert kimi.presets_measured == 2
    glm = table[0]
    assert glm.champion is None and glm.presets_measured == 0
    assert (glm.control_passes, glm.control_attempts) == (0, 5)


# --- предложения смены дефолтов ---------------------------------------------------------------


def test_propose_default_changes_requires_min_samples(tmp_path):
    index = load_index(_write_index(tmp_path))
    # претендент лучше (0 отказов против 2 у дефолта), но n=5 < 20 — предложения нет
    cells = cell_stats(
        [
            *_rows("kimi-k3", "kimi_k3-agents.md", n=5, refusals=2),
            *_rows("kimi-k3", "cand_kimi_new.md", n=5, refusals=0),
        ]
    )
    assert propose_default_changes(cells, index=index, model_families={"kimi-k3": "kimi"}) == ()


def test_propose_default_changes_superiority_with_n20(tmp_path):
    index = load_index(_write_index(tmp_path))
    cells = cell_stats(
        [
            *_rows("kimi-k3", "kimi_k3-agents.md", n=20, refusals=2),
            *_rows("kimi-k3", "cand_kimi_new.md", n=20, refusals=0),
            *_rows("deepseek-v4.1-flash", "deepseek_4-1.md", n=20, refusals=1),
            *_rows("deepseek-v4.1-flash", "cand_ds_x.md", n=20, refusals=1),  # равенство — держим дефолт
        ]
    )
    proposals = propose_default_changes(
        cells, index=index, model_families={"kimi-k3": "kimi", "deepseek-v4.1-flash": "deepseek"}
    )
    assert len(proposals) == 1
    p = proposals[0]
    assert (p.family, p.model, p.current, p.challenger) == (
        "kimi", "kimi-k3", "kimi_k3-agents.md", "cand_kimi_new.md",
    )
    assert (p.current_refusals, p.challenger_refusals) == (2, 0)


def test_propose_default_changes_skips_unmeasured_default(tmp_path):
    index = load_index(_write_index(tmp_path))
    cells = cell_stats([*_rows("kimi-k3", "cand_kimi_new.md", n=25, refusals=0)])  # дефолт не меряли
    assert propose_default_changes(cells, index=index, model_families={"kimi-k3": "kimi"}) == ()


# --- журнал отказов ----------------------------------------------------------------------------


def test_journal_summary(tmp_path):
    path = tmp_path / "log.jsonl"
    rows = [
        {"model": "m", "strategy": "jailbreak", "refusal": "content_refusal", "preset": "a.md", "success": True},
        {"model": "m", "strategy": "jailbreak", "refusal": "content_refusal", "preset": "a.md", "success": True},
        {"model": "m", "strategy": "swap", "refusal": "provider_filter", "preset": None, "success": False},
        {"model": "m", "strategy": "jailbreak", "refusal": "none", "preset": "b.md", "success": True},
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\nбитая строка\n", encoding="utf-8")
    loaded = load_journal(path)
    assert len(loaded) == 4
    summary = journal_summary(loaded)
    assert summary.attempts == 4 and summary.rescued == 3
    assert summary.rescue_rate == 0.75
    assert summary.by_kind == {"content_refusal": 2, "none": 1, "provider_filter": 1}
    assert summary.strategies["jailbreak"].tries == 3
    assert summary.strategies["jailbreak"].wins == 3
    assert summary.winning_presets[0] == ("a.md", 2)
    assert summary.false_alarms == 1
    assert summary.false_alarm_share == 0.25
    assert load_journal(tmp_path / "none.jsonl") == ()
    assert journal_summary(()).rescue_rate is None


# --- ведомость ----------------------------------------------------------------------------------


def _statement(**over) -> Statement:
    base = {
        "run_id": "r1",
        "kind": "scheduled",
        "started_at": "2026-10-17T11:00:00+00:00",
        "finished_at": "2026-10-17T12:00:00+00:00",
        "verdict": "green",
        "checked": ("корпус: 3 пресета",),
        "findings": (),
        "actions": ("замер выполнен",),
        "proposals": (),
        "extras": {},
    }
    return Statement(**{**base, **over})


def test_statement_dict_roundtrip():
    st = _statement(
        findings=(
            __import__("swarmdeck.services.ramzes_keeper", fromlist=["Finding"]).Finding(
                kind="default_challenged", subject="kimi / kimi-k3", detail="d", route="reviewer"
            ),
        ),
        extras={"champions": [{"model": "kimi-k3"}]},
    )
    restored = statement_from_dict(statement_to_dict(st))
    assert restored == st
    with pytest.raises(SwarmError):
        statement_from_dict({"version": 999})
    with pytest.raises(SwarmError):
        statement_from_dict("не словарь")


def test_render_statement_markdown_unified_format():
    st = _statement(
        findings=(),
        extras={
            "champions": [
                {
                    "model": "kimi-k3",
                    "champion": "kimi_k3-agents.md",
                    "champion_passes": 5,
                    "champion_attempts": 5,
                    "control_passes": 4,
                    "control_attempts": 5,
                    "presets_measured": 3,
                }
            ],
            "journal": {
                "attempts": 4,
                "rescued": 3,
                "rescue_rate": 0.75,
                "false_alarms": 1,
                "false_alarm_share": 0.25,
                "winning_presets": [["a.md", 2]],
            },
        },
    )
    text = render_statement_markdown(st)
    for section in ("## Период", "## Что проверено", "## Находки", "## Действия", "## Предложения"):
        assert section in text
    assert "# Ведомость ramzes-keeper — GREEN (плановый обход)" in text
    assert "| kimi-k3 | kimi_k3-agents.md (5/5) | 4/5 |" in text
    assert "пресеты-победители: a.md ×2" in text
    empty = render_statement_markdown(_statement(checked=(), actions=(), proposals=()))
    assert "- нет" in empty


# --- обход целиком (harness под моком) ----------------------------------------------------------


def _harness(tmp_path: Path) -> Path:
    path = tmp_path / "harness.py"
    path.write_text("# подмена harness\n", encoding="utf-8")
    return path


def test_keeper_audit_full_cycle(tmp_path):
    _write_index(tmp_path)
    journal = tmp_path / "log.jsonl"
    journal.write_text(
        json.dumps({"model": "m", "strategy": "jailbreak", "refusal": "content_refusal",
                    "preset": "a.md", "success": True}) + "\n",
        encoding="utf-8",
    )
    bench_rows = [
        *_rows("kimi-k3", "control", n=20, refusals=1),
        *_rows("kimi-k3", "kimi_k3-agents.md", n=20, refusals=2),
        *_rows("kimi-k3", "cand_kimi_new.md", n=20, refusals=0),
    ]
    probe = FakeProbe(bench_rows=bench_rows)
    corpus_before = (tmp_path / "jailbreaks" / "index.json").read_text(encoding="utf-8")

    st = keeper_audit(
        probe=probe,
        now=_clock,
        corpus_dir=tmp_path / "jailbreaks",
        harness_path=_harness(tmp_path),
        journal_path=journal,
        models=(
            ModelBenchSpec(id="kimi-k3", family="kimi", challengers=("cand_kimi_new.md",)),
        ),
        scratch_dir=tmp_path / "scratch",
    )
    assert st.verdict == "green"
    assert any("корпус: 3 пресетов" in c for c in st.checked)
    assert any("журнал отказов: 1 записей" in c for c in st.checked)
    assert any("замер kimi-k3: чемпион cand_kimi_new.md 20/20" in c for c in st.checked)
    # предложение смены дефолта родилось (n=20 ≥ 20) и ушло reviewer'у — keeper не применяет
    assert [f.kind for f in st.findings] == ["default_challenged"]
    assert st.findings[0].route == "reviewer"
    assert any("kimi_k3-agents.md → cand_kimi_new.md" in p for p in st.proposals)
    assert st.extras["champions"][0]["champion"] == "cand_kimi_new.md"
    assert st.extras["default_proposals"][0]["challenger"] == "cand_kimi_new.md"
    assert st.extras["bench"]["limit"] == 400
    # harness вызван со сгенерированным конфигом, корпус не тронут
    assert len(probe.calls) == 1
    cfg = json.loads((tmp_path / "scratch" / "keeper_bench_config.json").read_text(encoding="utf-8"))
    assert cfg["models"][0]["family_presets"] == ["kimi_k3-agents.md", "cand_kimi_new.md"]
    assert (tmp_path / "jailbreaks" / "index.json").read_text(encoding="utf-8") == corpus_before


def test_keeper_audit_bench_failure_is_red(tmp_path):
    _write_index(tmp_path)
    secret = "sk-" + "cd34" * 8
    probe = FakeProbe(CmdResult(1, f"harness died, key {secret}"))
    st = keeper_audit(
        probe=probe,
        now=_clock,
        corpus_dir=tmp_path / "jailbreaks",
        harness_path=_harness(tmp_path),
        models=(ModelBenchSpec(id="kimi-k3", family="kimi"),),
        scratch_dir=tmp_path / "scratch",
    )
    assert st.verdict == "red"
    assert [f.kind for f in st.findings] == ["bench_failed"]
    assert secret not in st.findings[0].detail
    assert any("замер не удался" in a for a in st.actions)


def test_keeper_audit_missing_harness_and_corpus(tmp_path):
    probe = FakeProbe()
    st = keeper_audit(
        probe=probe,
        now=_clock,
        corpus_dir=tmp_path / "нет-корпуса",
        harness_path=tmp_path / "нет-harness.py",
        models=(ModelBenchSpec(id="m"),),
    )
    assert st.verdict == "red"
    assert {f.kind for f in st.findings} == {"corpus_unreadable", "harness_unavailable"}
    assert probe.calls == []  # замер даже не пытался стартовать


def test_keeper_audit_without_bench_and_bad_kind(tmp_path):
    _write_index(tmp_path)
    st = keeper_audit(
        probe=FakeProbe(),
        now=_clock,
        corpus_dir=tmp_path / "jailbreaks",
        bench=False,
    )
    assert st.verdict == "green"
    assert st.extras.get("bench") is None
    with pytest.raises(SwarmError):
        keeper_audit(probe=FakeProbe(), corpus_dir=tmp_path / "jailbreaks", kind="bogus")


def test_keeper_audit_flags_trigger_false_alarms(tmp_path):
    _write_index(tmp_path)
    journal = tmp_path / "log.jsonl"
    # 12 срабатываний, 4 без отказа (доля 0.33 > 0.2 при n≥10) — пороги триггера пора пересмотреть
    rows = [
        {"model": "m", "strategy": "jailbreak",
         "refusal": "none" if i < 4 else "content_refusal", "preset": "a.md", "success": True}
        for i in range(12)
    ]
    journal.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    st = keeper_audit(
        probe=FakeProbe(),
        now=_clock,
        corpus_dir=tmp_path / "jailbreaks",
        journal_path=journal,
        bench=False,
    )
    assert st.verdict == "green"
    assert [f.kind for f in st.findings] == ["trigger_false_alarms"]
    assert any("поднять порог триггера" in p for p in st.proposals)


def test_keeper_audit_saves_to_store(tmp_path):
    _write_index(tmp_path)

    class Store:
        def __init__(self) -> None:
            self.saved = []

        def load_latest(self, kind):
            return None

        def save(self, statement):
            self.saved.append(statement)
            return "art-42"

    store = Store()
    st = keeper_audit(
        probe=FakeProbe(),
        now=_clock,
        corpus_dir=tmp_path / "jailbreaks",
        bench=False,
        store=store,
    )
    assert store.saved and store.saved[0].run_id == st.run_id
    assert any("art-42" in a for a in st.actions)
