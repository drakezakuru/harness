# Sqwidix v0.1.4.0.5 — матрица приёмки

**Статус:** все 4 зоны слиты в `v0.1.4.0-work`; гейт D1 на финальном SHA `3253507`
(внутренняя версия `0.1.9`). Приёмка v0.1.4.0.4 —
[../sqwidix-v0.1.4.0.4/ACCEPTANCE-EVIDENCE.md](../sqwidix-v0.1.4.0.4/ACCEPTANCE-EVIDENCE.md).

## Зоны и пункты

| Фаза | Зона | Что принято | Доказательство |
|---|---|---|---|
| W1 | `U1-CONVERSATION-TABS` (`S134-15`) | 8 read-only вкладок осмотра разговора (`files`, `commits`, `planner`, `terminal`, `browser`, `usage`, `project`, `tasklist`) с RU/EN метками, ARIA-навигацией, строгим plain-text отображением без утечки приватных полей `app.info`, lazy-чанк `ConversationTabsPanel` (`index.js` < 500 кБ), bounded split `30%`–`65%` (`>=360px` / `>=320px`) для pointer и клавиатуры. | `e0cc197` + `62eba0b`; Vitest `conversation-tabs.test.tsx` (7/7), полный Vitest 84/446 + Playwright 71/71 в CI |
| W1 | `W1-WEB-AUTH` (`S138-06`) | `harness_remote/web_auth.py`: отказ от wildcard-bind (`0.0.0.0`, `::`, `*`), одноразовый bootstrap URL-токен → HMAC-SHA256 подписанная `HttpOnly`/`SameSite=Lax` cookie (`Secure` на HTTPS / доверенном `X-Forwarded-Proto: https`), `PairingStore` (опц. `0600`, TTL, max attempts + rate-limit), строгий `Host`/`Origin` fence и `WebAuthGate`. | `647d12a`; `test_web_auth.py` (38 passed) |
| W1 | `W2-WEB-STREAM` (`S138-05`) | `harness_remote/web_stream.py`: контракт тонкой поверхности (`status`/`review`/`steer` без чата и записи), `ReplayRing` с `(epoch, seq)` и `truncation_watermark` (явные события `truncated`/`resync_required`), SSE-кодек и чистый stdlib RFC 6455 WebSocket-кодек с ранним отсечением oversize-кадров. | `c0e072c`; `test_web_stream.py` (27 passed) |
| W2 | `I1-WEB-GATEWAY` (`S138-05` + `S138-06`) | `harness_remote/web_gateway.py` + `sqwidix web` в `cli_plugins.py` / `pyproject.toml`: интеграция `WebAuthGate` + `WebStreamBroker` в тонкий stdlib HTTP/SSE/WS шлюз со строгим CSP (`default-src 'none'; script-src 'none'`), pairing endpoints (`/api/pair/create`, `/api/pair/redeem`), live SSE (`/api/stream`), RFC 6455 WS (`/api/ws`), блокировкой `chat`/`write`/`exec` и отказом от wildcard bind до открытия сокета. | `edd2337` + `3253507`; 145 целевых + полный `core-and-wheels` в CI |

## Гейт на финальном SHA `3253507`

| Проверка | Результат |
|---|---|
| `acceptance.yml` (`49254778626`) — `core-and-wheels` | **success**: `3809 passed, 1 skipped` (`docker daemon not available`), `59 deselected`; `36 passed`; `1 passed` (`browser_artifacts`); `Minimal CLI static surface matched`; `Wheel acceptance: 5 tests executed, no skips` |
| `acceptance.yml` (`49254778626`) — `server-and-pg` | **success**: `58 passed` (`server_deps`) + `745 passed` (`backend` + Alembic PG roundtrip `upgrade` → `downgrade 0103` → `upgrade`) |
| `acceptance.yml` (`49254778626`) — `desktop-renderer` | **success**: `typecheck` + `build` + **84 files / 446 vitest passed** + **71 Playwright E2E passed** |
| `acceptance.yml` (`49254778626`) — `desktop-native` | **success**: Rust tests **27 passed** (`10+5+3+5+2+2`), Electron E2E **3 passed**, Tauri native E2E **passed** |
| `acceptance.yml` (`49254778626`) — `docs-and-guards` + локальные guard | **success**: `check-docs` 0 errors, `gen_secret_paths` 0, `secret_scan` `185/0` (`4879 scanned`), `rename_guard` `480 files` + `4 tests OK` |
| `nightly.yml` (`49254779259`, `scenario=http-502`) | **success** (отдельный live CAN-корпус на `0.1.4.0.5` не перезапускался по явному указанию владельца идти без долгих прогонов) |

## Проверка Draft Release

Workflow `release-desktop.yml` по тегу `v0.1.4.0.5` собирает x64/arm64, подписывает `SHA256SUMS` (14 строк) через `cosign` и создаёт черновик (18 вложений: 16 артефактов сборки + 2 документа). Независимая проверка вложений (скачивание, `sha256sum --check --strict`, `cosign verify-blob`, версии `0.1.9` в DEB/AppImage/AppStream, побайтовое совпадение docs с тегом) выполняется и фиксируется в [WORK.md](./WORK.md).

Публикация — отдельное решение владельца и в DoD сборки не входит.
