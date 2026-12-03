# Tauri-host readiness — аудит перед `v0.0.4`

> Входной снимок перед изменениями v0.0.4, 2026-12-02. Пункты ниже описывают исходные разрывы, не текущее состояние. Проверенные результаты и незакрытые гейты — в [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md). План закрытия — [PLAN.md](./PLAN.md), дефекты — [BUGS.md](./BUGS.md).

## 1. Что уже есть

- Общий renderer; мост `window.harnessDesktop = { rpc, onEvent }`.
- Инжект моста без `window.__TAURI__` (`src-tauri/src/lib.rs:24-33`), каналы `harness:rpc`/`harness:event` (`ipc.rs:8-9`).
- Общий контракт `bridge-contract.json` и общий корпус `tests/fixtures/bridge-cases.json`.
- `parity.rs` существует; CI-джоб ставит `dtolnay/rust-toolchain@stable` и запускает `cargo test --test parity`.
- Релизный workflow уже собирает AppImage и `.deb` (`release-desktop.yml:79-95`) — но без движка внутри.

## 2. Критические разрывы

### 2.1. Нет runtime цикла
- `cycle.start` — stream с командой через stdin (`bridge-contract.json:1055`).
- Rust runner пишет stdin и сразу закрывает (`runner.rs:168-172`); sidecar считает EOF graceful shutdown (`sidecar.py:1544-1553`).
- Control-команды (`steer/stop/status/follow/answer/permission/planApprove/limitsUpdate/findingsTriage`) — sidecar без argv; диспетчера в Rust нет.
- **Следствие:** Tauri не может запустить/вести цикл; E2E полного цикла невозможен.
- **Требование:** порт `sidecar-process`/`normalizer`/`grants`/`registry` в Rust, duplex JSONL, stream + backpressure, точечный stop, shutdown по close (`V4-P2-02`).

### 2.2. Host-транспорт — заглушка
- `bridge.rs:447-456`: `transport: "host"` → `ok: true`, пустой кадр.
- Явных обработчиков `model.*`, `workspace.settings`, `cycle.diff/rollbackPreview/rollback/export`, `diagnostics.bundle`, `roles.save`, `commands.*`, `mcp.testConnection` нет.
- **Требование:** матрица «CLI vs native» (`V4-P2-03`): CLI — артефакты/settings/roles/commands/mcp-test; native — профиль модели, picker, confirm/unlock, preview-кэш.

### 2.3. Профиль модели и native handlers
- В Rust `store.rs:28-69` нет модели; `config_for` не пишет `[model]` (`bridge.rs:198-219`).
- `lib.rs:164` использует `LocalFolderBridge::new` → `confirm`/`unlock = None` (`bridge.rs:78-91`), `confirm.request` → `confirmed:false`.
- **Следствие:** `model.*`, rollback/export/diagnostics/roles/mcp с `confirmation: native` нерабочие.
- **Требование:** `with_handlers`, native dialogs, picker, профиль, config bytes как Electron; consent на смену провайдера (`V4-BUG-17`).

### 2.4. Безопасность моста
- `is_allowed_tauri_url` принимает `http://localhost:*`/`127.0.0.1:*` по префиксу; тот же предикат гейтит навигацию и sender (`lib.rs:60-76,187-188`).
- Любой локальный сервер (в т.ч. 12040) может получить RPC.
- **Требование:** точное сравнение origin, dev только debug, запрет навигации, негативный тест (`V4-BUG-14`).

### 2.5. Redaction и нормализация
- Rust не редактирует `frames`/`text` так, как Electron (`runner.rs:244-262,303-318`).
- `contract.rs:147-179` — только lowercase/trim; Python делает NFKC+casefold, TS — NFKC+toLowerCase; fullwidth `.ｅｎｖ` проходит в исходном Rust-хосте.
- **Требование:** общий redaction JSON → Rust, NFKC, parity-фикстуры (`V4-BUG-16`).

### 2.6. Toolchain и WebKitGTK
- На EC2 `cargo`/`rustup` отсутствуют; есть только приватный `rustc` для Python-тестов.
- CI-джоб существует, но не покрывает host-op и не пинит версию.
- **Требование:** toolchain на EC2, `cargo check`, `cargo test --test parity` в локальном гейте (`V4-P2-01`).

### 2.7. Пакеты
- `tauri.conf.json:23-31` — только AppImage, нет `resources`; `.deb` собирается workflow, но движок внутрь не попадает.
- Поиск CLI: `lib.rs:115-134` (resources/data/PATH) — PATH-фолбэк недопустим.
- Sandbox установленного артефакта недоказуем (`release-desktop.yml:82-102`).
- **Требование:** self-contained движок, `.deb`+AppImage, sandbox по формату, clean-install E2E (`V4-BUG-20/25`, P3).

## 3. Паритет: минимальная матрица

| Область | Electron | Tauri сейчас | Требование |
|---|---|---|---|
| cycle.start/stream | duplex sidecar | stdin закрыт, нет runtime | P2-02 |
| control-команды | forward через sidecar | нет | P2-02 |
| model.* | native main + picker | нет store/picker/confirm | P2-03/04 |
| settings/roles/commands/mcp | Python CLI | заглушка | P2-03 |
| diff/rollback/export/diagnostics | Python CLI + native diagnostics | заглушка | P2-03 |
| redaction | frames+text, NFKC | частично/расхождение | P2-04 |
| origin | точный renderer URL | loopback-префикс | P2-04 |
| packages | сборки нет | AppImage/deb без движка | P3 |

## 4. Гейты

1. `cargo check` + `cargo test --test parity` с **позитивными** host-op кейсами; тест падает при достижимой заглушке.
2. Rust E2E под Xvfb: start→plan→approve→question→permission→edit→diff→rollback→export→diagnostics→close→resume.
3. Негативные: loopback-origin, synthetic secret в frame, fullwidth `.ｅｎｖ`, `model.save` без consent.
4. Clean-install пакета: без Python/Node, sandbox assert, uninstall.
