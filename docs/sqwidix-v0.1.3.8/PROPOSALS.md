# Предложения 0.1.3.8 — dsh и Hermes

**База разбора: 2f3ccc2 (v0.1.3-work).**

Слот `0.1.3.8` серии `0.1.3.2–0.1.3.9`; сборка принятых — в `0.1.4.0`
(`docs/sqwidix-v0.1.4.0/PLAN.md`). Ничего из этого файла не применяется в этом слоте.
Статусы `take | skip | ours-better` — рекомендация исследователя; `accepted/rejected` решает
владелец.

## Легенда источников

Атрибуция — в стиле `docs/harness/ИСТОЧНИКИ-ИДЕЙ.md`:

- **DSH** — DeepSeek Harness, `deepseek-ai/deepseek-harness`, commit `741a7ae`, MIT.
- **HE** — Hermes, `NousResearch/hermes-agent`, reverse-копия `hermes-reverse` (README
  закрепляет `f301e86`), MIT. Для идей, пришедших из линии v0.1.1, добавляется пометка
  **«исторический референс v0.1.1»**.
- **S** — свой опыт (в этом слоте не используется как источник новых идей).

Правило лицензий — как в серии: MIT позволяет перенос идей и кода с сохранением copyright
notice; код переносится только в `0.1.4.0`, не сейчас, и только с отметкой в заголовке файла.

## Сводка

| Статус | Сколько |
|---|---|
| `take` (взять) | 11 |
| `skip` (не брать) | 6 |
| `ours-better` (у нас лучше) | 8 |
| **Всего** | **25** |

## Таблица предложений

