# Sqwidix v0.0.5 — статус готовности к релизу

**Состояние на 2026-12-06 10:08 UTC.** Все технические гейты v0.0.5 пройдены на ветке `v0.0.5-work`. Полные факты — [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md).

## Закрыто

- **WS1–WS5**: fast-path (A/B native и QEMU TCG), единый `live_provider.py`, совместимость `0.0.2–0.0.4`, upgrade `0.0.4→0.0.5`, x64/arm64 пакеты и SPDX, offline Python 2393 passed, wheel 5/5, Vitest 411, Rust 27, 4 guard.
- **10+10 GUI export/rewind и холодный старт** (`amazon-kokoleka`, 2026-12-05 19:27–19:30Z): `test-e2e-tauri.mjs` passed, холодный старт 352 мс, JSON/MD/rewind-points p50 619/639/500 мс, 0 ошибок `CLI exceeded its deadline`.
- **Сбои провайдера в GUI** (`429`, `502`, `401`, `timeout`, отсутствующий ключ): понятный текст, проект не изменён, ложного «успеха» нет.
- **Полный live-цикл в установленном GUI на чистой Ubuntu 26.04** (гость `sqwidix-p3-manual-wdYUSYq1`, выполнен агентом по разрешению владельца, 2026-12-06 09:51–10:07Z): `Test model` (`HTTP 200`), `Save model`, цикл `c-7f45e2e1-8228-45b8-a46e-b95094eb0d04` (план + 3 подтверждения), `rewind #2` (`beta`, `f44e64e7…`), экспорты MD/JSON (`0600`), диагностика (`0600`), `dpkg -r sqwidix` с сохранением всех данных.
- **CI `release-desktop.yml` (`47560681748`)**: `x64`, `arm64`, `sign` (keyless Sigstore) — **success**; `sha256sum -c` **14/14 OK**; `cosign verify-blob` (keyless OIDC) — **Verified OK**.
- **Локальный архив `out/` и `proof/`**: `/home/deck/.local/share/sqwidix-v005-archive/` (`14/14 OK`) и CI-артефакты `/home/deck/.local/share/sqwidix-v005-archive/ci-47560681748/` (`14/14 OK`).

## Ограничения и заметки

- **`arm64`**: собран и проверен в CI и локально, но на реальном arm-хосте не устанавливался («собран, не установлен»).
- **`nightly-v004.yml`** (`47560686395`, `47633605688`): `http-502` **success**; `live` нестабилен на free-маршруте `free/deepseek/deepseek-v4.1-flash-1017:free` (`V5-BUG-02`), при этом прямой live на `amazon-kokoleka` (15:41:33Z) и live-цикл в GUI в госте (09:51–10:07Z) прошли.
- **WS6**: выполнен агентом в гостевой GUI-сессии по разрешению владельца; отдельный человек-оператор не привлекался.
