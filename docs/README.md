# Документация Sqwidix — индекс

Корневой обзор продукта — [README.md](../README.md), правила для агентов — [AGENTS.md](../AGENTS.md).
Очередь версий и протокол продвижения — [PLAN-QUEUE.md](./PLAN-QUEUE.md) (источник статусов ниже),
история изменений — [CHANGELOG.md](../CHANGELOG.md).

## Живая программа

- [NextGenSqX — experimental intake/registry](../nextgensqx/README.md) — pinned CURRENT sources, separate historical/intent claims, no-source evidence, owner/model configuration boundaries, experimental JSON schemas, and a stdlib validator. **No accepted autonomous supervisor, production deployment, release queue change, or passing implementation fixture is claimed.** [Registry](../nextgensqx/registry.json), [contract](../nextgensqx/SCHEMA.md), [Phase 0 handoff](../nextgensqx/RUNBOOK.md).
- [NextGen curated memory — offline operator CLI](./NEXTGEN-OPERATOR-MEMORY.md) — explicit `python -m sqwidix.nextgen_curated_memory_cli` foreground status/put/forget/recall on trusted configured roots, with bounded stdin evidence, optional put expiry, read-only `recall --as-of` (strict timestamp, expired view omits fact text), replay/head CAS, tombstones, and sanitized outcomes. This is not automatic project memory, a provider/model tool, or a new core command.
- NextGen experimental fixture supervisor — `sqwidix nextgen` ([nextgen_supervisor.py](../harness/src/harness/nextgen_supervisor.py)) — foreground fixture-only CLI (`start`/`status`/`stop`/`run-once`/`investigate-once`/`conformance-once`) on explicit `--fixture-root`, `--config` and (for lifecycle commands) `--state-dir`; deterministic fixtures, no provider calls and no persistent service. Module CLIs: [provider composition](./NEXTGEN-PROVIDER-COMPOSITION.md) and [curated memory](./NEXTGEN-OPERATOR-MEMORY.md).

## Версии

Папка версии содержит план (`PLAN.md`, `PHASES.md`, `decisions.json`), а после гейта — `WORK.md`,
`ACCEPTANCE-EVIDENCE.md` и `USER-GUIDE.md`. Внутренняя версия — semver пакетов и `.deb`
(теги `v0.1.4.x` ↔ `0.1.y` по таблице ниже; `v0.1.5.N` ↔ `0.1.(50+N)`, см. CHANGELOG). Статус берётся из PLAN-QUEUE: `waiting` →
`in_progress` → `done`; публикация в `done` не входит.

