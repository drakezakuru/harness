# 0.1.4.6 — фазы, зоны и волны реализации

**База:** `v0.1.4.0-work` @ коммит с этим планом (после закрытия `0.1.4.5`, `main` = `497d324`)
**Внутренняя версия:** `0.1.17` (тег `v0.1.4.6`, Electron-only Draft Release)
**Машинный источник:** `docs/sqwidix-v0.1.4.6/decisions.json` (**18** пунктов)
**Макеты-эталон:** `docs/sqwidix-v0.1.4.6/mockups/index.html` (одобрены владельцем 2026-12-15)

## Декомпозиция на непересекающиеся зоны (5 зон в 2 волнах + гейт D1)

| Волна | Зона / ветка | Пункты | Владение файлами |
|---|---|---|---|
| W1 | `Z1-CORE-PRESETS` (`impl/0.1.4.6-Z1-CORE-PRESETS`) | `W046-01`, `W046-02`, `W046-03` | `harness/src/harness/session_presets.py` (новый), `cli_presets.py` (новый), регистрация команды в `cli_extras.py`, `tui/chat_repl.py` (только `/preset` и `/checks`), `tests/test_v0146_z1_presets.py` |
| W1 | `Z2-CORE-CHILDREN` (`impl/0.1.4.6-Z2-CORE-CHILDREN`) | `W046-10` (ядро), `W046-14` (ядро) | `children.py`, `loop.py` (только эмиссия child-событий), `cycle_protocol.py` (схема событий), `subagent_registry.py`, `roles/local/*.md` (только новые поля встроенных ролей), `tests/test_v0146_z2_children_events.py`, `tests/test_v0146_z2_subagent_templates.py` |
| W1 | `Z3-DESKTOP-BRIDGE` (`impl/0.1.4.6-Z3-DESKTOP-BRIDGE`) | `W046-04` (IPC), `W046-10` (нормализатор), `W046-14` (IPC), `W046-05` (`cycle.start` без формы) | `harness-app/src/main/**`, `harness-app/src/preload/**`, `harness-app/src/shared/**`, `harness-app/src/renderer/api/**`, `harness-app/src/renderer/cycle/{reducer,store,types,connection,fake-core}.ts`, `harness-app/tests/{bridge*,ipc-contract,contract,electron-contract-parity}.test.ts`, `harness-app/tests/fake-core/**`, `harness-app/tests/fixtures/**` |
| W2 | `Z4-DESKTOP-SHELL` (`impl/0.1.4.6-Z4-DESKTOP-SHELL`) | `W046-05`, `W046-06`, `W046-07`, `W046-08`, `W046-09`, `W046-10` (UI), `W046-11`, `W046-12`, `W046-13`, `W046-15` | `harness-app/src/renderer/shell/**`, `renderer/cycle/components/**`, `renderer/cycle/presets.ts`, `renderer/styles/**`, `renderer/style.css`, `renderer/components/**` (иконки, аватары, кнопки, тумблер), `renderer/i18n/messages.ts` (ключи `shell.*`, `cycle.*`), `harness-app/e2e/shell-*.spec.ts` |
| W2 | `Z5-DESKTOP-SETTINGS-PRESETS` (`impl/0.1.4.6-Z5-SETTINGS-PRESETS`) | `W046-04` (UI), `W046-14` (UI), `W046-16`, `W046-17`, `W046-18` | `harness-app/src/renderer/settings/**`, `renderer/presets/**` (новый), `renderer/i18n/messages.ts` (ключи `settings.*`, `presets.*`), `harness-app/e2e/{mockups-visual,first-five-minutes,settings-*}.spec.ts`, `harness-app/e2e-electron/**`, `scripts/unwired-allowlist.json` |
| W3 | `D1-GATE` | Интеграция; бамп `0.1.16` → `0.1.17`; `CHANGELOG.md`; локальный гейт и CI; docs (`ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`, `WORK.md`); тег `v0.1.4.6`; Draft Release и его независимая проверка | `pyproject.toml` ×2, `__init__.py` ×2, `package.json`, `CHANGELOG.md`, `docs/sqwidix-v0.1.4.6/*`, `docs/PLAN-QUEUE.md` |

### Стыки зон

- Контракты 1–4 из [PLAN.md](./PLAN.md) фиксируются до старта W1, менять их может только D1 по согласованию.
- Z2 добавляет child-события, Z3 сразу пишет нормализатор и fake-core на те же имена. Тест Z3 гоняет записанный поток из фикстуры Z2 (`tests/fixtures/child-events.ndjson`), её копию Z3 кладёт в `harness-app/tests/fixtures/`.
- `messages.ts` делят Z4 и Z5 по префиксам ключей. Конфликт при слиянии решается объединением, без правки чужих ключей.
- Z4 удаляет `StartCard.tsx` и его тесты. Z5 убирает удалённые модули из allowlist только после слияния Z4.
- `W046-16`: визуальные спеки пишет Z5 в W2 параллельно с Z4. Сначала они проверяют fake-core-состояния по макетам, а зелёными становятся после слияния Z4. До этого спеки помечены `test.fixme` и снимаются в коммите слияния W2.

## Порядок слияния и проверки

1. W1 (`Z1`, `Z2`, `Z3`) — параллельно в отдельных worktree `/home/deck/.cache/sqwidix-v0140/w-0146-z{1,2,3}`. В worktree **не использовать `git stash`**.
   - Слияние: `Z2 → Z1 → Z3`. Z2 задаёт события и схему ролей, Z3 их читает.
   - После каждого слияния — точечный `pytest`, `vitest` для `main`/`cycle` и 5 guards.
2. W2 (`Z4`, `Z5`) — от вершины после W1.
   - После Z4: `typecheck`, `vitest`, `pnpm build` (entry < 320 kB), Playwright shell-спеки.
   - После Z5: снять `fixme`, пройти визуальные спеки 9 состояний × 2 темы и Electron e2e «первые 5 минут» на mock-провайдере, затем `unwired_guard`.
   - Ручная сверка с макетами в браузере: каждый экран рядом с `mockups/<экран>-<тема>.png`, расхождения — в `WORK.md`.
3. `D1-GATE`.
   - Бамп `0.1.17`, полный локальный гейт и CI (`acceptance.yml` 5/5 + `nightly.yml`).
   - В `ACCEPTANCE-EVIDENCE.md`: таблица «пункт → как проверено» и скриншоты реализации рядом с макетами (свои, не ZCode).
   - Docs-коммит, аннотированный тег `v0.1.4.6`, независимая проверка 8 вложений Draft Release.
   - Строка 14 в `docs/PLAN-QUEUE.md` → `done`. Затем по Q6 — fast-forward `main` (без force) и публикация `0.1.17`.
