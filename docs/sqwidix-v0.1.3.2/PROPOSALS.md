# Предложения 0.1.3.2 — Codex CLI и Gemini CLI

**База разбора:** `2f3ccc2` (v0.1.3-work). **Дата:** 2026-12-11.
**Клоны:** codex `55616cb8eac4e7e05162eed041442bc3e6854fba`, gemini-cli `3b93d2adadb078e516eb71c51b97d5150ff05c15`
(оба Apache-2.0). Подробности — `AUDIT.md`.

Статусы: **take** — рекомендую взять; **skip** — не брать (с причиной); **ours-better** — у нас уже
лучше, изменение не нужно. `accepted`/`rejected` — решение владельца, не этого слота.
Правило A20 соблюдено: ни одно предложение не вводит лимитов по токенам; бюджеты — только время и шаги.
Лицензии: оба источника Apache-2.0, код не копируется — берутся идеи и проверенные константы.

## Сводная таблица

| id | область | изменение | риск | лицензия | источник | рекомендация |
|---|---|---|---|---|---|---|
| S132-01 | error-handling | Нормализовать невидимый контент перед решением «пустой финальный текст» | low | Apache-2.0 | gemini-cli `geminiChat.ts:1799-1814` | take |
| S132-02 | error-handling | Коды `thinking_only` и `blocked_by_finish_reason` вместо общего `empty_final`/`invalid_json` | low | Apache-2.0 | gemini-cli `geminiChat.ts:385-407`, `utils/constants.ts:20-40` | take |
| S132-03 | error-handling | Писать provider `response_id` в событие `protocol_error` | low | Apache-2.0 | codex `protocol/src/error.rs:127-137` | take |
| S132-04 | error-handling | Опциональный nudge-повтор на `empty_final` (по умолчанию off) | medium | Apache-2.0 | gemini-cli `geminiChat.ts:316-380,1170-1190` | take |
| S132-05 | approvals | «Второе мнение» read-only ревьюера при JEV 0.4–0.6, лимит 30 с | medium | Apache-2.0 | codex `core/src/guardian/*`, `ext/guardian-reviewer/src/lib.rs:95` | take |
| S132-06 | approvals | Декларативные правила `.harness/policy.toml` (allow/deny/ask) | medium | Apache-2.0 | gemini-cli `docs/reference/policy-engine.md` | take |
| S132-07 | approvals | Класс «только человек», неудовлетворимый JEV/авто-ревьюером | low | Apache-2.0 | codex `execpolicy-rules/src/decision.rs:9-19` | take |
| S132-08 | sandbox | Read-only подпути метаданных внутри workspace | — | Apache-2.0 | codex `WritableRoot`; gemini-cli `sandboxManager.ts:198-211` | ours-better |
| S132-09 | headless | `run --output-format json` — один финальный JSON-объект | low | Apache-2.0 | gemini-cli `output/json-formatter.ts:14-46` | take |
| S132-10 | headless | `run --ephemeral` — без файлов сессии | low | Apache-2.0 | codex `exec/src/cli.rs:72-73` | take |
| S132-11 | headless | `run --output-schema FILE` — JSON Schema финала | medium | Apache-2.0 | codex `exec/src/cli.rs:85-86` | skip |
| S132-12 | sessions | `/rewind` — разговор и/или файлы | medium | Apache-2.0 | gemini-cli `docs/cli/rewind.md` | take |
| S132-13 | sessions | Явный маркер усечения сохранённого наблюдения | low | Apache-2.0 | codex `rollout/src/policy.rs:14-30` | take |
| S132-14 | sessions | Сжатие старых транскриптов (gzip) по TTL | low | Apache-2.0 | codex `rollout/src/compression.rs:26` | skip |
| S132-15 | protocol | JSON-RPC 2.0 фасад поверх sidecar | high | Apache-2.0 | codex `app-server-protocol/src/rpc.rs:1-2` | skip |
| S132-16 | memory | Иерархия `AGENTS.md` (root→cwd, override, fallback) | medium | Apache-2.0 | codex `core/src/agents_md.rs:1-26` | take |
| S132-17 | memory | Бюджет байт на проектные инструкции (32 KiB) | — | Apache-2.0 | codex `config/src/config_toml.rs:76` | skip |
| S132-18 | interface | Токены в `/status` рядом с USD и шагами | low | Apache-2.0 | codex `/status`, `exec_events.rs:62-78` | take |
| S132-19 | error-handling | Класс «обрыв стрима» с отбрасыванием частичного текста | low | Apache-2.0 | codex `session/turn.rs:3551-3556` | ours-better |
| S132-20 | error-handling | Время повтора (UTC) при 429/Retry-After в консоль и handoff | low | Apache-2.0 | codex `responses_retry.rs:44-68` | take |
| S132-21 | approvals | Сессионный кэш «не спрашивать для команд с префиксом X» | low | Apache-2.0 | codex `approval_modal_exec.snap`, `with_cached_approval` | ours-better |
| S132-22 | sandbox | Маскирование `.env`/`.git` в песочнице | low | Apache-2.0 | gemini-cli `sandboxManager.ts:198-211` | ours-better |
| S132-23 | sandbox | bwrap `--unshare-all`/`--share-net` для инструментов | medium | Apache-2.0 | gemini-cli `bwrapArgsBuilder.ts:38-46` | skip |
| S132-24 | protocol | Предохранитель витков (MAX_TURNS=100) | low | Apache-2.0 | gemini-cli `core/src/core/client.ts:86` | ours-better |
| S132-25 | error-handling | Не ретраить семантические ошибки, только транспорт | low | Apache-2.0 | codex `responses_retry.rs:71-86` | ours-better |
| S132-26 | sessions | `/restore` через теневой git-репозиторий | medium | Apache-2.0 | gemini-cli `docs/cli/checkpointing.md` | ours-better |

