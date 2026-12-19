# 0.1.4.6 — что осталось (снимок 2026-12-16)

Ветка `v0.1.4.0-work` @ `c232fab` (W1 слита: Z2 `9d2ed02`, Z1 `3df144e`, стыки `167e869`, Z3 `c232fab`). Не запушено после `3ad34aa`.

## Висит (агенты могли не успеть — проверить `git -C <worktree> log c232fab..HEAD` и `status`)

1. **I1-INTEGRATION** — `/home/deck/.cache/sqwidix-v0140/w-0146-i1`, ветка `impl/0.1.4.6-I1-INTEGRATION`:
   - Python `harness-remote/src/harness_remote/desktop_contract.py` → контракт 4 (`{text, approval, phase, budget?, model?}`); сейчас **падают 15 тестов**: `test_desktop_bridge_protocol.py::test_cycle_start_requires_grant`, `::test_unknown_permission_rejected[*]`, `test_local_send_no_ssh.py::test_local_send_rejects_ssh_fields[*]`;
   - сверить argv `harness-app/src/main/core-catalog.ts` с реальными `cli_presets.py`/`cli_subagents.py` (коды выхода 2/3/4, `--json`), общая фикстура `core-catalog-argv.json`;
   - `engine_approval` в sidecar `start` (smart/always сейчас сводятся к ask);
   - поле `enabled` у шаблонов субагентов (ядро + `shared/subagents.ts`);
   - профиль LLM в `model` шаблона → маршрут ребёнка.
2. **Z4-DESKTOP-SHELL** — `w-0146-z4`, ветка `impl/0.1.4.6-Z4-DESKTOP-SHELL`: весь UI по макетам (W046-05..13, 15): убрать StartCard, composer с чипами, модалка полного доступа, лента без рамок, решения на месте composer, субагенты в ленте и правой панели, сайдбар, пустой экран, токены; обновить `tests/ui/phase2-real-cycle.test.tsx` (2 падают); слоты `presetCards`/`presetsGroup`/`onSavePreset`.
3. **Z5-SETTINGS-PRESETS** — `w-0146-z5`: настройки-режим, Субагенты + редактор, `renderer/presets/*` (SavePresetDialog, PresetCards, PresetsSidebarGroup), `e2e/mockups-visual.spec.ts` 9×2, `e2e-electron/first-five-minutes.spec.ts`, i18n, ленивые чанки.

Брифы зон: `/tmp/claude-1000/s/395563060280/scratchpad/brief-0146-common.md` (может пропасть — правила те же, что в `AGENTS.md` + PHASES.md).

## После зон

4. Слить I1 → Z4 → Z5; подключить компоненты пресетов Z5 в слоты Z4 (`StudioShell`); снять `test.fixme` в визуальных спеках; заменить временные аватары/иконки Z5 на `renderer/components/*` Z4.
5. Сверка с макетами (`mockups/*.png`) глазами; расхождения → WORK.md.
6. D1: бамп `0.1.16` → `0.1.17` (`harness-app/package.json`, оба `pyproject.toml` + `remote`-зависимости, оба `__init__.py`), CHANGELOG `## v0.1.4.6`; guards ×5; push → `acceptance.yml` 5/5 + `nightly.yml`.
7. `ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`, `WORK.md`; PLAN-QUEUE строка 14 → `in_progress`; тег `v0.1.4.6` на docs-коммите; `release-desktop.yml` → Draft; проверка: 8 вложений, `sha256sum --check --strict` 4/4, `cosign verify-blob --certificate-identity …release-desktop.yml@refs/tags/v0.1.4.6`, deb `0.1.17` (скрипт `debmeta.py` — ar/control.tar через Python), `cmp -s` 2/2.
8. Q6: ff `main` (без force) + `gh release edit v0.1.4.6 --draft=false --latest`; строка 14 → `done`.

## Хвосты, известные заранее

- ~~`loop.py`: для сессии из пресета при `--resume` пишется «прерван и возобновлён» — неточно.~~ Закрыто 19.12.2026: чекпоинт хранит блок `preset`, resume такой сессии пишет «Контекст этой сессии восстановлен из пресета …»; тест `tests/test_v0146_resume_preset_note.py`.
- Задачи N/M на реальном ядре считаются по субагентам (нет todo-события). Оставлено осознанно (19.12.2026): `todo.updated` — новое событие протокола (белый список `cycle_protocol.py`, паритет `normalizer.ts`/`desktop_contract.py`), которого нет в контрактах 1–4; пилюля помечает источник `tasks | subagents` (`reducer.ts::selectTaskProgress`) и не выдаёт субагентов за задачи движка.
- Импорт чужих пресетов (`--trust`) в Desktop не открыт — только CLI. Оставлено осознанно (19.12.2026): контракт IPC 4 — `presets.list|show|save|apply|delete`, импорта в нём нет; чужой пресет импортируется командой `sqwidix presets import` и применяется после просмотра (`apply --trust`).
