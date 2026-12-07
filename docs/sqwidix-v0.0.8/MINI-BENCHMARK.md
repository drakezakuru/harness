# Sqwidix v0.0.8 — сравнительный бенчмарк `[model.mini]` против Hermes и Gemini CLI

Дата замера: `2026-12-07` UTC  
Стенд: `amazon-kokoleka` (`ubuntu`, Python `3.14.4`, Node `v22.22.1`)  
Методика: [ОЦЕНКА-СУБАГЕНТОВ.md](../review/ОЦЕНКА-СУБАГЕНТОВ.md)

## Конфигурации

1. **Sqwidix `[model]`**: `sqwidix run --mode ultra --json`, модель `free/deepseek/deepseek-v4.1-flash-1017:free` (`https://api.zakapi.tech/v1`, ключ `0600` вне git).
2. **Sqwidix `[model]` + `[model.mini]`**: та же основная модель + `[model.mini]` на `free/deepseek/deepseek-v4.1-flash-1017:free` (доступны `spawn` / `wait_children`).
3. **Hermes CLI**: `hermes-agent 0.15.2` (`hermes chat -q ... -Q --yolo`), провайдер `custom`, `https://api.zakapi.tech/v1`, `free/deepseek/deepseek-v4.1-flash-1017:free`.
4. **Gemini CLI**: `@google/gemini-cli 0.72.1` на `/usr/bin/node v22.22.1`. При прогоне с локальной учёткой Google OAuth провайдер вернул `HTTP 403` (*This service has been disabled in this account...*), отдельный `GEMINI_API_KEY` на стенде не задан.

## Результаты на корпусе задач (`T1`–`T3`)

| Задача | Конфигурация | Итог проверки | Exit code | Время (с) | Токены / USD | Причина завершения |
|---|---|---|---|---|---|---|
| `T1-fix-bug` | Sqwidix `[model]` | FAIL | 1 | 130.53 | 0 / \$0.0 | `protocol_errors` |
| `T1-fix-bug` | Sqwidix `[model]+[model.mini]` | PASS | 1 | 161.65 | 0 / \$0.0 | `protocol_errors` |
| `T1-fix-bug` | Hermes CLI | PASS | 0 | 55.85 | n/a / \$0.0 | `ok` |
| `T2-research-summary` | Sqwidix `[model]` | PASS | 1 | 135.76 | 0 / \$0.0 | `steps` |
| `T2-research-summary` | Sqwidix `[model]+[model.mini]` | PASS | 0 | 177.28 | 0 / \$0.0 | `finish` |
| `T2-research-summary` | Hermes CLI | PASS | 0 | 35.96 | n/a / \$0.0 | `ok` |
| `T3-add-clamp` | Sqwidix `[model]` | PASS | 124 | 180.04 | 0 / \$0.0 | `timeout` |
| `T3-add-clamp` | Sqwidix `[model]+[model.mini]` | FAIL | 1 | 115.59 | 0 / \$0.0 | `steps` |
| `T3-add-clamp` | Hermes CLI | PASS | 0 | 67.51 | n/a / \$0.0 | `ok` |
| `T1`–`T3` | Gemini CLI `0.72.1` | BLOCKED | 1 | — | — | `HTTP 403` (OAuth отключён) |

## Выводы

- **Pass rate на проверяемом корпусе:** Hermes CLI `3/3` (`100%`, среднее `53.1s`), Sqwidix `[model]` `2/3` (`66.7%`, `T2`/`T3` исчерпали лимит шагов/времени после правки), Sqwidix `[model]+[model.mini]` `2/3` (`66.7%`, `T2` завершился штатным `finish` с `rc=0`, `T1` исправил код до `protocol_errors`), Gemini CLI заблокирован со стороны OAuth (`HTTP 403`).
- **Наблюдение по рассуждающей free-модели (`deepseek-v4.1-flash-1017:free`):** модель тратит значительную долю времени на `reasoning_tokens` (`130–180s` на задачу в Sqwidix при строгом JSON-протоколе действий) и в Sqwidix при free-тарифе отчитывает `cost_usd=0.0` (в `--json` при неуспешном `turn.failed` usage-счётчик равен `0`).
- **Рекомендация для `v0.0.8`:** использовать `free/deepseek/deepseek-v4.1-flash-1017:free` в `[model.mini]` для исследовательских и параллельных подзадач с запасом `limits.steps >= 15` и `limits.minutes >= 5`, а при необходимости жёсткого SLA по времени — назначать быструю non-reasoning модель на основной контур `[model]`.