Итого: **14 take**, **5 skip**, **7 ours-better**.

## Связь с `docs/harness/ИСТОЧНИКИ-ИДЕЙ.md`

Существующую таблицу не дублируем. Этот слот **подтверждает** уже записанные строки и
**расширяет** их предметно:

| Существующая строка | Чем подтверждается / что добавляется |
|---|---|
| «Остановка при мусоре вместо действия» (S) | Codex `ResponseIncomplete` и Gemini `InvalidStreamError` — тот же принцип: семантика ответа проверяется, мусор не исполняется (S132-19, S132-25) |
| «Предел шагов и отдельный финальный ход» (S) | Gemini `MAX_TURNS=100` — подтверждение, что предохранитель нужен; у нас он уже есть в `limits.steps` (S132-24) |
| «Чекпоинт каждые 10 шагов и `--resume`» (S) | Codex rollout+resume и Gemini `/resume` — подтверждение; добавляем `--ephemeral` (S132-10) и `/rewind` (S132-12) |
| «Parity-тест порта» (S) | Аналога у конкурентов не найдено — строка остаётся нашей (раздел 4.10 аудита) |
| «Дешёвый классификатор вместо вызова тяжёлой модели» (S) | Codex guardian — противоположный выбор (90 с, отдельная сессия); подтверждает нашу дешевизну и подсказывает «второе мнение» только для зоны 0.4–0.6 (S132-05) |
| «Сбой моста не ломает обычную работу» (S) | Gemini: правило, которое не компилируется, пропускается с ошибкой при старте; Codex: `None` → обычный флоу — оба ведут себя как наш JEV при сбое |

Новые строки для таблицы (если владелец примет соответствующие предложения): «Контекстный
nudge на пустой ответ» (S132-04, Gemini), «Правила allow/deny/ask файлом» (S132-06, Gemini),
«Класс только-человек» (S132-07, Codex), «Read-only подпути метаданных» (S132-08 — у нас уже
строже, строка-подтверждение), «Иерархия AGENTS.md» (S132-16, Codex).

---

## Take

### S132-01 — Нормализация невидимого контента

- **Проблема:** ответ модели, состоящий из zero-width символов или HTML-комментария, сейчас не
  считается пустым: `parse_action` делает только `.strip()` (`loop.py:89-92`), поэтому такой
  ответ падает в `invalid_json`, а не в `empty_final`. Диагностика K2 смешивает два разных класса.
- **Изменение:** перед проверкой на пустоту убрать `U+200B–U+200D`, `U+FEFF`, `U+200E`, `U+200F`
  и HTML-комментарии (циклом, как в источнике), затем `trim()`. Пусто после нормализации —
  `empty_final`; непусто — обычный разбор JSON.
