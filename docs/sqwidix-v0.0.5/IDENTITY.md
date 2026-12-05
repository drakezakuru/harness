# Sqwidix v0.0.5 — идентичность и совместимость

## Канонические имена

- Пакет и продукт: **`Sqwidix`**, версия **`0.0.5`**.
- CLI: **`sqwidix`** — каноническая команда; **`harness`** — рабочий alias до `0.1.0`.
- Python namespace: канонический `sqwidix`, реализация в `harness`; оба импорта указывают на одни модули.
- Пакеты: `Sqwidix-0.0.5-linux-{x64,arm64}.deb`, `Sqwidix-0.0.5-linux-{x64,arm64}.AppImage`, `Sqwidix-Electron-0.0.5-linux-{x64,arm64}.deb`.

## Заморожено до `0.1.0`

- Имена IPC-каналов v0.0.4: rpc/event, desktop-объект окна и snake_case-вариант. Точные строки зафиксированы в [v0.0.4 IDENTITY](../sqwidix-v0.0.4/IDENTITY.md); не переименовывать.
- Legacy env-переменные с префиксом старого имени продолжают читаться с предупреждением там, где это уже реализовано.
- Формат `desktop-closed-cycles.json`, ключи `folderId`/`folderToken`/`modelProfile` (`baseUrl`, `model`, `keyFile`) и JSONL-события.
- CLI: `--mode careful|ultra`, `--json`, JSONL, коды выхода 0/1/2/3/4/5/6/130.

## Правило версии

Версия 0.0.5 поднимается одновременно в `harness-app/package.json`, `harness-app/src-tauri/Cargo.toml`, `harness-app/src-tauri/tauri.conf.json`, `harness/pyproject.toml`, `harness/src/harness/__init__.py` и документах. Расхождение версий — ошибка релиза.
