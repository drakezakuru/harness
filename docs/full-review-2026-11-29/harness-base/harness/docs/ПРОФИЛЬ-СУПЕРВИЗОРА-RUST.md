# H-RUST-PROFILE: профиль супервизора и targeted Rust-прототип

Пакет: `H-RUST-PROFILE` — «Rust profile-first targeted supervisor».
Документ-спека: `harness-oss-and-distribution.md §7` (в этом снапшоте файла нет; профиль-отчёт,
targeted Rust за адаптером только по measured bottleneck, критерии adopt/exit, тесты паритета).

Кратко: супервизор **измерен как узкое место по пропускной способности** (потеря 50.1 % при
пороге 20 %), targeted Rust-прототип за тем же адаптером **собран и измерен** (пропускная
×2.01, cold p95 32.30 мс,
RSS процесса 2.34 МиБ против 12.91 МиБ у python),
но **adopt не выполняется**: end-to-end вклад в реальный 120-секундный CLI — 0.027 % (< 1 %),
экстраполяция PSS на 16 воркеров — 1.23 % (< 5 %). Решение — **exit**, прод-адаптер не
тронут, full rewrite не делался.

Все таблицы и числа сняты **в этой сессии адресного ремонта 2026-11-28** (хост 3c); физический
артефакт — `harness/docs/H-RUST-PROFILE-bench.json`, перезаписан этим прогоном (`--cold-rounds 25
--throughput-jobs 16`, rc=0). PASS из прошлого отчёта не копировался. Сырые логи этой сессии:
`/srv/swarm-tmp/harness/opencode/hrp-merge-20261128T112500Z/` (`bench.json`, `repeat-{1,2}.json`, логи pytest и ruff, `probe_binary.txt`,
`merge_conflict.txt`, `verify_merge.txt`, `cli-stdout.txt`, `cli-stderr.txt`).

## Что профилируется

Ровно тот слой, что стоит за существующим адаптером: каждый CLI идёт под мини-init
`python -m swarmdeck.agents.adapters.supervisor -- <argv…>` (собирает
`swarmdeck/agents/adapters/base.py::_argv`). Профилировщик — `harness/src/harness/rust_profile.py`
(команда `python -m harness.rust_profile`).

Замеры:

* память дерева процессов — RSS и PSS из `/proc/<pid>/smaps_rollup`, состояние idle и 2/4
  одновременных задания; `per_job_* = (total − idle) / jobs`;
* cold-start — время от `Popen` до выхода тривиального задания, напрямую и через супервизор;
* задержка планирования — от `Popen` до файла-метки, который создал уже исполняющийся ребёнок;
* пропускная способность — тривиальных заданий/сек, напрямую и через супервизор.

Пороги зафиксированы **до** замера (не подгонялись под результат), из ограничений хоста 7.7 ГиБ /
16 воркеров и perceptible-границ запуска:

| Порог | Значение |
|---|---|
| `MAX_RSS_PER_JOB_KIB` / `MAX_PSS_PER_JOB_KIB` | 25231 КиБ |
| `MAX_COLD_P95_OVERHEAD_MS` | 100 мс |
| `MAX_THROUGHPUT_LOSS_PCT` | 20 % |
| `TYPICAL_CLI_SECONDS` | 120 с |
| `MATERIAL_END_TO_END_PCT` | 1 % от длительности реального CLI |
| `MATERIAL_SAVINGS_PCT` | 25 % накладных расходов |

## Измерения (хост 3c, свежий прогон этой сессии)

Сырые числа: `harness/docs/H-RUST-PROFILE-bench.json` (прогон `--cold-rounds 25 --throughput-jobs 16`).

### Память дерева (RSS / PSS, КиБ)

| Сценарий | RSS всего | PSS всего | RSS/задание | PSS/задание |
|---|---|---|---|---|
| idle (0 заданий) | 17332 | 9806 | — | — |
| 2 задания | 67020 | 32712 | 24844 | 11453 |
| 4 задания | 116928 | 55397 | 24899 | 11397 |
| 4 задания, direct | 63896 | 30513 | 11641 | 5176 |

Прирост супервизора на 4 заданиях: RSS/задание 13258 КиБ, PSS/задание 6221 КиБ — оба ниже
порога 25231 КиБ. По памяти супервизор **не** узкое место. RSS самого
процесса супервизора: python 13224 КиБ (12.91 МиБ),
Rust 2392 КиБ (2.34 МиБ).

### Cold-start и задержка планирования (мс)

| Метрика | p50 | p95 | mean |
|---|---|---|---|
| cold direct | 32.08 | 32.35 | 32.12 |
| cold supervised (python) | 64.24 | 64.52 | 64.23 |
| schedule direct | 16.42 | 17.53 | 16.77 |
| schedule supervised (python) | 40.50 | 75.94 | 45.22 |
| cold Rust | 31.97 | 32.30 | 31.98 |
| schedule Rust | 18.29 | 19.19 | 18.33 |

Накладные расходы супервизора: cold p95 +32.17 мс (< 100 мс порога), задержка
планирования p95 +58.41 мс.
Rust снимает interpreter-tax: cold p95 32.30 мс, schedule p95 19.19 мс.

