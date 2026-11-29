# Agent Brief 03 — Google Antigravity App (`/home/deck/Desktop/reversea/antigravity-re`)

## Роль субагента
`Swarm Orchestration & Security Boundary Specialist`

## Источники (уже локально)
- `/home/deck/Desktop/reversea/antigravity-re/REPORT.md`
- `/home/deck/Desktop/reversea/antigravity-re/PROTO-AUDIT-REPORT.md`
- `/home/deck/Desktop/reversea/antigravity-re/UI-SWARM-REPORT.md`
- `/home/deck/Desktop/reversea/antigravity-re/GO-LS-REPORT.md`

## Что именно разобрать и как перенести
1. **Трёхуровневый Native Swarm:**
   - `native_swarm` (координатор + воркеры на общей доске сообщений `post_message` / `read_board`, изолированные контексты).
   - `swarm_monitor` (cron-сторож застоя: отслеживает `state`, `wake_mode`, `last_read_seq`, `last_post_seq` и пинает застрявшего воркера).
   - `swarm_narrator` (атомарная генерация `view.json` / `view.html` для панели Overview в UI).
   - Сравни с нашим `controller/autopilot.py` и `backend/swarmdeck/`, предложи добавление stall-monitor и narrator-view в `harness-app`.
2. **Безопасность локального моста (Rust/Tauri <-> CLI):**
   - В Antigravity секреты не попадают в argv (передача через `stdin` или `env`, loopback-only, pinned cert).
   - Проведи аудит `harness-app/src-tauri/src/{bridge.rs,runner.rs}` на соответствие этим правилам (пароль владельца уже в env; проверь, не утекает ли что-то в логи/ошибки).
3. **Cron Sidecars & Automations:**
   - Изучи `automation` sidecar (`schedule` + `new-conversation`) и опиши, как подключить фоновые расписания в `harness`.

## Критерий готовности
- Спецификация в `docs/ports/antigravity-port-spec.md`.
- Доработка stall-watcher для нашего роя с unit-тестами.