Строка `0.1.5.2` остаётся `in_progress` (не `done`): документы в `sqwidix-v0.1.5.2/` — датированный неизменяемый pre-tag snapshot (`as of 2026-12-30`), а не текущий статус тега, Draft или приёмки. Старый тег `v0.1.5.2` (объект `9cc2936563418e0e6355d4010519aee7fc5ea731` на `main` `5d31c67`) и старый Draft `504125623` — историческая запись, не verified/accepted; замена тега/Draft — planned/conditional после исправленного `main` (включая отдельный не влитый wrapper fix PR #92), нового полного гейта и действия владельца (`post_verification_receipt.state = not-yet-recorded`); публикация не выполнялась.

| Версия | Папка | Внутр. версия | Статус | Главный документ |
|---|---|---|---|---|
| `0.1.5.2` | `sqwidix-v0.1.5.2/` | `0.1.52` | in_progress | [sqwidix-v0.1.5.2/PLAN.md](./sqwidix-v0.1.5.2/PLAN.md) |
| `0.1.5.1` | `sqwidix-v0.1.5.1/` | `0.1.51` | done | [sqwidix-v0.1.5.1/PLAN.md](./sqwidix-v0.1.5.1/PLAN.md) |
| `0.1.5.0` | `sqwidix-v0.1.5.0/` | `0.1.50` | done | [sqwidix-v0.1.5.0/PLAN.md](./sqwidix-v0.1.5.0/PLAN.md) |
| `0.1.4.9` | `sqwidix-v0.1.4.9/` | `0.1.20` | done | [sqwidix-v0.1.4.9/PLAN.md](./sqwidix-v0.1.4.9/PLAN.md) |
| `0.1.4.8` | `sqwidix-v0.1.4.8/` | `0.1.19` | done | [sqwidix-v0.1.4.8/PLAN.md](./sqwidix-v0.1.4.8/PLAN.md) |
| `0.1.4.7` | `sqwidix-v0.1.4.7/` | `0.1.18` | done | [sqwidix-v0.1.4.7/PLAN.md](./sqwidix-v0.1.4.7/PLAN.md) |
| `0.1.4.6` | `sqwidix-v0.1.4.6/` | `0.1.17` | done | [sqwidix-v0.1.4.6/PLAN.md](./sqwidix-v0.1.4.6/PLAN.md) |
| `0.1.4.5` | `sqwidix-v0.1.4.5/` | `0.1.16` | done | [sqwidix-v0.1.4.5/PLAN.md](./sqwidix-v0.1.4.5/PLAN.md) |
| `0.1.4.4` | `sqwidix-v0.1.4.4/` | `0.1.15` | done | [sqwidix-v0.1.4.4/PLAN.md](./sqwidix-v0.1.4.4/PLAN.md) |
| `0.1.4.3` | `sqwidix-v0.1.4.3/` | `0.1.14` | done | [sqwidix-v0.1.4.3/PLAN.md](./sqwidix-v0.1.4.3/PLAN.md) |
| `0.1.4.2` | `sqwidix-v0.1.4.2/` | `0.1.13` | done | [sqwidix-v0.1.4.2/PLAN.md](./sqwidix-v0.1.4.2/PLAN.md) |
| `0.1.4.1` | `sqwidix-v0.1.4.1/` | `0.1.12` | done | [sqwidix-v0.1.4.1/PLAN.md](./sqwidix-v0.1.4.1/PLAN.md) |
| `0.1.4.0.8` | `sqwidix-v0.1.4.0.8/` | — | done (аудит харнессов, без релиза) | [sqwidix-v0.1.4.0.8/WORK.md](./sqwidix-v0.1.4.0.8/WORK.md) |
| `0.1.4.0.7` | `sqwidix-v0.1.4.0.7/` | `0.1.11` | done | [sqwidix-v0.1.4.0.7/PLAN.md](./sqwidix-v0.1.4.0.7/PLAN.md) |
| `0.1.4.0.6` | `sqwidix-v0.1.4.0.6/` | `0.1.10` | done | [sqwidix-v0.1.4.0.6/PLAN.md](./sqwidix-v0.1.4.0.6/PLAN.md) |
| `0.1.4.0.5` | `sqwidix-v0.1.4.0.5/` | `0.1.9` | done | [sqwidix-v0.1.4.0.5/PLAN.md](./sqwidix-v0.1.4.0.5/PLAN.md) |
| `0.1.4.0.4` | `sqwidix-v0.1.4.0.4/` | `0.1.8` | done | [sqwidix-v0.1.4.0.4/PLAN.md](./sqwidix-v0.1.4.0.4/PLAN.md) |
| `0.1.4.0.3` | `sqwidix-v0.1.4.0.3/` | `0.1.7` | done | [sqwidix-v0.1.4.0.3/PLAN.md](./sqwidix-v0.1.4.0.3/PLAN.md) |
| `0.1.4.0.2` | `sqwidix-v0.1.4.0.2/` | `0.1.6` | done | [sqwidix-v0.1.4.0.2/PLAN.md](./sqwidix-v0.1.4.0.2/PLAN.md) |
| `0.1.4.0.1` | `sqwidix-v0.1.4.0.1/` | `0.1.5` | done | [sqwidix-v0.1.4.0.1/PLAN.md](./sqwidix-v0.1.4.0.1/PLAN.md) |
| `0.1.4.0` | `sqwidix-v0.1.4.0/` | `0.1.4` | done | [sqwidix-v0.1.4.0/PLAN.md](./sqwidix-v0.1.4.0/PLAN.md) |
| `0.1.3.9` | `sqwidix-v0.1.3.9/` | — | аудит, без релиза (до PLAN-QUEUE) | [sqwidix-v0.1.3.9/PROPOSALS.md](./sqwidix-v0.1.3.9/PROPOSALS.md) |
| `0.1.3.8` | `sqwidix-v0.1.3.8/` | — | аудит, без релиза (до PLAN-QUEUE) | [sqwidix-v0.1.3.8/PROPOSALS.md](./sqwidix-v0.1.3.8/PROPOSALS.md) |
| `0.1.3.7` | `sqwidix-v0.1.3.7/` | — | аудит, без релиза (до PLAN-QUEUE) | [sqwidix-v0.1.3.7/PROPOSALS.md](./sqwidix-v0.1.3.7/PROPOSALS.md) |
| `0.1.3.6` | `sqwidix-v0.1.3.6/` | — | аудит, без релиза (до PLAN-QUEUE) | [sqwidix-v0.1.3.6/PROPOSALS.md](./sqwidix-v0.1.3.6/PROPOSALS.md) |
| `0.1.3.5` | `sqwidix-v0.1.3.5/` | — | аудит, без релиза (до PLAN-QUEUE) | [sqwidix-v0.1.3.5/PROPOSALS.md](./sqwidix-v0.1.3.5/PROPOSALS.md) |
| `0.1.3.4` | `sqwidix-v0.1.3.4/` | — | аудит, без релиза (до PLAN-QUEUE) | [sqwidix-v0.1.3.4/PROPOSALS.md](./sqwidix-v0.1.3.4/PROPOSALS.md) |
| `0.1.3.3` | `sqwidix-v0.1.3.3/` | — | аудит, без релиза (до PLAN-QUEUE) | [sqwidix-v0.1.3.3/PROPOSALS.md](./sqwidix-v0.1.3.3/PROPOSALS.md) |
| `0.1.3.2` | `sqwidix-v0.1.3.2/` | — | аудит, без релиза (до PLAN-QUEUE) | [sqwidix-v0.1.3.2/PROPOSALS.md](./sqwidix-v0.1.3.2/PROPOSALS.md) |
| `0.1.3.1` | `sqwidix-v0.1.3.1/` | — | история (до PLAN-QUEUE), исправления движка после `0.1.3` | [sqwidix-v0.1.3.1/PLAN.md](./sqwidix-v0.1.3.1/PLAN.md) |
| `0.1.3` | `sqwidix-v0.1.3/` | `0.1.3` | история (до PLAN-QUEUE) | [sqwidix-v0.1.3/PLAN.md](./sqwidix-v0.1.3/PLAN.md) |
| `0.1.2` | `sqwidix-v0.1.2/` | `0.1.2` | история (до PLAN-QUEUE) | [sqwidix-v0.1.2/PLAN.md](./sqwidix-v0.1.2/PLAN.md) |
| `0.1.1` | `sqwidix-v0.1.1/` | `0.1.1` | история (до PLAN-QUEUE) | [sqwidix-v0.1.1/PLAN.md](./sqwidix-v0.1.1/PLAN.md) |
| `0.1.0` | `sqwidix-v0.1.0/` | `0.1.0` | история (до PLAN-QUEUE) | [sqwidix-v0.1.0/PLAN.md](./sqwidix-v0.1.0/PLAN.md) |
| `0.0.9` | `sqwidix-v0.0.9/` | — | история (до PLAN-QUEUE) | [sqwidix-v0.0.9/PLAN.md](./sqwidix-v0.0.9/PLAN.md) |
| `0.0.8` | `sqwidix-v0.0.8/` | — | история (до PLAN-QUEUE) | [sqwidix-v0.0.8/PLAN.md](./sqwidix-v0.0.8/PLAN.md) |
| `0.0.7` | `sqwidix-v0.0.7/` | — | история (до PLAN-QUEUE) | [sqwidix-v0.0.7/PLAN.md](./sqwidix-v0.0.7/PLAN.md) |
| `0.0.6` | `sqwidix-v0.0.6/` | — | история (до PLAN-QUEUE) | [sqwidix-v0.0.6/PLAN.md](./sqwidix-v0.0.6/PLAN.md) |
| `0.0.5` | `sqwidix-v0.0.5/` | — | история (до PLAN-QUEUE) | [sqwidix-v0.0.5/PLAN.md](./sqwidix-v0.0.5/PLAN.md) |
| `0.0.4` | `sqwidix-v0.0.4/` | — | история (до PLAN-QUEUE) | [sqwidix-v0.0.4/PLAN.md](./sqwidix-v0.0.4/PLAN.md) |
| `0.0.3` | `sqwidix-v0.0.3/` | — | история (до PLAN-QUEUE) | [sqwidix-v0.0.3/PLAN.md](./sqwidix-v0.0.3/PLAN.md) |
| `0.0.2` | `sqwidix-v0.0.2/` | — | история (до PLAN-QUEUE) | [sqwidix-v0.0.2/PLAN.md](./sqwidix-v0.0.2/PLAN.md) |

Серия `0.1.3.2`–`0.1.3.9` — аудиты внешних харнессов и предложения (`AUDIT.md`, `PROPOSALS.md`,
`proposals.json`); принятое собрано в `0.1.4.0`, отложенное — в [sqwidix-deferred/](./sqwidix-deferred/).

## Остальные каталоги

| Каталог | Что внутри |
|---|---|
| [sqwidix-deferred/](./sqwidix-deferred/) | рабочая очередь отложенных предложений серии `0.1.3.2`–`0.1.3.9` |
| [harness/](./harness/) | контракты ядра (поведение, серверная интеграция, API worker), профиль Rust-супервизора, идеи и их источники |
| [agent-briefs/](./agent-briefs/) | брифы исследований внешних харнессов (talker/worker, hooks, desktop, CLI/TUI, безопасность) |
| [ports/](./ports/) | спецификации портов идей (Hermes, Antigravity, Flecten), матрица паритета клиентов, аудит безопасности |
| [product/](./product/) | документация SwarmDeck: гайды, состояние, заметки L8 |
| [reports/](./reports/) | отчёты L1–L22 (критика и аудиты плана) и снимок сервера |
| [review/](./review/) | ревью-пакеты: оценка, чек-листы |
| [full-review-2026-11-29/](./full-review-2026-11-29/) | исходный снимок ревью 29.11 |
| [rescue-20261129/](./rescue-20261129/) | спасённый патч mini/fallback |
| [analysis/](./analysis/) | скрипты разбора логов |
| [планы/](./планы/) | недельные планы (ISO-неделя) |
| [архив/](./архив/) | история: старые планы и журналы, не действующие инструкции |
| [МАГНУМ-ОПУС.md](./МАГНУМ-ОПУС.md), [ОСТАТОК-HARNESS.md](./ОСТАТОК-HARNESS.md), [OVERNIGHT-MASTER-PLAN.md](./OVERNIGHT-MASTER-PLAN.md) | ранние мастер-план и бэклог (до PLAN-QUEUE), сохранены как история |

Прежний корневой `README.md` (описание сборки-снимка 29.11 со структурой `code/…`) заменён в `0.1.4.5`
(`W045-15`) и доступен в истории git.