- **Где:** `harness/src/harness/loop.py`, `parse_action` + `classify_reply`.
- **Риск:** low. Меняется только классификация, не строгость: действие по-прежнему не исполняется.
- **Источник:** gemini-cli `packages/core/src/core/geminiChat.ts:1799-1814`.

### S132-02 — Коды `thinking_only` и `blocked_by_finish_reason`

- **Проблема:** `finish_reason` мы уже пишем в `protocol_error` (`loop.py:1026-1028`), но код
  ошибки не отражает причину: ответ «только reasoning без текста» и ответ, заблокированный
  safety-фильтром, одинаково выглядят как `empty_final`. Для K2 нужна разбивка по причинам.
- **Изменение:** добавить коды `thinking_only` (в ответе только `<think>`/reasoning и
  `finish_reason=stop`) и `blocked_by_finish_reason` (safety/recitation/content_filter/other).
  `protocol_correction` получает отдельные подсказки; `session.jsonl` уже несёт `code` и
  `finish_reason`.
- **Где:** `loop.py` (`parse_action`, `protocol_correction`), `session.py` (без изменений схемы).
- **Риск:** low. Новые значения `code` — расширение, не замена.
- **Источник:** gemini-cli `geminiChat.ts:385-407`, `utils/constants.ts:20-40`.

### S132-03 — `response_id` в событии протокольной ошибки

- **Проблема:** при разборе K2 по журналу нельзя отличить «провайдер вернул пусто» от «наш
  парсер не справился», если у записи нет идентификатора ответа провайдера.
- **Изменение:** если провайдер отдаёт `response_id`/`id` запроса, писать его в `protocol_error`
  рядом с `finish_reason`; при отсутствии — `null`. Никаких новых запросов к провайдеру.
- **Где:** `loop.py` (запись ошибки), `model.py` (`ModelReply` — добавить необязательное поле).
- **Риск:** low. Поле опциональное, старые журналы читаются как раньше.
- **Источник:** codex `protocol/src/error.rs:127-137` (`ResponseIncompleteError { response_id,
  token_usage }`).

### S132-04 — Опциональный nudge-повтор на `empty_final`

- **Проблема:** сейчас пустой финальный текст — сразу ошибка протокола (+1 к счётчику, шаг
  засчитан). При `finish_reason=stop` это часто транзиентный сбой провайдера, и один повтор с
  явной подсказкой снял бы часть ошибок K2, не ослабляя проверку ответа.
- **Изменение:** конфиг `[protocol] empty_final_retries = 0` (по умолчанию **0** — поведение не
  меняется). При `1` — один повтор того же запроса, в конец `messages` добавляется system-строка
  «предыдущий ответ был пуст, верни ровно один JSON action/params», `system` не трогается (prefix
  cache). Счётчик ошибок протокола при повторе **не сбрасывается**: если повтор тоже пуст —
  ошибка фиксируется. K2 считается по строгому счётчику, поэтому включение опции не «улучшает»
  метрику задним числом.
- **Где:** `loop.py` (цикл хода), `config.py` (`[protocol]`), `model.py` (повтор без нового шага).
- **Риск:** medium: лишний вызов модели (деньги/время), новая секция конфига. Владелец решает,
  включать ли её в корпусе.
- **Источник:** gemini-cli `applyRetryNudge` (`geminiChat.ts:316-380`) и применение только на
  ретрае после `NO_RESPONSE_TEXT` (`geminiChat.ts:1170-1190`).

### S132-05 — «Второе мнение» при «почти-нет»

- **Проблема:** JEV — дешёвый классификатор (8 с, loopback). В зоне 0.4–0.6 он не уверен, и
  действие исполняется при сомнении до трёх раз подряд, и только потом блокируется
  (`КОНТРАКТ` раздел 4). Для разрушительных действий это слабое место.
- **Изменение:** при `p_no` в 0.4–0.6 **и** destructive-признаке действия — один вызов
  read-only ревьюера (роль `reviewer`, без права записи) с жёстким лимитом времени 30 с; вердикт
  и причина пишутся в `jev.log` как `second_opinion`. Пороги 0.6/0.4 не меняются, счётчик
  «почти-нет» не сбрасывается. Если ревьюер недоступен — поведение как при сбое моста
  (опасное блокируется).
- **Где:** `jev.py`, `loop.py` (точка вызова), `arbiter.py`/`reviewer.py` (переиспользовать
  read-only роль).
