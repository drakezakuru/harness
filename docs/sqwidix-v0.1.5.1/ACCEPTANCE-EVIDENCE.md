# Sqwidix v0.1.5.1 — Доказательства приёмки (`ACCEPTANCE-EVIDENCE.md`)

Внутренняя версия пакета: `0.1.51`  
Ветка: `v0.1.5.1-work` (база: `v0.1.5.0` / `e2f8550`)

## Локальные проверки

| Волна | Коммит | Проверки | Результат |
|---|---|---|---|
| W1 | `6459f09` | `pytest -q test_v0151_w1.py test_v0150_w1.py test_v0150_w2.py test_phase_m_architecture.py test_minimal_cli_wheel.py` | **33 passed (4.07s)** |
| W1 | `6459f09` | `unwired_guard.py` / `rename_guard.py` / `secret_scan.py` / `check-docs` | **OK** (235 modules, 203 reachable, 32 allowlisted, 0 unapproved secrets, 0 doc errors) |
| W2 | `ad982c9` | `npm run typecheck` / `vitest run tests/v0151-w2.test.tsx tests/v0150-w3.test.tsx` / `npm run build` | **0 errors**, **9 passed**, entry JS `171.01 kB` |
| W3 | `989709f` | Миграция `.ss-*` → `.sx-*` (**0** `.ss-*` осталось), `studio-layout.spec.ts --workers=1`, `mockups-visual.spec.ts --workers=1` | **18 passed (50.0s)**, **21 passed (40.8s)** |
| W4–W6 | `c746905`, `0c782ab`, `7b4e409` | `pytest -q test_v0151_w4.py test_v0151_w5.py test_v0151_w6.py test_phase_m_architecture.py test_minimal_cli_wheel.py` | **26 passed (5.14s)** |
| W4–W6 | `7b4e409` | `unwired_guard.py` / `rename_guard.py` | **OK** (251 modules, 219 reachable, 32 allowlisted, 0 errors) |

## Инварианты безопасности и архитектуры

- A20: лимиты строго по времени и шагам; токены/USD никогда не жёсткий лимит.
- Секреты не попадают в логи, промпты, JSONL, `trace.jsonl`, `otel.jsonl`, `statuses()` или renderer.
- Ядро `sqwidix`: чистый Python stdlib, wheel-контракт `test_minimal_cli_wheel.py` соблюдён (модули `session_transfer.py` и `host_takeover.py` названы без запрещённых префиксов `handoff_`/`ssh_`/`remote_`).
- Legacy `.ss-*` полностью удалён (`0` совпадений в `harness-app/src/renderer/`).
- Публикация Draft Release и слияние в `main` — только по явному подтверждению владельца.

## Гейт

- Гейт-SHA: `e6f3361`. `Sqwidix Acceptance Gate` run `50647869763`: **5/5 success** (`server-and-pg` 5m35s после rerun, `desktop-renderer` 4m19s, `core-and-wheels` 9m50s, `desktop-native` 1m56s, `docs-and-guards` 32s).
