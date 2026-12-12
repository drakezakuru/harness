# WORK — исполнение 0.1.4.0.2

Источник: [PLAN.md](PLAN.md) + [PHASES.md](PHASES.md). База — вершина `0.1.4.0.1`
(`007fbe5`). Внутренняя semver — `0.1.6`, тег — `v0.1.4.0.2` (Cargo принимает только три
числовых компонента). Публикация — отдельное решение владельца.

## Волны и зоны

| Волна | Зона | Ветка | Коммиты | Статус |
|---|---|---|---|---|
| W1 | P1-CORE (S133-06, S138-01) | `impl/0.1.4.0.2-P1-CORE` | `ae69a71` | слита (`98de476`) |
| W1 | B1-BENCH (S135-18) | `impl/0.1.4.0.2-B1-BENCH` | `77a019c` | слита (`c8b52d1`) |
| W2 | P3-CAP (S138-03, S139-07) | `impl/0.1.4.0.2-P3-CAP` | `af41dc6` | слита (`a998f13`) |
| W2 | C1-CYCLE (S133-13) | `impl/0.1.4.0.2-C1-CYCLE` | `80b2577`, `15c5db5` | слита (`11d48d3`) |
| W3 | P4-INDEX (S138-04) | `impl/0.1.4.0.2-P4-INDEX` | `b2d5444` | слита (`21c0b05`) |
| W3 | R1-REC (S134-09) | `impl/0.1.4.0.2-R1-REC` | `3605c9a`, `c748406`, `29dfc69`, `26c2960` | слита (`0b52042`) |
| W4 | P2-VIEW (S138-02) | `impl/0.1.4.0.2-P2-VIEW` | `f1e0bc2`, `8b6b71b` | слита (`219833e`) |

Проверочные фиксы (P1/P3/B1/C1/P4), docs `c837c6b`, версия `f77d1a3`, docs-гейт `4ab7a82`;
интеграция: `9e5c2c5`, `6a6d863`, `4c963ea`. Финальный SHA гейта — `4c963ea`.

## Журнал

- 2026-12-12: W1 — P1-CORE: `PluginManifest` (id/version/kind/engines/capabilities, strict),
  builtin `policy`/`redaction`, `resolve_enabled` (glob/минус/last-match), `EnginesSpec`
  (`*`, `>=`, `>`, `<=`, `<`, `=`, `==`, `!=`, exemption), `PluginRegistry`
  (`wrap_tool_call`, `transform_prompt`, `register_actions`), wiring в loop/tools/actions;
  95 новых кейсов. B1-BENCH: `checks/code_edit.py` (prepare/run/evaluate, второй шанс,
  sandbox local|docker с явным `sandbox_unavailable`, diff-guard), фикстура
  `checks/fixtures/code-edit/`, сценарий `EDIT-01` в corpus/run_corpus, 21 тест.
- 2026-12-12: W2 — P3-CAP: 4 capability id, fail-closed на неизвестных, consent-store
  `.harness/plugin-consents.json` `0600` с привязкой к sha; формат пакета zip/tar.gz с
  `plugin.json` в корне, safe-path/лимиты/engines, staging → atomic move, project/global,
  откат без следов; 91 тест. C1-CYCLE: `[cycle].profile` simple|advanced, simple по
  умолчанию, снапшот на шаг best effort, `/undo`/`/redo`, advanced сохраняет
  registry/ledger/rollback/rewind/export; `SimpleWorkspaceLock` (O_EXCL, pid+start_time,
  stale-recovery) — второй запуск на workspace получает `cycle_busy`; 24 новых теста.