- **Риск:** medium: дополнительный вызов модели на редких действиях; таймаут-дисциплина.
- **Источник:** codex guardian — синхронный изолированный ревьюер с бюджетом и таймаутом 90 с
  (`core/src/guardian/*`, `ext/guardian-reviewer/src/lib.rs:95`). Мы берём идею, но с 30 с и без
  отдельной сессии.

### S132-06 — Декларативные правила `.harness/policy.toml`

- **Проблема:** сейчас «нельзя» задаётся только кодом (`secret_paths`, SAFETY-пол) и доверием
  sha256. Нельзя одним файлом сказать «`git push` всегда спрашивать», «`write` в `migrations/**`
  запрещать», «`web_fetch` на этот домен запрещать».
- **Изменение:** необязательный `.harness/policy.toml` с правилами
  `{ tool, args_prefix | args_regex, decision: allow|deny|ask, priority }`. Правила вычисляются
  **до** JEV; `deny` убирает действие из списка, предложенного модели в системном промпте;
  `ask` — принудительный человеческий вопрос; `allow` не отменяет SAFETY-пол и секреты.
  Шаблоны — только линейные (без lookaround/backref), длина ≤ 200 символов, число правил ≤ 100,
  компиляция при старте с ошибкой конфига.
- **Где:** новый `policy_rules.py`; точки — `loop.py` (перед JEV), `system_prompt` (список
  действий), `config.py`.
- **Риск:** medium: новая поверхность конфигурации и риск ReDoS; закрывается ограничениями выше.
- **Источник:** gemini-cli policy engine (`docs/reference/policy-engine.md`): `toolName`+`argsPattern`,
  `allow/deny/ask_user`, приоритеты; важная деталь — глобальный `deny` исключает инструмент из
  памяти модели.

### S132-07 — Класс «только человек»

- **Проблема:** жёсткие решения сейчас заданы только кодом (SAFETY-пол, `secret_paths`), а
  JEV-блок — единственный автоматический механизм. Нет способа объявить «этот класс действий
  всегда решает человек», не добавляя код.
- **Изменение:** в правилах S132-06 решение `human` (аналог codex `prompt-user`): запрос уходит
  владельцу всегда, JEV и второе мнение его не удовлетворяют; в non-interactive —
  `permission_required` и остановка (как сейчас для `_approval_block`).
- **Где:** `policy_rules.py`, `loop.py` (`_confirm`, `_approval_block`).
- **Риск:** low: уже есть путь `permission_required`/`secret_required`.
- **Источник:** codex `execpolicy-rules/src/decision.rs:9-19` — `PromptUser`: «Requires a fresh
  human decision, independent of the configured reviewer».

### S132-09 — `run --output-format json`

- **Проблема:** нашим скриптам нужно либо парсить JSONL, либо читать `handoff.json`. Простого
  «один объект на выходе», как у gemini, нет.
- **Изменение:** `--output-format text|json|jsonl` (по умолчанию `text`; `--json` — синоним
  `jsonl` для совместимости). `json` печатает один объект
  `{session_id, response, stats:{steps, usd, tokens_in, tokens_out, duration_s}, error, warnings}`;
  `response` — финальный текст, `error` — `{type, message, code}` при неуспехе.
- **Где:** `cli.py` (ветка вывода), `cli_parser.py`.
- **Риск:** low: аддитивно, `--json` не меняет поведение.
- **Источник:** gemini-cli `packages/core/src/output/json-formatter.ts:14-46`.

### S132-10 — `run --ephemeral`

- **Проблема:** корпусные и CI-прогоны оставляют сессии и чекпоинты; чистить их — ручная работа.
- **Изменение:** `--ephemeral` не создаёт каталог сессии, не пишет `checkpoint.json`,
  `session.jsonl`, `jev.log`; `handoff` для такой сессии отвечает «сессия эфемерная» с кодом 2.
  Отчёт всё равно печатается в stdout/`-o`.
- **Где:** `session.py` (no-op writer), `cli.py`, `handoff.py`.
- **Риск:** low: явный флаг, по умолчанию поведение прежнее.
- **Источник:** codex `exec/src/cli.rs:72-73` (`--ephemeral`: «Run without persisting session files
  to disk»).

### S132-12 — `/rewind` (разговор и/или файлы)