### Пропускная способность (тривиальных заданий/сек)

| Путь | заданий/с |
|---|---|
| direct | 31.147 |
| supervised (python) | 15.554 |
| **потеря** | **50.1 %** |
| Rust-прототип | 31.265 (×2.01 к python-супервизору) |

## Решение adopt/exit

`Decision` строится в `rust_profile.decide()` — единственная точка решения:

* **bottleneck = true** — потеря пропускной способности 50.1 % ≥ порога 20 % (память и
  cold-start в норме). Супервизор — измеренное узкое место на коротких заданиях.
* **material = false** — при типичном CLI 120 с накладные 32.17 мс дают 0.027 %
  end-to-end (< 1 %), а экстраполяция PSS на 16 воркеров — 1.23 % RAM (< 5 %). Экономия не
  материальна для реального сценария.
* **adopt_rust = false** — adopt требует и bottleneck, и material. Плюс отсутствие регрессий
  startup/reliability/cancellation/observability не доказано на живом хосте для замены мини-init.

Итог: **exit** — прототип остаётся за адаптером как измеренный кандидат, прод-путь
(`adapters/base.py::_argv`) не изменён, full rewrite не выполнялся.

`decide()` — чистая функция: при синтетическом сценарии с материальным узким местом она возвращает
`adopt_rust=True` (покрыто тестом `test_decision_adopts_only_when_bottleneck_and_material`); для
реального замера флаг остаётся false.

Повторяемость (три независимых прогона этой сессии — основной и два повтора, артефакты
`bench.json`, `repeat-{1,2}.json` в `/srv/swarm-tmp/harness/opencode/hrp-merge-20261128T112500Z/`): per_job RSS 24899 / 24887 / 24915
КиБ; cold supervised p95 64.52 / 114.33 / 114.25 мс; supervised throughput
15.554 / 14.129 / 12.905; потеря 50.1 / 54.6 / 58.5 %.
Во всех прогонах `bottleneck=true`, `material=false`, `adopt_rust=false`, `rust_ready=true`.
Вердикт устойчив; абсолютные значения зависят от загрузки хоста.

## Targeted Rust-прототип

`harness/src/harness/rust_supervisor.rs` — drop-in мини-init с тем же контрактом argv
(`<binary> -- <argv…>`), что и python-супервизор: `PR_SET_CHILD_SUBREAPER`, `SPAWN_FAILED=253`,
уничтожение дерева включая `setsid`-сирот, `SIGTERM → 143` + мёртвое дерево. Сборка:

```
rustc --edition 2021 -O -C strip=symbols rust_supervisor.rs -o rust_supervisor
```

или `python -m harness.rust_profile --build-rust`. Готовый бинарник прототипа из этого пакета
лежит в `backend/scripts/h_rust_supervisor`; `rust_binary_path()` находит его как fallback.
В этой сессии `rustc` отсутствует (`command -v rustc` → rc=1), поэтому тест сборки из исходника
честно пропущен; бинарник проверен реальным исполнением: exit 7 → rc=7, без аргов → 2,
несуществующая команда → 253, `/bin/true` → 0, `SIGTERM` → 143, `setsid`-сирота → rc=5 и дерево
убито.

### Прототип только по измеренному bottleneck

`run_profile()` сначала снимает базовый `ProfileReport` (память, cold-start, scheduling,
throughput), и только если `baseline.decision.bottleneck == True`, кандидат измеряется и отчёт
пересобирается через `dataclasses.replace` (пересчёт `decision` с rust-доказательством).
Регрессионный тест `test_rust_prototype_measured_only_after_measured_bottleneck` в обоих наборах:
при отсутствии bottleneck вызовов Rust-launcher'а нет (`rust_cold is None`,
`rust_ready is False`); при измеренном bottleneck кандидат измеряется.

## Тесты паритета

`harness/tests/test_rust_profile_supervisor.py`: percentile/timing, PSS ≤ RSS, дерево процессов,
decision-gate (exit / bottleneck-immaterial / adopt), pre-registered пороги, gating Rust по
bottleneck, реальные малые замеры, совпадение argv с `adapters/base.py::_argv`, контракт мини-init
для python **и** rust (код выхода 7, отказ запуска 253, `setsid`-сирота мёртв, `SIGTERM → 143` +
дерево мёртво), сборка из исходника (skip без `rustc`), устранение interpreter-tax, и настоящий
CLI-прогон `python -m harness.rust_profile --json`.

Свежий прогон этой сессии: `20 passed, 1 skipped in 5.92s`, rc=0 (skip — только сборка из
исходника без `rustc`). Backend: `18 passed, 1 skipped in 3.28s`, rc=0. ruff: `All checks passed!`,
rc=0 (проверено этой сессией, см. REPORT.md).

Backend-совместимость: канонический модуль лежит в `harness/src/harness/rust_profile.py` (он же
уходит в дистрибутив), а `backend/scripts/rust_profile_supervisor.py` исполняет тот же исходник в
своём namespace — одна реализация, без второй копии; backend-тест паритета загружает сохранённый
путь и может подменять функции через monkeypatch.
