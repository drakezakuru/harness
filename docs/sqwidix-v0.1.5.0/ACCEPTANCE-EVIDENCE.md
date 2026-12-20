# Sqwidix v0.1.5.0 — Доказательства приёмки (`ACCEPTANCE-EVIDENCE.md`)

Внутренняя версия пакета: `0.1.50`  
Ветка: `v0.1.5.0-work` (база: `18a7ba7`)  
`loop.py`: **4 447 строк** (не увеличен).

## Локальные проверки

| Волна | Коммит | Проверки | Результат |
|---|---|---|---|
| W1 | `ce9a70a` | `pytest -q harness/tests/test_v0150_w1.py harness/tests/test_hermes_port.py` | **13 passed** |
| W1 | `ce9a70a` | `unwired_guard.py` / `rename_guard.py` / `check-docs` | **OK** (223 / 189 / 34 allowlisted) |
| W2 | `fdc67df` | `pytest -q harness/tests/test_v0150_w2.py` | **5 passed** |
| W2 | `fdc67df` | `unwired_guard.py` / `rename_guard.py` / `check-docs` | **OK** (233 / 200 / 33 allowlisted) |
| W3 | `346e88e` | `vitest run tests/v0150-w3.test.tsx` | **5 passed** (вкл. XSS/схему `ui_cards`) |
| W3 | `346e88e` | `npm run typecheck` / `npm run build` / `verify-build.mjs` | **OK** (entry JS 164.86 kB) |
| W3 | `346e88e` | `unwired_guard.py` / `rename_guard.py` | **OK** (234 / 202 / 32 allowlisted — **7/7** закрыто) |
| W4 | `c516989` | `playwright test e2e/studio-layout.spec.ts --workers=1` | **18 passed (41.9s)** |
| W4 | `c516989` | `playwright test e2e/mockups-visual.spec.ts --workers=1` | **21 passed (26.1s)** |
| W5 | `c516989` | `./scripts/check-docs --release-docs v0.1.5.0` | **OK** (0 errors, v0.1.4.6–v0.1.5.0 включены) |

## Allowlist (`scripts/unwired-allowlist.json`)

- Удалены (3/3): `harness.sqlite_store`, `harness.tool_registry`, `harness.role_router`.
- Подключены (4/4): `harness.secret_manager`, `harness.swarm_monitor`, `harness_remote.remote_mode`, `harness.ui_cards`.
- Оставлены по плану: `harness.tool_passport`, `harness.skills_kb`, `harness.distributed*`, серверные модули.

## Примечания по CI и релизу

- Публикация релиза и слияние в `main` выполняются **только после явного подтверждения владельца**.

## Гейт

- Гейт-SHA: `c516989`. `Sqwidix Acceptance Gate` run `50627739278`: **5/5 success** (`desktop-renderer` после rerun: `studio-quality-shift` «nine actual five-minute callbacks» — нестабильный тест на смоделированных часах; локально 3/3 прохода в изоляции, первый прогон падал по таймингу).
- Первый прогон `50626600357` (`fc96765`) упал: `secret_scan` (фикстуры тестов и запись `remote_mode.py`), классификация core/product и контракт wheel (`remote_host` → `host_mode_bridge`, `swarm_runtime`/`swarm_helpers` в продуктовые), тест сайдбара (`Running` вместо `Recent`). Исправлено в `c516989`.

## Не выполнено в 0.1.5.0 (честно, переносится)

- W4: миграция legacy `.ss-*` → `.sx-*` (149 селекторов в `settings.css`, 16 TSX) и упрощение пустого экрана Desktop. Выполнен только визуальный прогон.
- W3: единый Model Picker (Favorites/Recent/effort), режим «Код-ревью», Command Center, `Rewind` шага, addressable action blocks (`exit code`/`duration`/`worker ID`), выбор профиля и настраиваемый `Enter` непосредственно в `Composer` (есть только модуль `workProfiles.ts`), блок `Unread`/сворачиваемые `Pinned`/`Projects`, Electron e2e для новых карточек.
- W1/W2: модули добавлены как stdlib-хелперы с unit-тестами; глубокая интеграция в `loop.py`/CLI (вызовы из цикла) не выполнялась, чтобы не раздувать `loop.py`.