- **Проблема:** `/undo` откатывает только файлы. Если модель «уехала» в неверную ветку
  рассуждений, владельцу приходится начинать новую сессию и терять контекст.
- **Изменение:** `/rewind` показывает список шагов чекпоинта; выбор:
  «разговор+файлы» / «только разговор» / «только файлы». Файлы — через существующий
  `TurnCheckpointStore.undo` (receipts, blob-проверка); разговор — обрезка `messages` до шага.
  Перед откатом — подтверждение с числом файлов; после — запись `rewind` в `session.jsonl`.
- **Где:** `tui/chat_repl.py`, `patch.py`/`rewind.py`, `session.py`.
- **Риск:** medium: деструктивно для истории; защищается подтверждением и журналом.
- **Источник:** gemini-cli `docs/cli/rewind.md` (три варианта, preview числа файлов, работает
  сквозь компрессию).

### S132-13 — Маркер усечения сохранённого наблюдения

- **Проблема:** когда наблюдение уходит в артефакт, в `session.jsonl` остаётся хвост без явной
  пометки, что это хвост. Читатель журнала не знает, что данные усечены.
- **Изменение:** при сохранении усечённого наблюдения добавлять явный маркер
  `\n... вывод усечён для журнала; полный текст — artifacts/<файл> ...\n`. Маркер — часть
  записи, не часть контекста модели.
- **Где:** `session.py`/`loop.py` (`_done_step`), `tools.py` (вынос в артефакт).
- **Риск:** low: только текст записи.
- **Источник:** codex `rollout/src/policy.rs:14-30` (`PERSISTED_*_TRUNCATION_MARKER`).

### S132-16 — Иерархия `AGENTS.md`

- **Проблема:** мы не читаем `AGENTS.md` вообще. Проектные инструкции приходится класть в
  `harness.toml` или в память; совместимости с экосистемой (Codex, Cursor, многие репозитории)
  нет.
- **Изменение:** при старте задачи собирать `AGENTS.md` от корня проекта (маркер `.git`) вниз до
  cwd, плюс `AGENTS.override.md`; список fallback-имён — в конфиге. Содержимое идёт в системный
  промпт с явной пометкой «недоверенные инструкции проекта», после stable-префикса (не ломает
  кэш). Никаких байтовых лимитов (A20); при огромном файле — ссылка и первые строки, как с
  артефактами.
- **Где:** новый `project_docs.py`; `loop.py` (`system_prompt`), `config.py`.
- **Риск:** medium: рост промпта и риск prompt-injection из репозитория; закрывается пометкой
  untrusted и тем, что инструкции не могут расширить права.
- **Источник:** codex `core/src/agents_md.rs:1-26` (порядок, override, fallback, маркеры корня).

### S132-18 — Токены в `/status`

- **Проблема:** `/status` показывает USD и шаги, но не токены, хотя мы их считаем и отдаём в
  `turn.completed` (`cli.py:600-604`).
- **Изменение:** в `/status` и в `result`-объекте показывать `tokens_in`/`tokens_out` (и
  `cached`, если провайдер отдаёт). Это наблюдение, не лимит — A20 не затрагивается.
- **Где:** `tui/chat_repl.py` (`/status`), `cli.py` (итоговая строка).
- **Риск:** low.
- **Источник:** codex `/status` («show current session configuration and token usage») и
  `exec_events.rs:62-78`.

### S132-20 — Время повтора при 429

- **Проблема:** `Retry-After` мы учитываем в задержке (`model.py:129-136`), но в консоль и
  `handoff` попадает только факт ошибки. Владелец не знает, когда повторять.
- **Изменение:** при 429/quota с `Retry-After` писать в консоль и в `handoff.json`
  `retry_at` (UTC, секунды округлены вверх) и текст «повторить после …». Без секретов.
- **Где:** `model.py` (`ModelUnavailable`), `handoff.py`, `cli.py`.
- **Риск:** low.
- **Источник:** codex `core/src/responses_retry.rs:44-68` (`Try again at {retry_at}`).

---

## Skip

### S132-11 — `--output-schema`

JSON Schema финального ответа — полезно для автоматизации, но это новая поверхность валидации и
новая зависимость (jsonschema). В фокусе 0.1.4.0 — K2 и CAN-02; откладываем. Источник: codex
`exec/src/cli.rs:85-86`.

