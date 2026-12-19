# ACCEPTANCE-EVIDENCE — Sqwidix v0.1.4.7 (внутр. `0.1.18`)

Ветка: `v0.1.4.0-work`.  
Коммиты волн:
- W1: `334d307` (`feat(0.1.4.7/W1): configurable subagent/loop limits and todo.updated event`)
- W2: `0b75a0b` (`feat(0.1.4.7/W2): expandable truncations, DecisionCard scroll/focus, CycleRightPane switcher`)
- W3: `74cd219` (`feat(0.1.4.7/W3): switch window to session thread after presets.apply`)
- Docs/queue: `eb35d25`

## Точечные локальные проверки
- Python:
  - `.venv/bin/pytest -q tests/test_v0147_w1_limits.py tests/test_limits.py tests/test_v0145_z2_session_loop.py` → `49 passed in 2.20s`
  - `.venv/bin/pytest -q tests/test_max_children_per_batch.py tests/test_protocol_contract.py tests/test_v0146_z2_children_events.py tests/test_sidecar_protocol.py` → `40 passed in 1.11s`
- Desktop:
  - `npm run typecheck` → `exit 0`
  - `npx vitest run tests/ui/context-xray.test.tsx tests/ui/cycle-plan-before-edit.test.tsx tests/ui/cycle-right-pane.test.tsx tests/ui/cycle-tool-folding.test.tsx tests/ui/offline-degradation.test.tsx tests/ui/phase2-real-cycle.test.tsx` → `6 passed (14 tests)`
  - `npx vitest run tests/ui/presets*.test.tsx tests/ui/cycle-presets.test.tsx` → `2 passed (10 tests)`
  - `npx playwright test --workers=1 e2e/mockups-visual.spec.ts -g "approve:|running:"` → `4 passed (10.2s)`
- Build & Guards:
  - `npm run build` (`verify-build.mjs`) → `ok`
  - `python3 scripts/unwired_guard.py` → `OK: 211 modules, 172 reachable from 16 entry points, 39 allowlisted, 0 errors.`
  - `./scripts/check-docs` → `0 errors`

## Осознанные границы
- `W047-13` (`presets.import --trust` в Desktop) отложен до контракта IPC 5 (расширение `bridge-contract.json`, нативный диалог выбора файла и отдельное ревью безопасности).
- `W047-14` (`EngineBadge.tsx`) оставлен: используется в `tests/ui/offline-degradation.test.tsx`.
- Полные сьюты выполняются в GitHub Actions CI на финальном SHA.
