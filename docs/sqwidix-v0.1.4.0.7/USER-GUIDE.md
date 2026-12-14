# Руководство пользователя Sqwidix v0.1.4.0.7 (`0.1.11`)

В релизе `v0.1.4.0.7` (внутренняя версия `0.1.11`) по решению владельца (**вариант A**, [decisions.json](./decisions.json)) **Electron оставлен единственным поддерживаемым десктопным приложением**, а Tauri/Rust Desktop (`harness-app/src-tauri/`) полностью удалён.

## Что изменилось для пользователя и разработчика

1. **Единый десктопный пакет — Electron (`.deb` x64 / arm64)**:
   - Из релиза выпускаются пакеты `Sqwidix-Electron-0.1.11-linux-x64.deb` и `Sqwidix-Electron-0.1.11-linux-arm64.deb`, соответствующие SBOM `*-deb.spdx.json`, подписанный файл контрольных сумм `SHA256SUMS` (`4` строки) + `SHA256SUMS.sigstore.json`, а также документация `ACCEPTANCE-EVIDENCE.md` и `USER-GUIDE.md` (всего `8` вложений).
   - Сборка и запуск для разработки в `harness-app/`:

```bash
cd harness-app
pnpm install --frozen-lockfile
pnpm typecheck
pnpm test
pnpm build
pnpm test:e2e
pnpm test:e2e:electron
```

2. **CLI и бэкенд без изменений пользовательских команд**:
   - Все существующие команды CLI (`sqwidix`, `swarmdeck-harness`, `sqwidix web`, `sqwidix cron`, `sqwidix backend`, `sqwidix doctor`) сохранены полностью.
   - Внутренняя изоляция процессов `rust_supervisor` (`harness/src/harness/rust_supervisor.rs` и `backend/scripts/h_rust_supervisor.rs`) сохранена как точечный системный Rust-модуль, компилируемый через `rustc` без Cargo и Tauri.

## См. также

- [decisions.json](./decisions.json)
- [PLAN.md](./PLAN.md)
- [PHASES.md](./PHASES.md)
- [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md)
- [WORK.md](./WORK.md)