### S132-14 — Сжатие старых транскриптов

Диск не является узким местом (артефакты и так чистятся по TTL 7 дней), а gzip-чтение добавляет
ветку в `session.py`. Источник: codex `rollout/src/compression.rs:26` (`.zst`).

### S132-15 — JSON-RPC фасад

Двусторонний RPC поверх sidecar — отдельный продукт (типизированные схемы, TS-экспорт, версии).
Наш sidecar — односторонний JSONL, этого достаточно desktop-клиенту. Источник: codex
`app-server-protocol/src/rpc.rs:1-2`.

### S132-17 — Бюджет байт на проектные инструкции

`project_doc_max_bytes = 32 KiB` — прямое «влезь в N КБ», запрещённое A20. В S132-16 вместо
лимита — вынос в артефакт и ссылка. Источник: codex `config/src/config_toml.rs:76`.

### S132-23 — bwrap-изоляция инструментов

У нас нет shell-действия, а MCP-процессы уже запускаются с минимальным env, `cwd=/` и
executable через `/proc/self/fd` (`mcp_stdio.py:296-315`). bwrap требует установленного
bubblewrap и усложняет запуск; сеть уже закрыта `network_gate` + REPO-04. Источник: gemini-cli
`bwrapArgsBuilder.ts:38-46`.

---

## Ours-better

### S132-08 — Защита метаданных workspace

Codex защищает `.git`/`.codex` как read-only подпути внутри writable-root; Gemini маскирует
`.git`/`.env` в песочнице. У нас `secret_paths.json` уже содержит `.git` и `.harness` в
`vcs_and_config_components`, а также `harness.toml`, `harness-notify.toml`, `desktop.toml` в
`vcs_and_config_exact`; проверка применяется и на чтение, и на запись (`tools.py:269,362,388,402`).
Наш список шире — изменение не нужно.

### S132-19 — Обрыв стрима

Codex различает `ResponseIncomplete` и `Stream("stream closed before response.completed")` и не
исполняет частичный вывод. У нас это уже сделано на уровне модели: `_read_sse` поднимает `ModelUnavailable` с kind=`stream_truncated`, а
частичный текст **сознательно отбрасывается**, чтобы половина JSON не дошла до `parse_action`
(`model.py:251-300`). Менять нечего; можно добавить отдельный `stop_reason` в отчёт, если
понадобится различать обрыв и отказ модели.

### S132-21 — Кэш одобрений

Codex предлагает «Yes, and don't ask again for commands that start with X» и кэширует решения.
У нас есть `allow_session`/`allow_project` в cycle-протоколе (`cycle_protocol.py:26-27`) и
подтверждение в REPL; отдельный кэш по префиксу команды не нужен, пока нет shell-действия.

### S132-22 — Маскирование `.env`/`.git` в песочнице

У нас секреты закрыты на уровне инструментов (`secret_paths`, `redact`) и MCP-процессов
(минимальный env, отказ от пользовательского `env`). Маскирование в песочнице — следствие того,
что у конкурентов есть shell; нам не требуется.

### S132-24 — Предохранитель витков

Gemini ставит `MAX_TURNS = 100` в цикле. У нас предохранители — `limits.steps`,
`limits.max_depth=3`, `limits.max_children` и `hard_usd`; по решению владельца мягких лимитов по
умолчанию нет. Жёсткий «100 витков» противоречил бы решению «лимитов нет по умолчанию».

### S132-25 — Не ретраить семантические ошибки

Codex явно разделяет терминальные семантические ошибки и транспортные ретраи
(`is_terminal_sampling_outcome`, `responses_retry.rs:71-86`). У нас то же поведение: ошибка
протокола не ретраится, ретраится только транспорт (`loop.py:1017-1035`, `model.py:55-75`).
Фиксируем как «уже лучше/паритет» — менять нечего, можно добавить тест-инвариант.

### S132-26 — `/restore` через теневой git

Gemini делает снапшот всего проекта в `~/.gemini/history/<project_hash>` и пере-предлагает
tool call. Наш откат точнее: per-file receipts, проверка identity и содержимого
(`rewind.py`, `write_journal.py`), не требует git и не затирает чужие правки. Идею «пере-предложить
tool call» можно взять внутри S132-12, отдельный теневой репозиторий — нет.
