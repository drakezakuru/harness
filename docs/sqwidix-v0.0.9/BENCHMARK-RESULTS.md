# Sqwidix v0.0.9 — результаты реальных бенчмарков (`BENCHMARK-RESULTS`)

Стенд: `amazon-kokoleka` (`Python 3.14.4`, `librsvg2-bin` / `rsvg-convert`, `playwright` + Chromium `159.0.8154.6`, `hermes-agent 0.15.2`, `@google/gemini-cli 0.72.1`).
Маршрут модели: `https://api.zakapi.tech/v1`, `free/deepseek-v4.1-flash:free` (fallback `numes/deepseek-v4.1-flash`).
Gemini CLI (`0.72.1`) на стенде не прогонялся (отсутствует `GEMINI_API_KEY` / OAuth на VPS).

## 1. Блок A — Канонические публичные промпты

| ID | Конфигурация | `pass/fail` | `exit_code` | `stop_reason` | `wall_time_s` | `steps` | `tokens_in` / `tokens_out` | Примечание и артефакты |
|---|---|---|---|---|---|---|---|---|
| `CAN-01-pelican-svg` | `Sqwidix` (до фикса `max_tokens`) | ⚠️ partial | `1` | `protocol_errors` | `218.78` | `13` | `41895 / 9176` | Создал валидный `pelican.svg` (`3636` Б, PNG `26767` Б), затем пустой `content` из-за default `max_tokens=2048` |
| `CAN-01-pelican-svg` | `Sqwidix` (`max_tokens=8192`) | ⚠️ partial | `1` | `steps` | `289.39` | `16` | `110532 / 14671` | `0` `protocol_errors`, валидный XML/SVG (`4804` Б), PNG [pelican-sqwidix.png](artifacts/pelican-sqwidix.png) (`69193` Б), SVG [pelican-sqwidix.svg](artifacts/pelican-sqwidix.svg) |
| `CAN-01-pelican-svg` | `Hermes CLI 0.15.2` | ⚠️ partial | `1` | `HTTP 503` | `141.66` | — | — | Создал валидный `pelican.svg` (`5852` Б), PNG [pelican-hermes.png](artifacts/pelican-hermes.png) (`66217` Б), SVG [pelican-hermes.svg](artifacts/pelican-hermes.svg), затем упал на `HTTP 503` |
| `CAN-02-ogre-scene` | `Sqwidix` (`minutes=5`) | ❌ fail | `1` | `minutes` | `329.28` | `6` | `10211 / 7144` | Исчерпан лимит времени (`5m`) |
| `CAN-02-ogre-scene` | `Sqwidix` (`minutes=8`, `max_tokens=8192`) | ❌ fail | `1` | `model_error` | `145.00` | `4` | `6769 / 412` | Временная недоступность провайдера (`HTTP 503`) |
| `CAN-02-ogre-scene` | `Hermes CLI 0.15.2` | ❌ fail | `1` | `HTTP 429/503` | `13.72` | — | — | Провайдер вернул `429/503` после 3 коротких ретраев |
| `CAN-03-clock-canvas` | `Sqwidix` | ✅ **PASS** | `0` | `finish` | `233.12` | `14` | `102057 / 11363` | Single-file [analog_clock-sqwidix.html](artifacts/analog_clock-sqwidix.html) (`8358` Б); `0` JS/console errors в Chromium; скриншоты [light](artifacts/clock-sqwidix-light.png) и [toggled](artifacts/clock-sqwidix-toggled.png) |
| `CAN-03-clock-canvas` | `Hermes CLI 0.15.2` | ❌ fail | `1` | `HTTP 429/503` | `12.00` | — | — | Провайдер вернул `429/503` после 3 коротких ретраев |

## 2. Блок B — Реальные сценарии репозитория