| id | область | изменение | риск | лицензия | источник | рекомендация |
|---|---|---|---|---|---|---|
| S138-01 | plugins/versions | Объявлять `engines` (совместимость с версией Sqwidix) в манифесте любого внешнего набора расширений (MCP-набор, hooks-пакет, commands-пакет, skills-pack); несовместимый — отказ с явным exact-version исключением | low | MIT | DSH (plugin-manager: `engines.dsh`, `version-exemptions`) | **take** |
| S138-02 | plugins/view | Единый `sqwidix plugins` (list/enable/disable/inspect) поверх MCP-серверов, hooks, команд и скиллов: имя, тип, enabled, sha256, путь; без установки кода и без сети | medium | MIT | DSH (plugin-manager: список/тумблеры/`inspect`) + HE (plugin gate) | **take** |
| S138-03 | plugins/capabilities | Capability-манифест внешнего пакета: `tools.override`, `network.egress`, `fs.write`, `hooks.install`; consent-гейт при установке, неизвестные capability отбрасываются fail-closed | medium | MIT | HE (исторический референс v0.1.1; `PluginContext` + capability ids) | **take** |
| S138-04 | plugins/index | Расширить индекс маркетплейса скиллов до общего индекса расширений: `kind = skill / mcp / hook / command`, версия, совместимость, иконка; сохранить HTTPS-only, обязательный sha256 и запрет cross-origin | medium | MIT | DSH (plugin index / Discover) + наш `skills_marketplace.py` | **take** |
| S138-05 | web/stream | Тонкая web-поверхность: SSE/WebSocket поток `status/review/steer` с `seq`+`epoch`, replay-окном и truncation watermark; без чата, без записи действий | medium | MIT | DSH (session-follow / `agent/assistant-stream`) + HE (TUI gateway replay ring) | **take** |
| S138-06 | web/auth | Токен в стартовом URL → подписанная cookie; pairing-код для второго браузера; `Secure` при HTTPS; Host/Origin fence; отказ от wildcard-bind | medium | MIT | DSH (web-app token/pairing) + HE (pairing store) | **take** |
| S138-07 | errors/retry | Политика ретраев на маршрут: exponential backoff + jitter, `maxRetries`, `retryableCodes`, `Retry-After`; сейчас в `model.py` фиксированный `retry_delay_s=1.0` | low | MIT | DSH (`dsh-llm-retry`, `ResolvedRetryPolicy`) | **take** |
| S138-08 | errors/empty | Пустой ответ (`finish=stop`, нет контента) — отдельный retryable-класс `EMPTY_RESPONSE`, не ошибка протокола и не штраф `K2` (уточняет `V131-P1`) | low | MIT | DSH (`llm-streaming.md`: EMPTY_RESPONSE) | **take** |
| S138-09 | cron | Локальный планировщик задач (off по умолчанию): подмножество RFC 5545 + IANA-зоны, at-most-once claim, `catch_up`, доставка `local`/`telegram`; лимиты только время/шаги (A20); реализация независимая, **не копировать AGPL-код `backend/swarmdeck/services/schedule.py`** | high | MIT (DSH/HE), AGPL-код не переносить | DSH (Host Schedule) + HE (cron scheduler) | **take** |
| S138-10 | docs/extensions | Таблица «куда добавлять поведение» (goal → mechanism) для наших точек расширения: `docs/harness/РАСШИРЕНИЯ.md`, сверяемая тестом с `ACTIONS`, хуками и командами | low | MIT | DSH (`architecture.md`: Where new behavior goes) | **take** |
| S138-11 | config/dump | `sqwidix config dump` (и `--dump-default-config`) с редакцией секретов и без сети; правило «неизвестный ключ — ошибка запуска» сохраняется | low | MIT | DSH (`--dump-config`/`--dump-default-config`) | **take** |
| S138-12 | memory/persistent | Файловая память между запусками `MEMORY.md`/`USER.md` с бюджетами, threat scan и frozen prompt snapshot | medium | MIT | HE (исторический референс v0.1.1; `STATE_AND_MEMORY.md`) | **skip** — противоречит решению владельца «памяти между запусками нет»; вернуться отдельным решением |
| S138-13 | gateway/http-api | OpenAI-совместимый HTTP API (`/v1/chat/completions`, `/v1/responses`, `/v1/runs` SSE) поверх харнесса | high | MIT | HE (исторический референс v0.1.1; `api_server.py`) | **skip** — у нас owner API + sidecar JSONL; API-ключ = root, RCE-риск (`SECURITY.md` §11) |
| S138-14 | security/in-process | Плагины исполняются in-process вне workspace sandbox, установка через pnpm, build-скрипты с approval | high | MIT | DSH (`plugin-manager`: Host code in-process) | **ours-better** — наш MCP stdio + allowlist + sha256 + redaction + `<untrusted_content>` уже fail-closed |
| S138-15 | tools/parallel | Режим `parallel` / `exclusive` на инструмент и барьеры порядка | medium | MIT | DSH (`ToolExecutionMode`) | **ours-better** — `tool_passport.BatchBarrierScheduler` уже параллелит `read_only && concurrent_safe` и сливает барьер перед мутациями, дешевле |
| S138-16 | session/log | Append-only журнал как единственный источник контекста + миграции поколений `vN→vN+1` | medium | MIT | DSH (session log, «model-visible means logged») | **ours-better** — `session.jsonl` v1 + `checkpoint.json` + `handoff.jsonl` проще; миграции при v1 не нужны |
| S138-17 | compaction | Компакция как capability seam с lease, `shadowedSeqs` и image-offload | medium | MIT | DSH (`compaction/start` → `summary` → `compaction/end`) | **ours-better** — маркер `[Old tool result content cleared]` + keep-5 + артефакт транскрипта: 84 строки против 285 строк документации и трёх событий |
| S138-18 | approvals/floors | Hardline floors (catastrophic commands) до любых bypass-режимов | low | MIT | HE (исторический референс v0.1.1; `approval_floors.py`) | **skip** — у нас нет shell; JEV + роли + подписи кликов/ввода уже покрывают опасные действия |
| S138-19 | skills/quarantine | Quarantine → scan → provenance lock при установке скиллов | medium | MIT | HE (исторический референс v0.1.1; skills hub) | **ours-better** — HTTPS-only + обязательный sha256 + запрет cross-origin + atomic write 0600 (`skills_marketplace.py`) |
| S138-20 | memory-engines/precedence | Правило «bundled > user > project» для движков памяти/контекста, чтобы рабочий каталог не подменял встроенный провайдер | low | MIT | HE (исторический референс v0.1.1; reversed discovery) | **skip** — у нас один движок, каталога провайдеров памяти нет |
| S138-21 | cli/headless | `--profile headless "job"` — одна сессия, финальный ответ, выход | low | MIT | DSH (headless profile) | **ours-better** — `sqwidix run` + JSONL-события + коды 0/1/2/4/130 + `--resume` |
| S138-22 | ui/hmr | Hot module reload конфигурации плагинов | high | MIT | DSH (`dsh-hmr`) | **skip** — короткоживущий CLI не выигрывает; риск дрейфа состояния |
| S138-23 | plugins/profiles | Профили = упорядоченные bundle-слои + patch по `id` строки + home/`--patch` оверлеи | high | MIT | DSH (profiles/bundles/patch layers) | **skip** — один `harness.toml` + явные ключи проще; слои дают неявный precedence |
| S138-24 | tools/spill | Порог результата → артефакт с превью и путём, чтобы большой вывод не съедал контекст | low | MIT | HE (spillover) + DSH (resultBudget) | **ours-better** — `LocalPort._budget` → `session.save_artifact` уже есть, плюс TTL 7 дней |
| S138-25 | session/handoff | Терминальная квитанция и resume после SIGKILL, `died/unknown` вместо выдуманного статуса | medium | MIT | HE (gateway crash recovery / delivery ledger) | **ours-better** — `handoff.jsonl` + `handoff.json` + «сессия занята» для живой попытки уже реализованы |

