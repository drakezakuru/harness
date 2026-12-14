# Журнал работ Sqwidix v0.1.4.3 (`0.1.14`)

**Дата:** 2026-12-14  
**Ветка:** `v0.1.4.0-work`  
**Финальный гейт-SHA кода:** `c449321`

## Хронология

1. **Инициализация (`7eca0bc`):** после закрытия `0.1.4.2` (`done`) создана декомпозиция [PHASES.md](./PHASES.md) (6 непересекающихся зон в 2 волнах + `D1-GATE`, все 19 пунктов из [decisions.json](./decisions.json); `S136-08` не включён без отдельного запроса владельца).
2. **Волна W1 (3 параллельных субагента в отдельных worktree):**
   - `Z1-LINUX-SANDBOX` (`3367df2`, 5 пунктов) — слита, `62 passed`.
   - `Z2-ACCEPTANCE-BOARD` (`f2797ec`, 4 пункта) — слита, `46 passed`.
   - `Z3-SHADOW-LEDGER-CRON` (`23277b3`, 4 пункта) — слита, `65 passed`.
3. **Волна W2 (3 параллельных субагента):**
   - `Z4-MEMORY` (`3a7c9e1`, 2 пункта) — слита, `34 passed`.
   - `Z6-MULTITAB-UI` (`55d0c21`, 2 пункта) — слита, `34 pytest passed`, `7 vitest passed`, `build-verify: ok`.
   - `Z5-PREFLIGHT-MASK` (`69a1ab5`, 2 пункта) — слита, `22 passed`.
4. **Гейт `D1-GATE` (`669252d` → `c449321`):**
   - Версия поднята `0.1.13` → `0.1.14`, обновлён `CHANGELOG.md`, локальные 4 guard'а + матрица 8/8 + `152 passed` + `harness-app` `typecheck`/`vitest`/`build` прошли с первого раза.
   - Первый прогон `acceptance.yml` `49361101814` дал `4/5` green + 1 Playwright-тест (`chat-scroll.spec.ts:80` из-за порядка фокуса `CheckpointRail` перед кнопкой «К последним»); исправлено в `c449321`.
   - Финальный CI на `c449321`: `acceptance.yml` `49363409193` — **5/5 job success** (`core-and-wheels`: `4379 passed, 1 skipped, 59 deselected` + `36` + `1` + `5` wheel; `server-and-pg`: `58` + `745`; `desktop-renderer`: `85/464 vitest` + `70 Playwright`; `desktop-native`: `3` Electron; `docs-and-guards`: green); `nightly.yml` `49363416572` (`scenario=http-502`) — **success**.
5. **Тег и Draft Release `v0.1.4.3`:**
   - Docs-only коммит `e1573a6` поверх `c449321`, аннотированный тег `v0.1.4.3`, `release-desktop.yml` `49365322956` — **success** (x64 + arm64 + sign + publish-release).
   - Независимая проверка Draft Release `v0.1.4.3`: `isDraft=true`, 8/8 вложений, `SHA256SUMS` (4 строки) `sha256sum --check --strict` 4/4 OK, `cosign verify-blob` `Verified OK`, DEB `0.1.14` arm64/amd64, `ACCEPTANCE-EVIDENCE.md` и `USER-GUIDE.md` `cmp -s` OK. Публикация не выполнялась. Версия закрыта (`done`).