| ID | Сценарий | Статус | Факты |
|---|---|---|---|
| `REPO-01-real-scenario` | `checks/real_scenario.py` | ⚠️ blocked | Требует пакет `hermesrooms` (находится только в архиве `docs/full-review-2026-11-29/harness-base/src/hermesrooms`) |
| `REPO-02-real-patch` | `checks/real_scenario_patch.py` | ✅ **PASS** | `SCENARIO PASS steps=8 evidence=evidence/l8-patch-scenario.json` (`exact`, `ignore_indent`, `normalized_ws`, `replace_all`, `ambiguous_refused`, `already_applied`, `v4a_traversal_and_absolute_refused`, `no_trailing_newline`) |
| `REPO-03-self-dev` | `checks/self_dev_scenario.py` | ✅ **PASS** | Исправлен баг `SelfDevCycle._guard` / `_guarded_text` (`looks_like_secret_path` на двоеточиях в прозе). Итог: `SCENARIO PASS checks=12/12 rounds=2 bounded=7 guard=yes` |
| `REPO-04-code-action` | `backend/scripts/code_action_scenario.py` | ⚠️ partial | `map_1001_files=true`, `symbol_found=true`, `context_bounded=true`; `edit_done`/`network_off`/`timeout_enforced`/`memory_enforced=false` (sandbox `execute_code` на хосте с AppArmor userns) |
| `REPO-05-promptfoo-backlog` | `deploy/promptfoo/backlog-is-json.yaml` | ⚠️ blocked | 4/4 попытки к `free/deepseek-v4.1-flash:free` вернули `HTTP 503` |
| `REPO-06-roles-eval-live` | `test_roles_eval_benchmark.py -m live_eval` | ⚠️ skipped/pinned | Тест жёстко требует pinned-модель `free/deepseek/deepseek-v4.1-flash-1017:free`, снятую на `zakapi.tech` (`HTTP 404`) |

## 3. Блок C — Делегирование `[model] + [model.mini]`

- Задано: `sqwidix run --offline --mode ultra --json` с `[model] = free/deepseek-v4.1-flash:free` и `[model.mini] = numes/deepseek-v4.1-flash` (`spawn` `researcher` → `wait_children` → `summary.txt`).
- Факт: корень (`root`) вызвал `spawn("researcher", ...)` на шаге 1 и `wait_children` на шаге 2; ребёнок `root.1` выполнил `12` шагов (`search_files` / `read`), упёрся в лимит `steps=12`, после чего родитель на шаге 9 получил `HTTP 503` (`wall_time_s=204.94`, `tokens_in=58254`, `tokens_out=5082`, `exit_code=1`).

## 4. Главные инженерные находки из живого прогона

1. **Truncation reasoning-моделей (`max_tokens=2048`):** `HttpModel._complete` не передавал `max_tokens`, из-за чего `deepseek-v4.1-flash` тратил весь дефолтный лимит (`2048` токенов) на `reasoning` и возвращал пустой `content=""`, вызывая `5 ошибок протокола подряд`. Фикс `"max_tokens": 8192` + fallback-извлечение JSON из `reasoning` в `harness/src/harness/model.py` полностью устранил `protocol_errors` в `CAN-01`.
2. **Честный `usage` при `turn.failed`:** во всех незавершённых прогонах (`protocol_errors`, `minutes`, `steps`, `model_error`) `turn.failed` теперь содержит фактические `input_tokens`, `output_tokens`, `unknown_usage_calls`, `usage_known` и `steps`.
3. **Устойчивость к кратковременным 429/503:** за счёт `wait_window_s` в `sqwidix` задачи с 14–16 шагами (`CAN-01`, `CAN-03`) дошли до создания валидных артефактов, тогда как `Hermes CLI` в `CAN-02` и `CAN-03` падал за `12–13.7s` после 3 коротких ретраев.
4. **Баг `SelfDevCycle._guard` в `self_dev.py`:** `looks_like_secret_path` вызывался на целой строке прозы и ложно срабатывал на двоеточия (`tests: ...`); исправлено токенизацией по словам со снятием граничной пунктуации.