## Пояснения к `take`

- **S138-01/02/03/04** — это один кластер «плагины без установки произвольного кода».
  Порядок внедрения: сначала S138-02 (видимость), потом S138-01 (версии), потом S138-03
  (capabilities), потом S138-04 (индекс). Каждый шаг самостоятелен; вместе они дают
  «плагин-маркет» без dsh-риска in-process кода.
- **S138-05/06** — web-поверхность остаётся тонкой: только status/review/steer, без чата и
  без записи. Если владелец решит, что web не нужен, оба пункта снимаются без потерь для
  остального.
- **S138-07/08** — маленькие правки в `model.py`/`loop.py`; S138-08 уже согласуется с
  `V131-P1` («пустой ответ как отдельный класс»), dsh подтверждает формулировку.
- **S138-09** — единственный `high`. Причина: планировщик — новая поверхность с фоновыми
  запусками. Обязательные условия: off по умолчанию, at-most-once, лимиты только время/шаги
  (A20), отдельный журнал, никакого копирования AGPL-кода бэкенда. Решение владельца.
- **S138-10/11** — документация и диагностика; низкий риск, полезно сразу.

## Пояснения к `skip`

- **S138-12** и **S138-20** упираются в решение владельца «памяти между запусками нет».
  Если решение изменится, S138-12 возвращается как отдельный слот, а не как побочный эффект
  этого аудита.
- **S138-13** — HTTP API с агентом = RCE, если порт смотрит в сеть; Hermes сам пишет об этом
  в реестре рисков. Наш owner API и sidecar закрывают машинные сценарии.
- **S138-18** — floors полезны там, где есть shell; у нас его нет.
- **S138-22/23** — сложность dsh-композиции не окупается для одного CLI-бинаря.

## Пояснения к `ours-better`

- **S138-14** — не «идея плохая», а «мы уже безопаснее»: наш MCP/hooks/commands-слой
  отказывает по умолчанию, dsh — доверяет коду плагина после загрузки.
- **S138-15/16/17/24/25** — у нас есть более дешёвые эквиваленты; переносить чужую
  реализацию нет смысла, но стоит держать их как эталон при ревью наших модулей.
- **S138-19** — наш маркетплейс строже: без sha256 установка невозможна, cross-origin
  запрещён, запись atomic 0600.
- **S138-21** — наш headless-путь богаче: JSONL-события, коды выхода, resume, handoff.

## Что сознательно не предлагается

| Идея | Откуда | Почему нет |
|---|---|---|
| Лимиты по токенам / `max_output_tokens` в промптах и проверках | DSH (компакция, retry), HE (компрессор) | A20: ограничивают только время и шаги |
| In-process плагины с полным доступом | DSH | несовместимо с нашей моделью границ |
| SQLite-состояние и FTS5-поиск в ядре | HE | файла сессии и `sessions`/`code-search` достаточно; отдельное решение при необходимости |
| Gateway на chat-платформы | HE | отдельный продукт; у нас Telegram-уведомления |
| Computer-use / code kernel | DSH/HE | нет shell по T30/T-32; arbitrary Python = RCE |
| HMR и профили-слои | DSH | сложность без выигрыша для CLI |

## Проверка

`proposals.json` — машинная копия таблицы; проверено `python3 -m json.tool`.