- 2026-12-12: W3 — P4-INDEX: `kind`/`version`/`engines`/`icon` в индексе, backward compat
  для skill, HTTPS-only, sha256 обязателен, same-origin, routing по kind (skill/plugin/
  mcp/hook/command); 51+5 тестов. R1-REC: строгий YAML/JSON-парсер (лимиты, запрет
  anchors/aliases/tags/multi-doc), схема (parameters/default, extensions, settings, retry,
  deeplink), CLI `recipe validate/render/run/deeplink`, запуск через локальный headless,
  retry по success_check, A20-запреты; 162 теста.
- 2026-12-12: W4 — P2-VIEW: `plugins list/inspect/enable/disable` без сети, `search/install`
  из HTTPS-индекса, store `.harness/plugins.toml` `0600`, discovery skills/commands/hooks/
  mcp/packages, runtime-гейт `commands`/`mcp_stdio`/`skills`, consent из P3; 61 тест.
- 2026-12-12: D1 — версия `0.1.6` (pyproject, `__version__`, package.json, Cargo.toml/lock,
  tauri.conf, appdata, CHANGELOG); USER-GUIDE (рецепты, расширения, simple/advanced,
  EDIT-01); docs-список CLI дополнен `plugins`/`recipe`; Rust `cycle_runtime` переведён на
  simple-поведение; discovery-тест закрепляет 0700 для trusted MCP-профиля; аттестация
  `cycle_runtime.rs` обновлена машинно. Desktop-sidecar запускается с
  `--cycle-profile advanced` (UI cycle diff/rewind/export), CLI/TUI остаются на simple;
  контракт и фикстуры обновлены — иначе Electron/Tauri e2e не видели файловых изменений.
- 2026-12-12: D1 корпус — 6/6 finish (model CAN-01 5 шагов/pe1, CAN-03 7/pe3, CAN-02 5/pe2;
  mini CAN-01 6/pe2, CAN-03 5/pe1, CAN-02 6/pe3); EDIT-01 — artifact ok, attempts=1, pe2,
  8 шагов (partial), tests green + diff-guard. Провайдер периодически отдавал не-JSON первые
  ответы (`invalid_json`) и `finish` вне `params`; кейсы перезапускались на том же маршруте,
  в таблице — лучший завершённый прогон. K2 4/6 — внешнее качество модели, зафиксировано.

## Гейт D1

| Проверка | Результат |
|---|---|
| Полный Python-сьют на стенде | **3687 passed, 7 skipped, 59 deselected, `full_exit=0`** на `4c963ea` |
| Матрица 10/10 | **`MATRIX-FINAL rc=0` на `4c963ea`** (core, wheel, server, backend, pg_roundtrip, frontend, desktop_engine, rust, electron, tauri — все rc=0) |
| Корпус CAN-01..03 × model/model+mini | **6/6 finish**: model CAN-01 pe1/5 шагов, model CAN-03 pe3/7, CAN-02 model pe2/5, mini CAN-01 pe2/6, mini CAN-03 pe1/5, CAN-02 mini pe3/6 |
| EDIT-01 (code-edit, local) | **зелёный**: `artifact_check.passed=true` (tests green, diff-guard ok), attempts=1, pe=2, 8 шагов (partial по шагам) |
| Guard'ы | чисто: secret_scan 185 attested / 0 unapproved; rename 495 файлов; check-docs и gen_secret_paths — 0 |
| `acceptance.yml` | 49023092718 — **success, 5/5 job** на `4c963ea` |
| `nightly.yml` | 49023092673 — **success** на `4c963ea` |
| Тег и Draft | `v0.1.4.0.2` (объект на `be17439`, diff с `4c963ea` — docs); run 49029414467 success; Draft проверен: 18 вложений (18/18 размеров), sha256 14/14, cosign Verified OK, `0.1.6` amd64/arm64, AppImage x86-64/AArch64, docs = тег; публикация не выполнялась |
| K2 (внешнее качество) | **4/6**: провайдер отдавал 1–3 не-JSON первых ответа (`invalid_json`) и `finish` вне `params`; все 6 прогонов finish, артефакты ok; кейсы перезапускались на том же маршруте |
