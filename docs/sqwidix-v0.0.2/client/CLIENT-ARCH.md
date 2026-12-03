# Sqwidix v0.0.2 — клиентская архитектура

**Статус:** архитектурная спецификация клиента. Это не отчёт о реализации. В документе явно разделены
три вещи: `[сейчас]` — проверенный факт текущего кода; `[v0.0.2 — требуется]` — контракт, который нужно
реализовать для клиента v0.0.2; `[позже]` — сознательно вне границ. Ничего из перечисленного ниже не
считается работающим, пока не выполнены acceptance-тесты §23.

**Область:** локальный клиент Sqwidix: окно, чат, цикл, карточки, permissions, статус, итог, восстановление.
Ядро — локальный Harness sidecar. Серверный режим (`opt-in`), третий арбитр, идеи и `board/narrator` (только при потребителе) относятся к **v0.0.2, поздняя фаза 6** (см. §1.1); удалённый рой в документ не входит.

**Связь с остальными документами.** `SCOPE.md` и `DECISIONS.md` синхронизированы: `ask_user`, `stage`, `stop(interrupt)`, глобальный `Стоп`, арбитр, идеи и серверный режим входят в **v0.0.2**; для клиента fake-core `question`/`stage`/`interrupt`/global stop обязательны уже в фазе 0.5, реальный engine получает их в поздней фазе 6; в v2 они не отправляются. **Канонический протокол — `../PROTOCOL.md`.** Этот документ приведён к канону: в wire-примерах используются только `event`, `cycle`, `question_id`, `option_id`, `aborted`; `type`, `cycleId`, `questionId`, `optionIndex`, `interrupted` — **aliases только на входе host** (`type` — дискриминатор host RPC, не событие), host нормализует их и не отдаёт renderer. `answer.optionIndex` резолвится host-ом в `option_id`; индексов в wire нет. Это осознанное уточнение, а не утверждение, что работы уже есть. Код не меняется этим документом.

---

## 0. Как читать статусы

| Метка | Значение |
|---|---|
| `[сейчас]` | Проверено по коду на 2026-11-30. Ссылка `path:line`. |
| `[v0.0.2 — требуется]` | Обязательный контракт клиента v0.0.2. Ещё не реализовано. |
| `[engine work]` | Для выполнения контракта нужно изменить Python-ядро; это отдельная работа, не «уже готово». |
| `[позже]` | Не входит в v0.0.2; контракт может быть зарезервирован. |
| `acceptance` | Проверяемый критерий из §23. |

Правила документа:

1. Если контракт описан, но кода нет, он помечен `[v0.0.2 — требуется]` или `[engine work]`.
2. Renderer никогда не получает право запускать процесс, читать файлы, строить argv или менять права.
3. Единственный источник истины для продолжения цикла — checkpoint сессии, а не реестр клиента и не renderer.
4. Любое состояние «успех» требует terminal event с `partial:false`; закрытие окна, signal, crash и
   interrupt не могут выглядеть как успех.

---

## 1. Решения клиентской архитектуры

| # | Решение | Следствие |
|---|---|---|
| C1 | **Host как wrapper.** Electron main (сейчас) или Tauri host (позже) владеет окном, процессом sidecar, грантами, реестром и permissions broker. | Renderer — только UI и типизированные RPC. |
| C2 | **Один активный цикл на проект (папку).** В разных папках — параллельно. | Реестр `activeByFolder`; второй старт — `conflict: cycle_active`. |
| C3 | **Один sidecar-процесс на активный цикл**, а не на каждый шаг и не один общий на все папки. | Изоляция падений, простой global stop, один цикл — один процесс. |
| C4 | **JSONL stdin/stdout** между host и sidecar. Один JSON-объект на строку. | stdout только протокол; диагностика в stderr; никакого shell. |
| C5 | **Grant `cycle`** выдаётся после подготовки карточки и потребляется ровно один раз при commit. | Нельзя запустить цикл одним скрытым вызовом. |
| C6 | **Permissions broker в host.** Sidecar спрашивает, renderer показывает карточку, host проверяет ответ. | Скилл/промпт не повышают права; renderer не является арбитром. |
| C7 | **События нормализуются в host** в один типизированный `CycleEvent`. | Renderer не парсит сырой stdout, CLI frames или stderr. |
| C8 | **Checkpoint принадлежит `Session`** (`session.py:92`). Host/реестр/sidecar не создают второй `checkpoint.json`. | Продолжение всегда из session-dir. |
| C9 | **Client-first:** полный UI на fake-core, затем host+fake sidecar, затем реальный sidecar/AgentLoop. | UI и контракты проверяются без модели, сети и реальных файлов. |
| C10 | **`ask_user`, `stage`, `stop(interrupt)` входят в v0.0.2** как клиентский контракт; для реального ядра это `[engine work]`. | UI, протокол и тесты обязаны их покрывать. |
| C11 | **Global stop доступен всегда** из любой папки/треда; навигация не останавливает цикл. | Реестр и кнопка вне текущего folder-контекста. |
| C12 | **Renderer не запускает процесс.** Единственные spawn-точки — main-процесс. | E2E и статическая проверка поверхности preload. |

### 1.1. Что явно не входит

- Серверный запуск, SSH, `task.run`, удалённый рой; `task.run` остаётся серверной/detach-операцией и не
  используется для локального цикла (`bridge-contract.json`: `task.run` → `run --detach --key-file ... --known-hosts`).
- Второй интерпретатор/второй checkpoint-layout для цикла.
- Запуск sidecar из renderer, произвольный executable, произвольный argv, произвольный env.
- Автоматическое повышение прав, обход `danger/secret`, обход grant.
- Переписывание существующего `AgentLoop` «с нуля»; sidecar — адаптер вокруг него.
- Третий арбитр, фабрика идей, board/narrator и серверный режим **не исключены**: это **v0.0.2, поздняя фаза** (сервер — opt-in). Их нельзя выдавать за доступные до соответствующих работ.

---

## 2. Текущее состояние: проверенные факты

### 2.1. Клиент

| Факт | Где | Что это значит |
|---|---|---|
| BrowserWindow создаётся с `contextIsolation: true`, `nodeIntegration: false`, `sandbox: true`. | `harness-app/src/main/index.ts:21-26` | Renderer уже изолирован. |
| Единственный IPC-канал main — `ipcMain.handle(RPC_CHANNEL, ...)`, события идут через `EVENT_CHANNEL`. | `harness-app/src/main/index.ts:61`; `src/shared/ipc.ts:6-7` | Один узкий вход. |
| Preload отдаёт только `rpc` и `onEvent`; `exec/fs/child_process` не экспортируются. | `harness-app/src/preload/index.ts:6-15` | Поверхность уже правильная; расширять её не нужно. |
| Renderer использует `DesktopClient.rpc` и `DesktopApiLike`. | `harness-app/src/renderer/api/client.ts:1-30` | UI можно переключить на fake transport без изменения экранов. |
| `studio.tsx` показывает локализованную заглушку `t("Local","Локально")` в `permissionMode`; реальных режимов прав нет. | `harness-app/src/renderer/studio.tsx:126` | wire-enum `read_only\|ask\|full` — целевой UI, не факт; `Local` — не состояние. |
| Закрытие окна вызывает `app.quit()`. | `harness-app/src/main/index.ts:69-71` | Пауза при закрытии не реализована; нужен graceful close. |
| `bridge-contract.json` содержит 34 операции, среди них нет `cycle.*`. | `harness-app/src/shared/bridge-contract.json` (`operations`) | `cycle.*` нужно добавить отдельной работой. |
| `task.run` — `run --json --detach ... --key-file ... --known-hosts ... -`, SSH. | `bridge-contract.json` (`task.run`) | Это не локальный путь v0.0.2. |
| Per-folder config пишет `[workspace].root = folder.path`, `[session].dir = sessionDir`. | `harness-app/src/main/bridge.ts:97-107` | Живая папка идёт только через `--config`; второй layout не добавлять. |
| Команда строится только из allowlist-шаблона; renderer передаёт `op`/`params`/`folderId`. | `harness-app/src/main/bridge.ts:128-164`; `src/shared/contract.ts:135-172` | Нет argv/path/env из renderer. |
| Единственный spawn — `runner.ts`, `spawn(executable, argv, {shell:false})`. | `harness-app/src/main/runner.ts:30-41` | Один процессный вход; его и расширяем для sidecar. |
| `runner.ts` закрывает stdin после одного вызова. | `harness-app/src/main/runner.ts:99-103` | Для duplex-sidecar нужен новый interactive-режим; текущий runner не подходит. |
| Retry только для read-only операций; timeout из контракта. | `harness-app/src/main/runner.ts:107-145` | Политика ошибок уже есть, cycle-операции должны её переиспользовать. |

### 2.2. Ядро

| Факт | Где | Что это значит |
|---|---|---|
| `AgentLoop` — синхронный цикл шагов; `run()` вызывает `_run()`. | `harness/src/harness/loop.py:183`, `:583-592` | Sidecar должен запускать его в отдельном worker-потоке, а не в потоке чтения stdin. |
| `should_stop` опрашивается на границе шага и перед моделью. | `loop.py:457-466` | Graceful stop кооперативный; текущий tool не прерывается. |
| `SteerTransport` существует, но локальный `run` его не использует. | `loop.py:146-153`, `:472-506`; `cli.py:1227-1229` | Локальный `sessions steer` — `unavailable`; нужен sidecar-канал. |
| Checkpoint пишется `Session.write_checkpoint`: temp + fsync + `os.replace`. | `session.py:92-100` | Атомарная запись уже есть; менять владельца нельзя. |
| Checkpoint — `<session.dir>/<session>/checkpoint.json`. | `session.py:59-60` | `.harness/cycles/<id>/checkpoint.json` не существует и не должен появиться. |
| Период checkpoint — `checkpoint_every`, по умолчанию 10 шагов. | `config.py:53`; `loop.py:676-677` | После crash возможна потеря до 9 шагов; UI обязан это честно показывать. |
| `Deps.approval_mode` по умолчанию `"never"`. | `loop.py:787-808` | Критично: sidecar обязан явно передать `careful`/`ultra`; иначе hard floor обходится. |
| `ACTIONS` — 13 действий, `ask_user` нет; `jev_ask` — вопрос к JEV. | `actions.py:25-41`; `loop.py:717-721` | `ask_user` — `[engine work]`. |
| Роли детей — только `lead/coder/researcher/browser`. | `children.py:15-21` | `spawn` допускает только их; stage/ask_user не должны это ломать. |
| `LocalPort.write` — `write_text` + `chmod 0600`, без temp/fsync/hash. | `tools.py:216-231` | Live writes запрещены до `atomic-write`; клиентская архитектура это учитывает. |
| Локальный `harness run` ставит `stop_after_model=True` и читает cancel-marker. | `cli.py:693-696` | Это CLI-механика, не sidecar-протокол; sidecar не должен полагаться на файл-маркер. |
| `sessions list/show/export/resume` работают локально; `steer/pause/cancel` требуют сервера. | `cli.py:1176-1233` | Для steer/stop нужен новый sidecar-адаптер. |

### 2.3. Чего ещё нет

- `harness sidecar` subcommand, JSONL protocol, `CycleSupervisor`, `CycleRegistry`, `GrantLedger`,
  `PermissionBroker`, `EventNormalizer`, renderer cycle store.
- `cycle.*` в `bridge-contract.json`.
- `ask_user`, `stage`, `stop(interrupt)` в engine и UI.
- Реальных режимов `read_only|ask|full`; есть только `ultra/careful/smart/always/never`.
- Независимого AI-ревьюера в общем цикле; `review.py` — два человеческих слота, не два AI-ревьюера.
- Snapshot/atomic/rollback цикла; `TurnCheckpointStore` не подключён к циклу.

Это не «список багов», а граница между текущим кодом и целевым клиентом. Ни один пункт ниже не должен
выдаваться за реализованный.

---

## 3. Целевая схема

### 3.1. Компоненты

```mermaid
flowchart LR
  subgraph R["Renderer (sandbox, untrusted)"]
    UI["Studio UI\nчат, карточки, stage, вопрос, diff"]
    RS["Renderer cycle store\n(event reducer, bounded)"]
    FT["Fake transport\nдля client-first"]
    UI <--> RS
    UI <--> FT
  end

  subgraph H["Host (Electron main / Tauri host)"]
    RPC["RPC router\nparseRequest + contract"]
    SUP["CycleSupervisor\nlifecycle, one-per-folder"]
    REG["CycleRegistry\natomic JSON, cursors"]
    GR["GrantLedger\ncycle grant TTL/one-shot"]
    PB["PermissionBroker\napproval + audit"]
    NORM["EventNormalizer\nvalidate, seq, redact"]
    CS["SidecarProcess\nfixed argv, pipes"]
  end

  subgraph S["Sidecar (one per active cycle)"]
    PROTO["JSONL protocol\nreader + writer threads"]
    LOOP["AgentLoop\nSession / Children / Hooks"]
    STG["StageTracker"]
    Q["QuestionQueue"]
  end

  UI -->|"window.harnessDesktop.rpc / onEvent"| RPC
  RPC --> SUP
  SUP --> REG
  SUP --> GR
  SUP --> PB
  SUP --> CS
  CS -->|"stdin commands"| PROTO
  PROTO -->|"stdout events"| CS
  CS --> NORM
  NORM -->|"CycleEvent"| RPC
  PROTO --> LOOP
  LOOP --> STG
  LOOP --> Q

  LOOP --> WS[("живая папка\nworkspace.root")]
  LOOP --> SD[("session-dir\ncheckpoint.json, *.jsonl")]
  SUP --> CM[(".harness/cycles/<id>/\nmanifest only")]
```

### 3.2. Поток одного цикла

```mermaid
sequenceDiagram
  autonumber
  participant U as Пользователь
  participant R as Renderer
  participant H as Host (main)
  participant G as GrantLedger
  participant S as Sidecar
  participant L as AgentLoop

  U->>R: «Цикл» / «вруби цикл» + цель
  R->>H: cycle.grant(folderId, draft)
  H->>H: validate DTO, no active cycle, snapshot warnings
  H->>G: issue cycle grant (folder+draft hash, TTL, one-shot)
  H-->>R: draftId, grantId, expires_at, card data
  U->>R: Start (после карточки)
  R->>H: cycle.start(folderId, draftId, grantId)
  H->>G: consume grant (атомарно до await)
  H->>H: reserve activeByFolder, create cycle/session
  H->>S: spawn harness sidecar --json --config ...
  S-->>H: ready (вне seq цикла; capabilities)
  H->>S: start(cycle, goal, permission, stages, session)
  S->>L: run_task / resume_task в worker-потоке
  S-->>H: cycle.started + stage.started
  H-->>R: {cycle, state: starting}
  loop пока цикл активен
    L-->>S: step / child / checkpoint / question / permission
    S-->>H: JSONL event
    H->>H: validate, normalize, persist cursor
    H-->>R: onEvent({kind:"cycle", event})
  end
  U->>R: Стоп (graceful | interrupt)
  R->>H: cycle.stop(cycle, mode)
  H->>S: stop(mode)
  S->>L: should_stop=true / interrupt
  L-->>S: stopped(finished/checkpoint)
  S-->>H: stopped / finished
  H-->>R: terminal event
  H->>G: revoke cycle grants, release folder
```

### 3.3. Границы процессов

```text
[Renderer sandbox] --(typed RPC / typed events, no argv/path)--> [Host main]
[Host main] --(spawn fixed argv, JSONL pipes)--> [harness sidecar per cycle]
[Sidecar] --(AgentLoop, ToolPort)--> [workspace + session-dir]
[Sidecar] --(model HTTP only, provider config)--> [provider]   (по умолчанию offline/fake в тестах)
```

Никакой стрелки renderer → process/filesystem/network нет. Никакой стрелки renderer → sidecar напрямую нет.

---

## 4. Host: Electron/Tauri wrapper

### 4.1. Ответственность host

`[v0.0.2 — требуется]` Host — единственный доверенный посредник. Он:

1. Принимает только `RpcRequest` из preload, проверяет поля и значения.
2. Владеет `CycleSupervisor`, `CycleRegistry`, `GrantLedger`, `PermissionBroker`, `EventNormalizer`.
3. Спавнит ровно один sidecar на цикл фиксированным argv; читает stdout/stderr; пишет stdin.
4. Сопоставляет `folderId` с реальным путём, выбранным нативным диалогом; renderer путь не присылает.
5. Проверяет «один цикл на папку» на grant и на commit, под локальной блокировкой.
6. Хранит grants только в памяти; TTL и one-shot; сбрасывает при restart.
7. Нормализует события, ведёт cursor/ring buffer, не пропускает terminal события.
8. Маршрутизирует permission-ответы sidecar-у; при закрытии/потере связи отвечает `deny`/`stop`.
9. Закрывает процессы при quit; различает graceful stop, SIGTERM и SIGKILL.
10. Никогда не отдаёт renderer argv, env, абсолютные пути процессов, stderr целиком или секреты.

### 4.2. HostPort (framework-neutral)

```ts
// src/shared/host-port.ts — [v0.0.2 — требуется]
export interface HostPort {
  readonly platform: "electron" | "tauri";
  rpc(raw: unknown): Promise<RpcResponse>;
  emit(event: BridgeEvent): void;
  pickFolder(): Promise<string | null>;          // только нативный dialog
  appDataDir(): string;
  spawnSidecar(spec: SidecarSpawnSpec): SidecarHandle;
  onBeforeQuit(handler: () => Promise<void>): void;
}

export interface SidecarSpawnSpec {
  executable: string;       // host-owned (HARNESS_CLI / packaged)
  argv: string[];           // host-built from contract template
  cwd: string;              // realpath bound folder
  env: Record<string, string>; // allowlist
  detached: boolean;        // true на POSIX (отдельная PGID для kill -pgid), false + windowsHide/Job Object на Windows
}

export interface SidecarHandle {
  readonly pid: number | null; // host-only; никогда не сериализуется в renderer
  stdin: { write(chunk: string): boolean; end(): void };
  onStdoutLine(cb: (line: string) => void): void;
  onStderrChunk(cb: (chunk: string) => void): void;
  onExit(cb: (code: number | null, signal: string | null) => void): void;
  kill(signal: "SIGTERM" | "SIGKILL"): void;
}
```

`HostPort` нужен не для абстракции ради абстракции, а чтобы Tauri-порт не переписывал контракты и
тесты. Tauri-код **существует** (`src-tauri/src/*.rs`) и уже читает тот же
`src/shared/bridge-contract.json` (`contract.rs:8`); он не считается parity-готовым, пока нет
parity-тестов, close-checkpoint и license (B7).

### 4.3. Electron и Tauri: паритет

| Возможность | Electron `[сейчас]` | Tauri `[код есть; parity не доказан]` | Общий контракт |
|---|---|---|---|
| Окно/WebView | `BrowserWindow`, sandbox | WebView + Tauri window | UI не знает разницы |
| IPC | `ipcMain.handle` + `webContents.send` | commands + events/channel via init-bridge (без `window.__TAURI__`) | `rpc`/`onEvent` |
| Выбор папки | `dialog.showOpenDialog` | dialog plugin | `folder.choose` |
| Spawn | `node:child_process.spawn` | `std::process::Command`/plugin-shell, argv-массив | `SidecarSpawnSpec` |
| App data | `app.getPath("userData")` | app data dir | `appDataDir()` |
| Close hook | `before-quit`/`window-all-closed` | `CloseRequested` + `RunEvent::ExitRequested` (prevent_exit + guard) | `onBeforeQuit` (≤ 5000 мс) |
| Single instance | `requestSingleInstanceLock` (нужно добавить) | single-instance plugin | один реестр |
| CSP/навигация | `will-navigate`, `setWindowOpenHandler` | CSP (`script-src 'self'`, `connect-src 'none'`) + `on_navigation` (`userActivation`) | внешние ссылки только https |
| Contract | `contract.ts` | `contract.rs` (include_str того же JSON; `argv`/`workspace` optional для `host`) | **один** `bridge-contract.json` + `contract-rules.json` (UTF-8 длина) |

Решение v0.0.2: оба host используют один JSON, но **parity считается недоказанной**; Tauri не выдаётся
за готовый продукт, пока нет `test_electron_tauri_parity`, close-checkpoint, license и единого
валидатора (`contract.ts`/`contract.rs`). Это B7, не «отдельный контракт».

Обязательные требования Tauri-паритета (`SECURITY-BLOCKERS.md §1 B7/N6`):

- **Без `withGlobalTauri`:** сейчас `tauri.conf.json:10` включает `withGlobalTauri: true`, а `src/renderer/main.tsx:15-37` строит `window.harnessDesktop` исключительно из `window.__TAURI__`. При отключении `withGlobalTauri` Tauri молча откатывается в demo-режим; необходимо инжектировать узкий init-bridge (`initialization_script`), открывающий только `window.harnessDesktop = { rpc, onEvent }` без глобального `window.__TAURI__`.
- **`OperationSpec` и `contract-rules.json`:** в `src-tauri/src/contract.rs:21-39,67` поля `argv` и `workspace` обязательны (`#[serde(default)]` отсутствует), что вызовет панику десериализации для `kind:"host"` операций; их нужно сделать опциональными и запретить проброс `host`/`interactive` в `buildCommand`. Метрика длины строк (`contract.ts:115` UTF-16 `.length` vs `contract.rs:220` UTF-8 байты) унифицируется в `contract-rules.json` по UTF-8 байтам/codepoints, чтобы кириллица не резалась вдвое.
- **CSP и навигация:** `tauri.conf.json:19` обязан содержать `script-src 'self'` и `connect-src 'none'` (`§20.3`), а `src-tauri/src/lib.rs:27-86` — `on_navigation` / блокировку внешних переходов без `userActivation`.

### 4.4. Single instance и владение процессами

- До создания окна host берёт single-instance lock; второй экземпляр фокусирует первое окно и выходит.
  Иначе два host-реестра могут запустить два цикла в одной папке.
- Host хранит `Map<cycle, SidecarHandle>`; только он вызывает `kill`.
- Дочерние процессы создаются в собственной process group (`detached: true` на POSIX, `windowsHide: true`/Job Object на Windows, `process_group(0)` в Rust), чтобы `stopAll`/shutdown мог завершить всю группу через `kill(-pgid)` без убийства Electron main.
- Renderer не получает `pid`, `executable`, `cwd`, `env` и не может их запросить.
- При завершении host сначала закрывает stdin sidecar (EOF = graceful), затем ждёт, затем SIGTERM,
  затем SIGKILL. Чужие процессы по PID не убиваются.

---

## 5. Renderer IPC

### 5.1. Каналы и поверхность

`[сейчас]`:

```ts
// src/shared/ipc.ts
export const RPC_CHANNEL = "harness:rpc";
export const EVENT_CHANNEL = "harness:event";

export interface HarnessDesktopApi {
  rpc(request: RpcRequest): Promise<RpcResponse>;
  onEvent(listener: (event: BridgeEvent) => void): () => void;
}
```

`[v0.0.2 — требуется]` поверхность **не расширяется методами**. Добавляются только типы запросов,
ответов и событий. Renderer по-прежнему видит ровно два метода.

Запрещено добавлять в preload: `invoke`, `send`, `exec`, `spawn`, `readFile`, `writeFile`, `openPath`,
`shell`, `env`, `argv`, `process`, `ipcRenderer`, `require`, `Buffer`. Любая такая попытка — дефект
безопасности, а не удобство.

### 5.2. Расширение `RpcRequest`

`[v0.0.2 — требуется]`:

```ts
export type CyclePermissionMode = "read_only" | "ask" | "full"; // wire-значения; UI-label "read-only" отдельно
export type CycleDeadline =
  | { kind: "minutes"; minutes: number }   // 1..1440
  | { kind: "until_stop" };

export interface CycleStageDraft {
  id: string;        // [A-Za-z0-9_-]{1,64}, уникален
  title: string;     // 1..120
  goal?: string;     // 0..500
}

export interface CycleDraftDto {
  goal: string;                       // 1..20000, не только URL/путь (пути/ссылки допустимы как часть описания)
  deadline: CycleDeadline;
  permissionMode: CyclePermissionMode; // default "ask"
  skill: { id: string; version?: string } | { id: "auto" };
  role: string;                       // default "lead"
  stages: CycleStageDraft[];          // 0..12; [] => один implicit stage
  snapshot: { excludeAcknowledged: true };
  network: "denied" | "gate";         // v0.0.2: "denied" по умолчанию
}

export type RpcRequest =
  | /* существующие app.info, folder.*, auth.*, invoke, stream.*, flow.* */
  | {
      type: "cycle.grant";
      folderId: string;               // UUID
      request_id: string;              // UUID, idempotency
      draft: CycleDraftDto;
    }
  | {
      type: "cycle.start";
      mode: "new";
      folderId: string;
      draftId: string;                // UUID из cycle.grant
      grantId: string;                // UUID, one-shot
      request_id: string;              // UUID
    }
  | {
      type: "cycle.start";
      mode: "resume";
      folderId: string;
      cycle: string;                // UUID из registry
      session: string;              // локальная сессия, [A-Za-z0-9_-]{1,64}
      request_id: string;
    }
  | {
      type: "cycle.steer";
      cycle: string;
      request_id: string;
      kind: "note" | "goal";          // "goal" — только после подтверждения в UI
      text: string;                   // 1..4000
    }
  | {
      type: "cycle.stop";
      cycle: string;
      request_id: string;
      mode: "graceful" | "interrupt";
      target?: "cycle" | "child";     // 6 late: "child" только при capability per_child_stop
      child_id?: string;              // обязателен при target: "child"
      reason?: string;                // 0..200, для audit
    }
  | {
      type: "cycle.stopAll";
      request_id: string;
      mode: "graceful" | "interrupt";
      scope: "all";
    }
  | {
      type: "cycle.status";
      cycle?: string;               // без него — все
      folderId?: string;              // фильтр
    }
  | {
      type: "cycle.follow";
      cycle: string;
      from_seq?: number;               // inclusive, default 1 (при resync: last_seq + 1)
      request_id?: string;
    }
  | {
      type: "cycle.answer";
      cycle: string;
      question_id: string;             // id из question
      request_id: string;
      answer: { option_id: string } | { text: string }; // ровно одно
    }
  | {
      type: "cycle.permission";
      cycle: string;
      permission_id: string;
      request_id: string;
      decision: "allow_once" | "allow_session" | "allow_project" | "deny";
      note?: string;                   // 1..2000, только при decision:"deny" («Свой ответ»)
    }
  | {
      type: "cycle.diff";
      folderId: string;
      cycle: string;
    }
  | {
      type: "cycle.rollbackPreview";
      folderId: string;
      cycle: string;
      paths?: string[];
      target_write_seq?: number;      // 6 late (checkpoint-per-write); в 1..5 core не задаётся (только base vs current)
    }
  | {
      type: "cycle.rollback";
      folderId: string;
      cycle: string;
      request_id: string;
      target_write_seq?: number;      // 6 late (checkpoint-per-write); в 1..5 core только base vs current
      resolutions?: Record<string, "keep_current" | "revert_agent">; // для 3-way конфликтов (Unsafe)
    }
  | {
      type: "limits.update";          // [P0 OPEN: требует синхронизации с PROTOCOL.md §4/§5]
      cycle: string;
      request_id: string;
      budget_limit?: number;
      steps_limit?: number;
      minutes_limit?: number;
    };
```

> **Примечание по Diff Hunk-комментариям (`0.5 fake | 4 real UI`) и Rewind (`0.5 fake | 1..5 core | 6 late`):**
> - Hunk-комментарии не создают новый RPC-метод: «В черновик» дополняет локальный composer/`CycleLauncherCard`, а «Отправить Steer» (активно строго при `running`, не при `waiting_*`) вызывает `cycle.steer { kind: "note", text }` (≤ 4000 симв.) с очисткой черновика **только после `ok: true`**. Цитата (≤ 500 симв.) из `unified_diff` и путь проходят через host `redact()` + `safeRelPath`; пути из `secret_paths`/`.env`/`.git` блокируются.
> - Поле `target_write_seq` (для гранулярного Rewind `6 late` из `writes.jsonl`) и `limits.update` требуют синхронизации `PROTOCOL.md` и `bridge-contract.json` (`[P0 OPEN]`). В фазах `1..5 core` `cycle.rollbackPreview` / `cycle.rollback` работают только с двумя точками (`base` vs `current`) и блокируют запись в режиме `read_only`.

Ограничения, проверяемые в `parseRequest` (`src/shared/ipc.ts`) до вызова supervisor:

| Поле | Правило |
|---|---|
| `folderId`, `cycle`, `draftId`, `grantId`, `request_id`, `permission_id` | UUID v4-формат; не строка пути |
| `goal` | 1..20000 символов (UTF-8 единая метрика с `contract.rs`), trim, без NUL; не только URL или абсолютный путь |
| `minutes` | целое 1..1440 |
| `stages` | 0..12; id уникальны; title 1..120; goal 0..500 |
| `text` (steer) | 1..4000; без NUL |
| `answer.text` | 1..4000; без NUL |
| `reason` | 0..200 |
| `option_id` | непустая строка `1..64`, входит в `options[].id` вопроса (`optionIndex` допускается только как host alias на входе) |
| `note` (permission) | 1..2000, без NUL; запрещено при `allow_*`, допустимо только при `decision:"deny"` |
| `paths` (`cycle.rollbackPreview`) | массив ≤ 500 относительных путей; каждый проверяется через `safeRelPath` + `secret_paths`/VCS-deny (`.env`, `.git/*`, `..` → `forbidden`) |
| `target_write_seq` (`cycle.rollback*`) | положительное целое `>= 0` (только `6 late` при `checkpoint-per-write`; в `1..5 core` запрещено/игнорируется как `unsupported` при непустом значении) |
| `child_id` (`cycle.stop`) | обязателен и непуст при `target:"child"` (`6 late` + capability `per_child_stop`; иначе `unsupported`) |
| `resolutions` (`cycle.rollback`) | plain object (запрет `__proto__`/`constructor`/`prototype`, ≤ 500 ключей), каждый ключ через `safeRelPath` + `secret_paths`/VCS-deny, значение строго `"keep_current" \| "revert_agent"` |
| лишние поля | `invalid_request`; passthrough запрещён |
| argv/path/env/executable в любом поле | `invalid_request`; такие поля не существуют в схеме |

### 5.3. Ответы и ошибки

```ts
export type RpcResponse =
  | { ok: true; data: unknown }
  | { ok: false; error: BridgeError };

export interface BridgeError {
  category: "invalid_request" | "forbidden" | "conflict" | "unavailable"
          | "timeout" | "protocol" | "crashed" | "aborted" | "internal";
  code: string;      // машинный код, см. §5.4
  message: string;   // безопасный текст, без argv/path/env/секретов
  exitCode: number | null;
}
```

`[v0.0.2 — требуется]` коды цикла (синхронизированы с `../PROTOCOL.md §10`):

`invalid_request`, `unknown_command`, `unknown_field`, `payload_too_large`, `steer_queue_full`,
`cycle_active`, `cycle_not_found`, `cycle_terminal`, `cycle_busy`, `checkpoint_unreadable`,
`grant_missing`, `grant_stale`, `grant_consumed`, `grant_expired`,
`question_not_found`, `question_already_answered`, `invalid_answer`, `question_cancelled`,
`permission_not_found`, `permission_expired`, `permission_already_resolved`,
`forbidden`, `folder_required`, `sidecar_unavailable`, `sidecar_protocol`, `follow_gap`, `unsupported`, `internal`.
(`follow_gap` в `cycle.follow` при непустом ring отдаётся как `ok:true` с `backlog_complete:false, warning:"follow_gap"` и `snapshot`; при отсутствии ring/невозможности replay — как ошибка RPC `follow_gap`, требующая resync через `cycle.status`).

### 5.4. Событийный канал

`[сейчас]` `BridgeEvent` — union frame/state/protocol/progress. `[v0.0.2 — требуется]` добавить один
вариант, не ломая существующие:

```ts
export type BridgeEvent =
  | /* существующие frame/state/protocol/progress */
  | { kind: "cycle"; event: CycleEvent };

// Нормализованное событие цикла: только события из EventEnvelope (транспортный handshake
// ready живёт до cycle.started вне CycleEvent и seq >= 1), плюс отметка host-а.
export type CycleEvent = SidecarCycleEvent & {
  receivedAt: string;
};
```

`CycleEvent` — нормализованное событие §10. Renderer подписывается один раз через `onEvent` и
маршрутизирует по `event.cycle`; отдельного канала на цикл нет. `cycle.follow` нужен для replay
и явной подписки/курсора, а не для второго транспорта.

### 5.5. Правила renderer

- Renderer не строит argv, не открывает файлы, не знает абсолютных путей и не вызывает sidecar.
- Renderer не хранит авторитетное состояние цикла; он показывает проекцию событий и `CycleSummary`.
- Renderer не может «подтвердить» permission за пользователя: карточка показывает данные, пришедшие
  из host; ответ уходит только по явному действию.
- Renderer не может запустить второй цикл в папке: host вернёт `cycle_active`.
- Renderer не может повысить режим: смена режима доступна только в карточке запуска/настройках проекта
  и проходит через host.

---

## 6. Preload API

### 6.1. Точный контракт

`[сейчас]` (`harness-app/src/preload/index.ts:1-15`):

```ts
const api: HarnessDesktopApi = {
  rpc: (request) => ipcRenderer.invoke(RPC_CHANNEL, request) as Promise<RpcResponse>,
  onEvent: (listener) => {
    const wrapped = (_event: unknown, payload: BridgeEvent) => listener(payload);
    ipcRenderer.on(EVENT_CHANNEL, wrapped);
    return () => ipcRenderer.removeListener(EVENT_CHANNEL, wrapped);
  },
};
contextBridge.exposeInMainWorld("harnessDesktop", api);
```

`[v0.0.2 — требуется]`:

- Оставить ровно эти два метода (`rpc`, `onEvent`) в `window.harnessDesktop`; в Tauri после удаления `withGlobalTauri: true` (`SECURITY-BLOCKERS.md §1 B7/N6`) тот же объект инжектируется узким init-скриптом без глобального `window.__TAURI__`. `Object.freeze` не обязателен, но поверхность должна быть зафиксирована тестом.
- Типы `CycleEvent`, `RpcRequest`, `RpcResponse` — из `src/shared/ipc.ts`; preload не импортирует
  Node-модули.
- Ошибки IPC (`ipcRenderer.invoke` reject) преобразуются в `{ok:false,error:{category:"internal",...}}`
  в main, а не пробрасываются как stack trace.
- `event.senderFrame` проверяется в main: принимать только main frame приложения (`file://` из
  `dist/renderer/index.html`), иначе `forbidden`.
- Канал не принимает `event`/`sender` от renderer; payload — только `RpcRequest`.

### 6.2. Проверка поверхности

Acceptance-тест (jsdom/Playwright):

```ts
expect(Object.keys(window.harnessDesktop).sort()).toEqual(["onEvent", "rpc"]);
expect((window as any).require).toBeUndefined();
expect((window as any).process).toBeUndefined();
expect((window as any).child_process).toBeUndefined();
expect((window as any).fs).toBeUndefined();
```

Дополнительно статическая проверка: в `src/renderer/**` и `src/preload/**` нет импортов
`node:child_process`, `node:fs`, `electron` (кроме preload-а) и нет `spawn`/`exec`.

---

## 7. Локальный sidecar: spawn и транспорт

### 7.1. Модель процесса

`[v0.0.2 — требуется]`: **один sidecar-процесс на один активный цикл**. Процесс живёт от `cycle.start`
до terminal-события, а не на каждый шаг. Это «постоянный sidecar» в смысле «долгоживущий для цикла»;
один общий daemon на все папки не вводится.

Почему так:

- падение одного цикла не убивает циклы в других папках;
- global stop — это набор адресных `stop` + контроль процессов;
- один цикл — один session/checkpoint, без мультиплексирования состояния;
- проще гарантировать «один цикл на папку» в host-реестре.

Позже можно добавить supervisor-daemon, не меняя renderer-контракт; это `[позже]`.

### 7.2. Исполняемый файл и argv

`[v0.0.2 — требуется]`:

```text
<HARNESS_CLI> sidecar --json --config <host-generated.toml>
```

- `<HARNESS_CLI>` — тот же установленный CLI, что и сейчас (`process.env.HARNESS_CLI`, default
  `/usr/local/bin/harness`); renderer его не задаёт.
- `sidecar` — новый subcommand в `harness/src/harness/cli.py`; `[engine work]`.
- `--config` — файл, сгенерированный host-ом (атомарно `O_EXCL` + `0600`) по образцу `bridge.ts:97-107`; внутри только
  `[workspace].root` (realpath выбранной папки, зафиксированный `folder_token` при `folder.choose`/`cycle.grant`), `[session].dir` (глобальный sessionDir), `[owner]`
  (без секретов). Режим файла `0600`, каталог `0700`.
- `cycle` (UUID) передаётся в stdin-команде `start` (и при желании в `BuildContext`, никогда из `params` renderer).
- `cwd` — realpath папки проекта; `shell:false`; argv-массив; никакой строки shell.
- env — allowlist (`env_clear()`): `PATH`, `HOME`, `LANG`, `HARNESS_*` только нужные (например, `HARNESS_JSON=1`).
  Пароли/ключи не попадают в argv и не логируются. Модельные ключи читаются sidecar-ом из
  пользовательского конфига/переменных, а не из renderer.
- `stdio: ["pipe","pipe","pipe"]`, `detached: true` на POSIX (`windowsHide: true`/Job Object на Windows).
- Никакого `--workdir`: живая папка задаётся только `--config` (второй layout запрещён).

### 7.3. Новый interactive-транспорт

`[сейчас]` `runner.ts` делает один `spawn`, пишет stdin один раз и закрывает его
(`runner.ts:99-103`). Для цикла нужен duplex:

```ts
// src/main/cycle/sidecar-process.ts — [v0.0.2 — требуется]
export interface SidecarProcess {
  send(command: SidecarCommand): void;       // JSONL + "\n"
  onLine(cb: (line: string) => void): void;
  onExit(cb: (code, signal) => void): void;
  stop(mode: "graceful" | "interrupt"): void;
  kill(signal: "SIGTERM" | "SIGKILL"): void;
}
```

Правила:

1. `spawn` только в main; один экземпляр на цикл.
2. stdin остаётся открытым до terminal/stop; каждая команда — одна строка JSON.
3. stdout читается построчно; неполные строки буферизуются до `\n`; лимит строки 64 KiB.
4. stderr читается отдельно, хранится только tail (4 KiB) в host; renderer не получает.
5. При `ready` timeout 5 с — `sidecar_unavailable`, процесс убивается.
6. При exit без terminal — `crashed`, не `completed`.
7. Никакого retry spawn для уже начатого цикла: повторный `cycle.start` запрещён; восстановление —
   только `cycle.start(mode:"resume")`.
8. `SIGTERM`/`SIGKILL` — только host, только для своего child; никаких kill по PID из renderer.

### 7.4. Порядок запуска

```text
host: consume grant (атомарно до await) -> reserve folder -> create cycle/session
  -> write config (0600 atomic, pinned folder_token) -> spawn sidecar
sidecar: write {"v":1,"event":"ready","event_id":"<uuid>","ts":"...","sidecar_version":"...","capabilities":[...]}  (transport handshake вне EventEnvelope и seq цикла)
host: send {"v":1,"id":"cmd-1","cmd":"start","cycle":"<uuid>", ...}
sidecar: ack -> create Session/AgentLoop -> emit cycle.started (seq: 1), stage.started (seq: 2)
host: state=starting -> running; return cycle
```

Если sidecar не прислал `ready`/ack, host освобождает `activeByFolder`, помечает grant использованным
(повторная попытка — новый grant) и возвращает `sidecar_unavailable`. `ready` не занимает `seq: 1` в журнале цикла и не входит в `EventEnvelope`/`CycleEvent`, поэтому отсутствие `seq`/`cycle` в `ready` не создаёт дыру перед `cycle.started`.

### 7.5. Запись в `bridge-contract.json`

`[v0.0.2 — требуется]` Контракт расширяется, но остаётся allowlist-ом. Предлагаемая форма:

```json
{
  "grants": {
    "cycle": {
      "ttlMs": 900000,
      "scope": "folder+draft",
      "note": "single-use; bound to sha256(draft); issued by cycle.grant, consumed atomically before await in cycle.start(commit)"
    }
  },
  "operations": {
    "cycle.start": {
      "kind": "interactive",
      "folder": "required",
      "mutation": true,
      "grant": "cycle",
      "permission": true,
      "argv": ["sidecar", "--json", "--config", "{config}"],
      "params": [],
      "timeoutMs": 0,
      "note": "host generates cycle/config in BuildContext; renderer never supplies argv or raw cycle command"
    },
    "cycle.status": { "kind": "host", "folder": "optional", "timeoutMs": 2000 },
    "cycle.follow": { "kind": "host", "folder": "required", "timeoutMs": 2000 },
    "cycle.diff": { "kind": "host", "folder": "required", "timeoutMs": 5000 },
    "cycle.rollbackPreview": { "kind": "host", "folder": "required", "timeoutMs": 5000 },
    "cycle.rollback": { "kind": "host", "folder": "required", "mutation": true, "confirmation": "native", "timeoutMs": 10000 }
  }
}
```

- `kind:"interactive"` — единственная операция, которая спавнит duplex-sidecar; argv фиксирован (`cycle` и параметры старта передаются по stdin или из host `BuildContext`, не из `params` renderer).
- `kind:"host"` — операция обрабатывается `CycleSupervisor`, не `buildCommand`; процесс не создаётся.
- `cycle.grant`, `cycle.steer`, `cycle.stop`, `cycle.stopAll`, `cycle.answer`, `cycle.permission` —
  тоже `kind:"host"` (с `folder:"required"` для всех, кроме `cycle.stopAll`, где `folder:"none"` и `mutation:true`), в примере опущены для краткости. В `src-tauri/src/contract.rs` поля `argv` и `workspace` должны иметь `#[serde(default)]` для `kind:"host"` операций, иначе десериализация упадёт с `panic`.
- `OperationKind` в `src/shared/contract.ts` (и `contract.rs`) расширяется; `buildCommand` не должен принимать `host` и `interactive` операции как one-shot CLI-команды. Это отдельная проверка contract-теста.
- `cycle` генерируется только host-ом, не из renderer; параметр валидируется
  как UUID и не может содержать путь/флаг.

### 7.6. Local send: только `cycle.start`/sidecar, без SSH и `--detach`

`[v0.0.2 — требуется]` Локальная отправка задачи (`Отправить`/Start) — это **только** цепочка
`cycle.grant → cycle.start → host spawn sidecar` из §7.4. Она не использует `task.run`, не строит
SSH-команду и не выставляет `--detach`.

| Путь | Когда | Что запускает | Запрещено |
|---|---|---|---|
| Local send | По умолчанию, локальная папка | `cycle.start` → `harness sidecar --json --config ...` | `task.run`, `--detach`, `--key-file`, `--known-hosts`, `ssh:true`, remote `commandId` |
| Server mode | Только явный выбор владельца + отдельное подтверждение (`LATE-02`) | серверный `task.run` по своим правилам | тихий fallback, авто-выбор сервера, передача локального `cycle` в `task.run` |

Правила:

1. `task.run` остаётся серверной/detach-операцией (`bridge-contract.json`: `run --json --detach ...
   --key-file ... --known-hosts ...`); он **не** является локальным путём цикла и не вызывается из
   `cycle.*`.
2. В DTO локального цикла нет полей `ssh`, `detach`, `keyFile`, `knownHosts`, `host`, `commandId`;
   появление любого — `invalid_request`/`forbidden` до spawn.
3. `bridge-contract.json` для `cycle.*` не содержит `ssh:true`, `--detach`, `--key-file`,
   `--known-hosts`; contract-test проверяет это статически.
4. Серверный режим не по умолчанию: без явного выбора и подтверждения локальный путь остаётся
   локальным; недоступный сервер не переключает цикл молча.
5. Тест: `harness/tests/test_local_send_no_ssh.py::test_local_send_uses_cycle_start_not_task_run` +
   `test_local_send_rejects_ssh_fields`; E2E/static scan: в `cycle.*` argv нет SSH/detach.
   До появления теста статус — `NOT RUN`, не «локально уже работает».

---

## 8. Операции `cycle.*` и контракты сообщений

`[v0.0.2 — требуется]` Ниже — целевой контракт клиента. В текущем коде этих операций, grant `cycle`,
sidecar-процесса и событий нет; их добавление — отдельные работы (§21). Контракт фиксирует то, что
должен принимать host, а не то, что уже принимает `bridge.ts`.

### 8.0. Общие типы

`granted` ниже — состояние grant ledger, не цикла; канонические состояния — `../PROTOCOL.md §6` (`idle/starting/running/waiting_user/waiting_permission/waiting_children/stopping/stopped/completed/error/crashed/recovering`).

```ts
export type CycleState =
  | "starting" | "running"
  | "waiting_user" | "waiting_permission" | "waiting_children"
  | "stopping" | "stopped" | "completed" | "error" | "crashed" | "recovering";

export interface CycleSummary {
  cycle: string;
  folderId: string;
  state: CycleState;
  goal: string;
  permissionMode: CyclePermissionMode;
  deadline: CycleDeadline;
  session: string;
  step: number;
  stage: { id: string; index: number; total: number | null; title: string; status: StageStatus } | null;
  pending_question_id: string | null;
  pending_permission_id: string | null;
  last_checkpoint: { step: number; ts: string } | null;
  created_at: string;
  updated_at: string;
  partial: boolean;
  sidecar: "running" | "exited" | "unknown";
}

export type StageStatus = "pending" | "running" | "done" | "failed" | "partial" | "aborted" | "skipped";

export interface CycleStagePlan {
  id: string;
  index: number;   // 1..total
  title: string;
  goal?: string;
}
```

`CycleSummary` не содержит абсолютных путей, pid, argv, env, текста секретов.

### 8.1. `cycle.grant`

Назначение: проверить черновик, показать карточку, выдать однократный grant. Процесс не запускается.

Запрос:

```json
{
  "type": "cycle.grant",
  "folderId": "11111111-1111-4111-8111-111111111111",
  "request_id": "22222222-2222-4222-8222-222222222222",
  "draft": {
    "goal": "Не терять черновики при переходах",
    "deadline": { "kind": "minutes", "minutes": 60 },
    "permissionMode": "ask",
    "skill": { "id": "auto" },
    "role": "lead",
    "stages": [
      { "id": "repro", "title": "Воспроизвести" },
      { "id": "fix", "title": "Исправить" },
      { "id": "verify", "title": "Проверить" }
    ],
    "snapshot": { "excludeAcknowledged": true },
    "network": "denied"
  }
}
```

Ответ:

```json
{
  "ok": true,
  "data": {
    "draftId": "33333333-3333-4333-8333-333333333333",
    "grantId": "44444444-4444-4444-8444-444444444444",
    "expires_at": "2026-11-30T22:15:00.000Z",
    "normalized": {
      "goal": "Не терять черновики при переходах",
      "deadline": { "kind": "minutes", "minutes": 60 },
      "permissionMode": "ask",
      "stages": [
        { "id": "repro", "index": 1, "title": "Воспроизвести" },
        { "id": "fix", "index": 2, "title": "Исправить" },
        { "id": "verify", "index": 3, "title": "Проверить" }
      ]
    },
    "snapshot": {
      "exclusions": [".env", "ключи", ".git", "node_modules", "symlinks", "ignored"],
      "note": "Снимок и список исключений будут проверены в safety-фазе"
    },
    "warnings": []
  }
}
```

Правила grant:

| Свойство | Значение |
|---|---|
| `kind` | `cycle` |
| scope | `folderId + draftId` |
| TTL | 15 минут (`900000 ms`) |
| one-shot | да; потребляется на `cycle.start(mode:"new")` |
| binding | `sha256(canonical(draft))`; изменение любого поля делает grant stale |
| хранение | память host; restart инвалидирует |
| условие выдачи | папка существует/realpath; нет активного цикла; DTO валиден; `excludeAcknowledged:true` |
| отзыв | `cycle.stop`, `folder.forget`, terminal, истечение, restart |
| ошибки | `cycle_active`, `invalid_request`, `forbidden` (папка), `grant_missing` |

Карточка запуска показывает ровно `normalized` + `snapshot.exclusions`; `Start` отправляет
`cycle.start`. Пользователь не может изменить DTO после выдачи grant без нового `cycle.grant`.

### 8.2. `cycle.start(mode:"new")`

Запрос:

```json
{
  "type": "cycle.start",
  "mode": "new",
  "folderId": "11111111-1111-4111-8111-111111111111",
  "draftId": "33333333-3333-4333-8333-333333333333",
  "grantId": "44444444-4444-4444-8444-444444444444",
  "request_id": "55555555-5555-4555-8555-555555555555"
}
```

Ответ (до `ready`/`cycle.started`):

```json
{
  "ok": true,
  "data": {
    "cycle": "66666666-6666-4666-8666-666666666666",
    "session": "20261130-221000-ab12cd",
    "state": "starting",
    "acceptedAt": "2026-11-30T22:10:00.000Z"
  }
}
```

Порядок:

1. Host проверяет `request_id` (идемпотентность), `draftId`/`grantId`, TTL, hash, one-shot и **атомарно списывает grant до любого `await`/spawn** (закрывая TOCTOU double-spend; при ошибке spawn grant остаётся потреблённым, не replay).
2. Под блокировкой `activeByFolder` (`<session.dir>/active-cycles.json` + `active-cycles.lock`): если уже есть `starting/running/waiting_*/stopping/recovering` — `cycle_active`.
3. Резервирует `folderId` записью `starting` (до spawn), чтобы параллельный commit не прошёл.
4. Создаёт `cycle`, `session` (формат `Session`), пишет config (`0600` atomic, с зафиксированным при `folder.choose`/`cycle.grant` `folder_token`), spawn sidecar.
5. Ждёт `ready` и ack на `start` (таймаут 5 с); только затем возвращает `starting`. `running` —
   только после `cycle.started` от sidecar. Если `ready`/ack нет — `sidecar_unavailable`, резерв `starting` снимается, grant не восстанавливается.

`request_id` повторно с тем же телом возвращает тот же `{cycle, session}`; с другим телом —
`invalid_request`.

### 8.3. `cycle.start(mode:"resume")`

Запрос:

```json
{
  "type": "cycle.start",
  "mode": "resume",
  "folderId": "11111111-1111-4111-8111-111111111111",
  "cycle": "66666666-6666-4666-8666-666666666666",
  "session": "20261130-221000-ab12cd",
  "request_id": "77777777-7777-4777-8777-777777777777"
}
```

Правила:

- Grant не требуется: scope не расширяется; но нужна подтверждающая карточка «Продолжить с шага N»
  и проверка, что `cycle`/`session` принадлежат этой папке.
- Host проверяет registry: цикл terminal/crashed/stopped, не активен; session-dir существует;
  `checkpoint.json` читаем (проверка версии — на sidecar).
- Sidecar получает `resume:true`, `session`; вызывает `resume_task`; эмитит `cycle.resumed`,
  `stage.started` (текущий stage), pending `question` (если есть).
- Если checkpoint отсутствует/повреждён — `error` с кодом `checkpoint_unreadable`, не «продолжено».
- `last_checkpoint.step` показывается в карточке; после resume UI пишет «шаги после checkpoint могли
  выполниться частично; сверьте diff».

### 8.4. `cycle.steer`

Запрос:

```json
{
  "type": "cycle.steer",
  "cycle": "66666666-6666-4666-8666-666666666666",
  "request_id": "88888888-8888-4888-8888-888888888888",
  "kind": "note",
  "text": "Сейчас только мобильная версия"
}
```

Ответ:

```json
{
  "ok": true,
  "data": { "accepted": true, "queued": true, "at": "2026-11-30T22:12:00.000Z" }
}
```

Правила:

- `kind:"note"` — уточнение к цели; `kind:"goal"` — смена цели, только после явного подтверждения
  пользователя (UI показывает «Отложить / Сменить цель»). Тихая смена цели запрещена.
- Sidecar кладёт текст в очередь; `AgentLoop` применяет на безопасной границе (после tool/шага) через
  `SteerTransport`; текущая атомарная запись не обрывается.
- События: `steer.accepted` (в очереди) → `steer.applied` (в контексте и checkpoint). Ответ RPC
  означает только принятие, не применение.
- Нельзя steer в terminal/crashed; `cycle_terminal`/`cycle_not_found`.
- Лимит очереди: 32 сообщения; сверх — `conflict: steer_queue_full`.

### 8.5. `cycle.stop`

Запрос:

```json
{
  "type": "cycle.stop",
  "cycle": "66666666-6666-4666-8666-666666666666",
  "request_id": "99999999-9999-4999-8999-999999999999",
  "mode": "interrupt",
  "reason": "owner clicked stop"
}
```

Ответ:

```json
{
  "ok": true,
  "data": { "accepted": true, "mode": "interrupt", "at": "2026-11-30T22:20:00.000Z" }
}
```

Правила:

- Grant не требуется: остановка всегда разрешена владельцу; проверяется только `cycle` и владение
  записью в registry.
- `graceful`: sidecar ставит `should_stop`; цикл завершает текущий tool/шаг, пишет checkpoint, отдаёт
  `stopped`; новые model calls не начинаются. Это единственный режим раннего среза; `Stopping…` до terminal, повторный Stop disabled.
- `interrupt`: поздняя фаза v0.0.2, только при `ready.capabilities` с `interrupt` (см. §17); без capability
  режим недоступен, UI скрывает/disabled с причиной. Ответ RPC не означает «уже прервано», только «принято».
- Идемпотентность: повтор с тем же `request_id` возвращает тот же ответ; после terminal — `accepted:true`
  с `alreadyTerminal:true` (не ошибка).
- Тайминги host для пользовательского `cycle.stop`: `stop_ack` 2 с; graceful target 30 с; затем SIGTERM; 2 с; SIGKILL. При `interrupt` короткий таймер `interrupt_grace_ms` (2000 мс) отменяется, если sidecar прислал `stop.deferred` (непрерываемый tool переходит на graceful budget). Для закрытия окна (`before-quit`/Tauri `ExitRequested`) действует единый shutdown budget **5000 мс** (`§18.1`). Терминальное состояние всегда фиксируется в registry, даже при hard kill (`crashed`/`hard_killed`).
- Прерванный шаг — `aborted`, не `passed`; итог `partial:true`.

### 8.6. `cycle.stopAll`

Запрос:

```json
{ "type": "cycle.stopAll", "request_id": "uuid", "mode": "graceful", "scope": "all" }
```

Ответ:

```json
{ "ok": true, "data": { "accepted": true, "cycles": ["uuid-1", "uuid-2"], "at": "..." } }
```

- Работает из любой папки/треда; не требует переключения.
- Host отправляет `stop` каждому активному циклу, затем эскалирует по таймингам §8.5.
- Подтверждение в UI: отдельный диалог «Остановить все циклы (N)?»; сам RPC подтверждения не требует,
  потому что кнопка уже за диалогом. Для API-теста допустим прямой вызов.
- Если цикл уже terminal — пропускается; ответ содержит только реально активные на момент вызова.
- Global stop не обходит grant/one-cycle; после остановки папки освобождаются.

### 8.7. `cycle.status`

Запрос:

```json
{ "type": "cycle.status", "folderId": "11111111-1111-4111-8111-111111111111" }
```

Ответ:

```json
{
  "ok": true,
  "data": {
    "server_time": "2026-11-30T22:30:00.000Z",
    "registry_version": 12,
    "cycles": [
      {
        "cycle": "66666666-6666-4666-8666-666666666666",
        "folderId": "11111111-1111-4111-8111-111111111111",
        "state": "waiting_permission",
        "goal": "Не терять черновики при переходах",
        "permissionMode": "ask",
        "deadline": { "kind": "minutes", "minutes": 60 },
        "session": "20261130-221000-ab12cd",
        "step": 7,
        "last_seq": 21,
        "stage": { "id": "fix", "index": 2, "total": 3, "title": "Исправить", "status": "running" },
        "children": [{ "child_id": "root.1", "role": "critic-general", "state": "working", "step": 2 }],
        "pending_question_id": null,
        "pending_permission_id": "aaaa...",
        "pending_questions": [],
        "pending_permission": {
          "permission_id": "aaaa...",
          "action": "write",
          "reason": "запись в src/a.ts",
          "risk": "medium",
          "files": ["src/a.ts"],
          "expires_at": "2026-11-30T22:32:00.000Z"
        },
        "last_checkpoint": { "step": 6, "ts": "2026-11-30T22:29:50.000Z" },
        "waiting_on": "permission",
        "created_at": "2026-11-30T22:10:00.000Z",
        "updated_at": "2026-11-30T22:29:50.000Z",
        "aborted": false,
        "partial": false,
        "sidecar": "running"
      }
    ]
  }
}
```

- `status` не спавнит sidecar; данные — registry + последний snapshot. По желанию host может послать
  `status` в живой sidecar с таймаутом 2 с; если не ответил — registry с `sidecar:"unknown"`.
- `last_seq`, `waiting_on`, `aborted`, `children` и полные DTO `pending_questions`/`pending_permission` обязательны для полного resync UI после `follow_gap` (`PROTOCOL.md §4.6`).
- `status` без `cycle` возвращает все циклы (для rail/global stop).
- Не отдавать `pid`, `argv`, `cwd`, `last_checkpoint.path`.

### 8.8. `cycle.follow`

Запрос:

```json
{ "type": "cycle.follow", "cycle": "66666666-6666-4666-8666-666666666666", "from_seq": 42 }
```

Ответ:

```json
{
  "ok": true,
  "data": {
    "subscription_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
    "cycle": "66666666-6666-4666-8666-666666666666",
    "from_seq": 42,
    "nextSeq": 44,
    "replayed": [ { "event": "step", "seq": 42 }, { "event": "step", "seq": 43 } ],
    "backlog_complete": true,
    "snapshot": { "state": "running", "step": 9, "stage": { "id": "fix", "index": 2, "total": 3 } }
  }
}
```

- `cycle.follow` — host-level подписка, **не** запускает процесс. Это не `stream.start`/`task.follow`,
  которые спавнят установленный CLI.
- `from_seq` — **inclusive** (первый запрашиваемый `seq`, по умолчанию `1`; при resync после `cycle.status` клиент передаёт `last_seq + 1` по `PROTOCOL.md §4.6`).
- `replayed` — из ring buffer host; live-события приходят через `onEvent`. Во время перехода `connection:"replaying"` renderer буферизует параллельные live-события (`out-of-order` буфер) и после ответа `cycle.follow` сливает `replayed + live` с дедупликацией по `seq`/`event_id`, чтобы не потерять и не продублировать события на стыке.
- Если `from_seq` меньше earliest ring — `ok:true` с `backlog_complete:false`, `warning:"follow_gap"` и `snapshot` (или ошибка `follow_gap`, если ring недоступен); UI применяет `snapshot` (или запрашивает `cycle.status` для `last_seq + 1`), затем live; историю до gap не выдумывает.
- Подписка живёт до terminal/отписки/перезагрузки renderer; host не требует отдельного `unfollow`
  (renderer просто перестаёт слушать). Для тестов допустим `subscription_id` в ответе.
- `cycle.follow` идемпотентен: повтор с тем же `from_seq` возвращает тот же replay (из ring).

### 8.9. `cycle.answer` (`ask_user`)

Запрос:

```json
{
  "type": "cycle.answer",
  "cycle": "66666666-6666-4666-8666-666666666666",
  "question_id": "q-0001",
  "request_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
  "answer": { "option_id": "local" }
}
```

Свободный ответ:

```json
{ "answer": { "text": "Только мобильная версия, desktop не трогать" } }
```

Ответ:

```json
{ "ok": true, "data": { "accepted": true, "question_id": "q-0001", "answered_at": "..." } }
```

Правила:

- Ровно одно из `option_id`/`text`; `option_id` входит в `options` вопроса; `text` 1..4000.
- `question_id` уникален в цикле; повтор того же ответа идемпотентен; другой ответ —
  `question_already_answered`.
- Ответ применяется на безопасной границе, до следующего model call; вопрос не обрывает запись.
- Вопрос не является permission: он не разрешает опасное действие. `can_ask_user:false` роли не
  могут задавать вопросы; основной агент — по конфигурации роли.
- Пока вопрос ждёт, `waiting_user`; независимые уже запущенные проверки могут продолжаться, но
  sidecar не выдумывает работу. Если независимой работы нет — model calls не выполняются.

### 8.10. `cycle.permission`

Запрос:

```json
{
  "type": "cycle.permission",
  "cycle": "66666666-6666-4666-8666-666666666666",
  "permission_id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
  "request_id": "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
  "decision": "allow_once"
}
```

Ответ:

```json
{ "ok": true, "data": { "accepted": true, "permission_id": "dddd...", "scope": "once", "expires_at": null } }
```

Правила:

- Решения: `allow_once` (одно действие), `allow_session` (до terminal цикла), `allow_project`
  (хранится в настройках проекта в app-data с TTL и явным подтверждением при включении, не в renderer), `deny` (опционально с `note` для «Своего ответа» — атомарный `deny + steer`).
- `allow_session/project` для `danger/secret`/`outside_folder`/`network`/`package_install`
  понижаются до `allow_once`; жёсткий пол не обходится.
- Единый lock ожидающего запроса: ответ принимается только для активного pending `permission_id` этого `cycle`, один раз, до `expires_at` (клик или клавиша не срабатывает на отозванном/заменённом запросе). После expiry/close/stop — `deny`.
- Renderer не может сам сгенерировать `permission_id` или изменить `action`; host сверяет с записью
  broker.
- `allow_project` пишется в app-data настройки (сброс доступен в Settings), не в папку проекта и не в checkpoint.

### 8.11. Сводная таблица операций

| Операция | Spawn | Grant | Меняет состояние | Основные ошибки |
|---|---|---|---|---|
| `cycle.grant` | нет | выдаёт `cycle` | draft в памяти | `cycle_active`, `invalid_request` |
| `cycle.start(new)` | да | потребляет | создаёт цикл, sidecar | `grant_*`, `cycle_active`, `sidecar_unavailable` |
| `cycle.start(resume)` | да | нет | возобновляет sidecar | `cycle_not_found`, `checkpoint_unreadable` |
| `cycle.steer` | нет | нет | очередь указаний | `cycle_terminal`, `steer_queue_full`, `payload_too_large` |
| `cycle.stop` | нет | нет | stopping | `cycle_not_found` |
| `cycle.stopAll` | нет | нет | все stopping | — |
| `cycle.status` | нет | нет | нет | `cycle_not_found` |
| `cycle.follow` | нет | нет | cursor/replay | `follow_gap` |
| `cycle.answer` | нет | нет | вопрос → ответ | `question_*` |
| `cycle.permission` | нет | нет | approval → решение | `permission_*` |
| `cycle.diff` | нет | нет | нет (читает snapshot vs workspace) | `cycle_not_found`, `forbidden` |
| `cycle.rollbackPreview` | нет | нет | нет (`Safe/Unsafe/Ignored`) | `cycle_not_found`, `forbidden` |
| `cycle.rollback` | нет | нет | откат файлов (только вне активного цикла) | `cycle_active`, `conflict`, `forbidden` |

---

## 9. Протокол sidecar (JSONL)

`[v0.0.2 — требуется]` Протокола в текущем коде нет. **Канон — `../PROTOCOL.md`**; ниже — клиентский вариант, который обязан быть приведён к нему (envelope `event`, `cycle`, `question_id`, `option_id`, `aborted`). Он не совпадает с codex-совместимым stdout `harness run --json` и не должен переиспользовать его как «уже готовый» cycle-протокол.

### 9.1. Формат

- Один JSON-объект на строку, UTF-8, `\n`.
- stdout — только протокол. Любой лог, traceback, print — stderr.
- Каждая команда имеет `id`; ответ — `ack`/`error` с тем же `id`.
- Неизвестная команда/поле — `error`, не падение.
- Версия протокола `v:1` в каждом объекте.
- Поля, которые не распознаны, отвергаются (`unknown_field`), а не игнорируются.
- Единый лимит кадра: **≤ 64 KiB (65 536 байт UTF-8 на строку/JSON-объект, включая `\n`)**; diff и тела файлов через протокол не гонять (diff идёт через host-RPC `cycle.diff`, при превышении — `payload_too_large`).
- Секреты и полные тела файлов не логируются; тексты вопросов/подтверждений санитизируются.

### 9.2. Команды stdin

```ts
type SidecarCommand =
  | { v: 1; id: string; cmd: "start"; cycle: string; session: string | null;
      resume: boolean; workspace: string; folder_token: string;
      goal: string; role: string; permission: CyclePermissionMode;
      engine_approval?: "careful" | "ultra"; deadline: CycleDeadline;
      stages?: CycleStagePlan[]; network: "denied" | "gate";
      limits?: { steps?: number; minutes?: number; tokens?: number; usd?: number } }
  | { v: 1; id: string; cmd: "steer"; request_id: string; kind: "note" | "goal"; text: string }
  | { v: 1; id: string; cmd: "stop"; mode: "graceful" | "interrupt";
      target: "cycle" | "child"; child?: string; reason?: string }
  | { v: 1; id: string; cmd: "answer"; question_id: string; option_id?: string; text?: string }
  | { v: 1; id: string; cmd: "permission"; permission_id: string; decision: "allow_once" | "allow_session" | "allow_project" | "deny"; note?: string }
  | { v: 1; id: string; cmd: "status" }
  | { v: 1; id: string; cmd: "shutdown" };
```

Пример `start`:

```json
{"v":1,"id":"cmd-1","cmd":"start","cycle":"66666666-6666-4666-8666-666666666666","session":"20261130-221000-ab12cd","resume":false,"workspace":"/home/user/project","folder_token":"sha256:...","goal":"Не терять черновики при переходах","permission":"ask","engine_approval":"careful","deadline":{"kind":"minutes","minutes":60},"stages":[{"id":"repro","index":1,"title":"Воспроизвести"},{"id":"fix","index":2,"title":"Исправить"}],"role":"lead","network":"denied"}
```

`folder_token` — `sha256(realpath(workspace))`, вычисленный host-ом; sidecar сверяет с config. Это
защита от подмены папки между grant и spawn.

### 9.3. Ответы на команды

```jsonl
{"v":1,"id":"cmd-1","ok":true,"cmd":"start","result":{"cycle":"...","session":"..."}}
{"v":1,"id":"cmd-2","ok":false,"cmd":"steer","error":{"code":"cycle_terminal","message":"cycle already finished","retryable":false}}
```

`ack` на `start` отправляется после создания Session/AgentLoop, но до первого model call.

### 9.4. События stdout

Конверт и полный набор `event` — `../PROTOCOL.md §2/§5`. В каждом событии обязательны `v`, `event`,
`event_id`, `seq`, `cycle`, `session`, `ts`, `agent`; `step`, `stage_id`, `partial`, `aborted`, `effect`
добавляются, когда применимы. Ниже — payload-часть; `event` — единственный дискриминатор.

```ts
interface ReadyHandshake {
  v: 1;
  event: "ready";
  event_id: string;
  ts: string;
  sidecar_version: string;
  capabilities: ("ask_user" | "stage" | "interrupt" | "permission" | "follow" | "per_child_stop")[]; // stop_all — host capability; per_child_stop — 6 late
}

interface EventEnvelope {
  v: 1;
  event: string;
  event_id: string;
  seq: number;        // >= 1; cycle.started = 1
  cycle: string;
  session: string | null;
  ts: string;
  step?: number | null;
  agent: string;
  stage_id?: string | null;
  partial?: boolean;
  aborted?: boolean;
  effect?: "none" | "applied" | "unknown";
}

type SidecarCycleEvent = EventEnvelope & (
  | { event: "cycle.started"; goal: string; permission: CyclePermissionMode;
      engine_approval: "careful" | "ultra"; deadline: CycleDeadline; stages: StageView[] }
  | { event: "cycle.resumed"; from_step: number; stage: StageView | null }
  | { event: "cycle.recovered"; previous_cycle: string; checkpoint: unknown; warning: string }
  | { event: "stage.started"; stage: StageView }
  | { event: "stage.finished"; stage: StageView;
      status: "done" | "failed" | "partial" | "aborted" | "skipped";
      summary: string; evidence?: string[]; not_checked?: string[]; files?: string[] }
  | { event: "step"; step: number; action: string;
      phase: "started" | "completed" | "failed" | "aborted"; note?: string }
  | { event: "step.aborted"; step: number; action: string;
      effect: "none" | "applied" | "unknown"; reason: string }
  | { event: "child.started"; child_id: string; parent: string; role: string;
      goal: string; background: boolean; max_turns: number;
      model?: string; read_only?: boolean }
  | { event: "child.finished"; child_id: string;
      status: "completed" | "partial" | "failed" | "stopped";
      summary: string; stop_reason: string; partial: boolean }
  | { event: "permission.request"; permission_id: string; action: string;
      reason: string; risk: "low" | "medium" | "high"; files?: string[]; expires_at: string }
  | { event: "permission.resolved"; permission_id: string;
      decision: "allow_once" | "allow_session" | "allow_project" | "deny";
      by: "owner" | "timeout" | "disconnect" }
  | { event: "question"; question_id: string; text: string;
      options?: { id: string; label: string; description?: string }[];
      default?: string; why?: string; step: number; stage_id?: string; branch: string; source: string }
  | { event: "question.answered"; question_id: string;
      answer: string; by: "owner" | "stop" }
  | { event: "steer.accepted"; request_id: string; kind: "note" | "goal" }
  | { event: "steer.applied"; request_id: string; step: number }
  | { event: "checkpoint"; step: number; path: string; reason: string; durable: true }
  | { event: "stopping"; mode: "graceful" | "interrupt"; request_id: string; target: "cycle" | "child" }
  | { event: "stop.deferred"; mode: "graceful" | "interrupt"; request_id: string;
      tool: string; effect: "none" | "applied" | "unknown" }
  | { event: "stopped"; reason: StopReason; partial: true; aborted: boolean;
      effect: "none" | "applied" | "unknown";
      last_checkpoint: { step: number; ts: string } | null; aborted_step?: number }
  | { event: "finished"; summary: string; partial: boolean; stop_reason: FinishReason;
      exit_code: number; stage?: StageView; limitations?: string }
  | { event: "error"; code: string; message: string; fatal: boolean; step?: number }
  | { event: "heartbeat"; step: number; elapsed_ms: number; activity: string }
  // [P0 OPEN: требует синхронизации с PROTOCOL.md §4/§5 до фаз 4+]
  | { event: "usage"; input_tokens: number; output_tokens: number; cached_tokens?: number;
      source: "provider" | "estimated" | "not_tracked"; model_id: string;
      role: string; stage_id?: string | null; cost_usd?: number | null }
  | { event: "budget.warning"; used_pct: number; limit: number; currency?: string }
);

type StopReason =
  | "user" | "deadline" | "budget_exceeded" | "seconds_exhausted" | "model_error"
  | "protocol_errors" | "child_crash" | "crash" | "window_close" | "interrupt"
  | "disconnect" | "shutdown";
type FinishReason =
  | "finish" | "stopped" | "deadline" | "budget_exceeded" | "seconds_exhausted"
  | "error" | "model_error" | "protocol_errors" | "child_crash";
```

`question.answered.answer` — строка `option_id` или свободный текст; host нормализует
`answer:{optionIndex}` в `option_id` до выдачи renderer, в wire индекса нет.

`StageView`:

```ts
interface StageView {
  id: string;
  index: number;   // 1..total
  total: number | null;   // null = неизвестно; UI показывает «Этап N» без /M
  title: string;
  status: StageStatus;
}
```

Правила событий:

1. `seq` монотонен на цикл, начинается с 1 (`cycle.started` получает `seq: 1`); host отвергает дыры; дубликат `(cycle, seq, event_id)` игнорируется, тот же `seq` с другим payload — `sidecar_protocol`.
2. `ready` — первое сообщение процесса (`ReadyHandshake`, **вне `EventEnvelope` и `seq >= 1` цикла**, без `seq` и `cycle`); `event_id` — UUID; host не показывает его в UI и не нумерует в потоке цикла.
3. `cycle.started` — после успешного создания сессии; получает `seq: 1`; не считать его успехом цикла.
4. `stage.started` — для первого stage сразу после `cycle.started`; ровно один активный stage.
5. `checkpoint` — только после durable записи `Session.write_checkpoint`; `durable:true` не врут.
6. `stopped`/`finished` — terminal; после них допускается только `checkpoint`/`error` о закрытии
   (host их не применяет к состоянию, только audit).
7. `partial:true` для любого stopped/error/crash/resume-with-gap; `finished partial:false` — только
   честный `finish` без partial.
8. `question` и `permission.request` не теряются при backpressure.
9. `heartbeat` не чаще 1/с; host может отбрасывать.
10. stdout flush после каждой строки; при EOF sidecar завершает цикл graceful (если не terminal).

### 9.5. Состояния sidecar

```mermaid
stateDiagram-v2
  [*] --> spawned
  spawned --> ready: ready
  ready --> starting: start
  starting --> running: cycle.started
  running --> waiting_permission: permission.request
  waiting_permission --> running: permission.resolved allow
  waiting_permission --> running: permission.resolved deny
  running --> waiting_user: question
  waiting_user --> running: answer
  running --> waiting_children: child.started
  waiting_children --> running: child.finished (последний)
  running --> stopping: stop graceful
  running --> stopping: stop interrupt
  waiting_user --> stopping: stop/close
  waiting_permission --> stopping: stop/close
  waiting_children --> stopping: stop/close
  stopping --> stopped: checkpoint + stopped
  stopping --> killed: hard kill / interrupt timeout
  running --> finished: finish
  running --> error: fatal error
  finished --> [*]
  stopped --> [*]
  error --> [*]
  killed --> [*]
```

`waiting_children` — реальное состояние, только пока дети выполняются; локальный `wait_children`
синхронный, поэтому очередь не выдаётся за параллельность. `interrupt` — **mode** состояния
`stopping`, а не отдельное состояние; наружу отдаётся `stopping` + `mode`.

### 9.6. Коды выхода и сигналы

| Код/сигнал | Значение | Host |
|---|---|---|
| 0 + `finished` | штатное завершение | `completed` |
| 0 или 1 + `stopped` | штатная остановка (`exit 1` — `stopped` без успеха) | `stopped` |
| 130 | interrupt (polling) | `stopped`/`aborted`, warning |
| 143 (SIGTERM) | host попросил завершиться | `crashed` или `stopped`, по terminal event |
| 137 (SIGKILL) | hard kill | `crashed`, `hard_killed:true` |
| иной | crash | `crashed`, recovery banner |

Host никогда не выводит `completed` из кода 0 без `finished partial:false`.

---

## 10. Нормализация событий

### 10.1. Pipeline

```text
sidecar stdout line
  -> JSON.parse (line <= 64 KiB)
  -> schema check (v, event, event_id, cycle, seq, required fields)
  -> seq/event_id check (monotonic, dedupe, no gap after terminal)
  -> redact/sanitize (message, question, permission reason, note)
  -> normalize event/payload (aliases `type`/`cycleId`/`questionId`/`optionIndex`/`interrupted` — только здесь)
  -> CycleEvent + summary patch
  -> registry cursor / ring buffer
  -> BrowserWindow.webContents.send(EVENT_CHANNEL, {kind:"cycle", event})
```

Нормализация выполняется в host, не в renderer. Renderer не видит сырые объекты sidecar.

### 10.2. Канонические типы

| Sidecar event | CycleEvent.event | Обновляет summary | Примечание |
|---|---|---|---|
| `cycle.started` | `cycle.started` | state=running, session, goal | не успех |
| `cycle.resumed` | `cycle.resumed` | state=running, step | warning после crash |
| `stage.started` | `stage.started` | stage | ровно один активный |
| `stage.finished` | `stage.finished` | stage.status | остальные stages — pending |
| `step` | `step` | step, last action | `started`→`completed` коалесцируются по step |
| `child.started` | `child.started` | state=waiting_children (если ожидаются) | не блокирует уже запущенные ветки |
| `child.finished` | `child.finished` | возврат `running` при последнем активном | `partial` пробрасывается |
| `permission.request` | `permission.request` | pending_permission_id, state=waiting_permission | не терять |
| `permission.resolved` | `permission.resolved` | pending_permission_id=null; state=`running` (если нет иных ожиданий) | возврат из `waiting_permission` |
| `question` | `question` | pending_question_id, state=waiting_user | не терять; FIFO-очередь |
| `question.answered` | `question.answered` | обновление очереди; state=`running`, когда очередь пуста (или `waiting_children`) | возврат из `waiting_user` |
| `steer.accepted` | `steer.accepted` | — | не применено |
| `steer.applied` | `steer.applied` | step | применено |
| `checkpoint` | `checkpoint` | last_checkpoint | durable |
| `stopping` | `stopping` | state=stopping | — |
| `stopped` | `stopped` | state=stopped, partial | terminal |
| `finished` | `finished` | state=completed/error, partial | terminal |
| `error` | `error` | state=error, если fatal | terminal |
| `heartbeat` | `heartbeat` | elapsed/activity | throttle 1/с |

### 10.3. Truth table терминальных состояний

| Условие | `state` | `partial` | UI |
|---|---|---|---|
| `finished {partial:false, stop_reason:"finish"}` | `completed` | false | «Цикл завершён» |
| `finished {partial:true}` | `stopped`/`error` по `stop_reason` | true | «Завершён частично», не успех |
| `finished {partial:false}` с любым `stop_reason` кроме `finish` | `error` (`sidecar_protocol`) | true | ошибка протокола, не успех |
| `stopped {aborted:false}` | `stopped` | true | «Остановлено» |
| `stopped {aborted:true, effect:"none"}` | `stopped` | true | «Прервано, эффекта нет» |
| `stopped {aborted:true, effect:"applied"}` | `stopped` | true | «Прервано, шаг применён» |
| `stopped {aborted:true, effect:"unknown"}` | `stopped` | true | «Прервано, эффект неизвестен; сверьте diff» |
| `finished {partial:true, stop_reason:"budget_exceeded"}` | `stopped` | true | «Бюджет исчерпан» |
| `finished {partial:true, stop_reason:"seconds_exhausted"}` | `stopped` | true | «Лимит времени исчерпан» |
| `finished {partial:true, stop_reason:"model_error"}` | `error` | true | «Ошибка модели после повторов» |
| `finished {partial:true, stop_reason:"protocol_errors"}` | `error` | true | «Лимит protocol-ошибок» |
| `finished` `{partial:true, stop_reason:"child_crash"}` | `error` | true | «Дочерний агент упал; итог неполный» |
| `error {fatal:true, code:"model_error"}` | `error` | true | причина, resume |
| `error {fatal:true, code:"protocol_errors"}` | `error` | true | причина, resume |
| `waiting_children` | `waiting_children` | false | «Дети работают»; не terminal, не успех |
| `child.finished {status:"failed"}` / `{status:"stopped"}` | root продолжает или terminal | true у ребёнка | ребёнок не `completed`; root без `finished partial:false` не успех |
| `child.finished {status:"completed", partial:false}` | root продолжает | false | только ребёнок, не весь цикл |
| exit без terminal (`crash`) | `crashed` | true | «Связь потеряна; checkpoint N» |
| hard kill | `crashed` | true | «Процесс завершён принудительно» |
| close с checkpoint | `stopped` | true | «Закрытие; последняя точка N» |
| close без checkpoint | `crashed` | true | предупреждение, не «пауза» |

`completed` невозможно без `finished partial:false` **и** `stop_reason:"finish"`. `stopped`/`error`/`crashed` никогда не «успех». `budget_exceeded`/`seconds_exhausted` — это лимиты, а не ошибка провайдера; `model_error`/`protocol_errors` — terminal error, не `finished`. `child_crash` не делает root `completed`: если корень не закончил `finish partial:false`, итог неполный. Никакая комбинация `step`/`checkpoint`/exit code не даёт `completed`.

### 10.4. Порядок, дубликаты, gaps

- `seq` из sidecar — единственный порядок. Host не сортирует по `ts`.
- Дубликат `(cycle, seq, hash)` игнорируется; дубликат seq с другим payload — `sidecar_protocol`,
  цикл останавливается (нельзя молча выбрать одно из двух).
- Gap после terminal — игнорируется; gap до terminal — `follow_gap`, UI resync через `status`/resume.
- Terminal event фиксируется до отправки в renderer и в registry; повторная доставка идемпотентна.
- Ring buffer: 2000 событий или 5 MiB на цикл; earliestSeq. Heartbeat не хранится.

### 10.5. Редакция

Sidecar редактирует секреты до записи в session journal и stdout. Host дополнительно:

- вырезает `HARNESS_*` значения, похожие на ключи/токены;
- ограничивает `message` 4 KiB, `question.text` 2 KiB, `permission.reason` 1 KiB;
- не отдаёт абсолютные пути: `files` — только relative to workspace; путь падает в `forbidden`, если
  выходит за root;
- не отдаёт stderr, traceback, argv, env, raw JSON.

---

## 11. State store

### 11.1. Четыре хранилища и их владельцы

| Хранилище | Владелец | Где | Что хранит | Переживает restart |
|---|---|---|---|---|
| Session journal/checkpoint | `Session` (Python) | `<session.dir>/<session>/` | messages, step, children, stage, applied steers, transcript | да |
| Cycle registry | `CycleSupervisor` / sidecar | `<session.dir>/active-cycles.json` (с отдельным постоянным `active-cycles.lock` + `atomic_write`) | summary, cursors, terminal, resume info, межпапочный реестр для global stop | да |
| Event ring | `CycleSupervisor` (host) | память | последние события для follow | нет |
| Renderer UI store | Renderer | локальный UI-store (не session-dir) | `threads`, `pinned` (задачи/проекты), `drafts` (текст и `useStudioDiffDrafts`), активный вид (`C-UX-012`: сейчас `useState` → `OPEN`) | да (после `UI-04`) |

`renderer` никогда не пишет в session-dir и не является источником истины для цикла. Канонический и единственный путь межпапочного реестра активных циклов (не в проектной папке) — `<session.dir>/active-cycles.json` (`SCOPE.md §4`, `ENGINE-PLAN.md §8.1`); второй реестр `<appData>/harness-desktop/cycles.json` не создаётся.

### 11.2. Cycle registry schema

```json
{
  "version": 1,
  "cycles": {
    "66666666-6666-4666-8666-666666666666": {
      "cycle": "66666666-6666-4666-8666-666666666666",
      "folderId": "11111111-1111-4111-8111-111111111111",
      "folderToken": "sha256:...",
      "session": "20261130-221000-ab12cd",
      "state": "running",
      "goal": "Не терять черновики при переходах",
      "permissionMode": "ask",
      "deadline": { "kind": "minutes", "minutes": 60 },
      "created_at": "2026-11-30T22:10:00.000Z",
      "updated_at": "2026-11-30T22:29:50.000Z",
      "lastSeq": 41,
      "last_checkpoint": { "step": 40, "ts": "2026-11-30T22:29:50.000Z" },
      "stage": { "id": "fix", "index": 2, "total": 3, "status": "running" },
      "pending_question_id": null,
      "pending_permission_id": null,
      "terminal": null,
      "sidecar": { "pid": 12345, "startedAt": "2026-11-30T22:10:01.000Z", "token": "..." }
    }
  },
  "activeByFolder": {
    "11111111-1111-4111-8111-111111111111": "66666666-6666-4666-8666-666666666666"
  }
}
```

Правила:

- `folderToken` — хэш realpath; raw path хранится в `ShellStore` (существующий `store.ts`), не в registry.
- `sidecar.pid` — только для внутренней диагностики; не отдаётся renderer. PID без `token`/`startedAt`
  не используется для kill после restart.
- `lastSeq` обновляется вместе с событием; registry пишется debounce 250 мс, terminal — сразу.
- Атомарная запись: temp + `fsync` + `rename`, режим `0600`, каталог `0700`.
- Никаких grants, answer-текстов, permission-причин и секретов в registry.
- `terminal` фиксируется один раз; последующие события не меняют state.

### 11.3. Renderer store

```ts
type QuestionEvent = Extract<CycleEvent, { event: "question" }>;
type PermissionRequestEvent = Extract<CycleEvent, { event: "permission.request" }>;

interface CycleUiState {
  summary: CycleSummary | null;
  events: CycleEvent[];           // bounded 2000, dedupe by seq/event_id
  stage: StageView | null;
  pendingQuestions: QuestionEvent[]; // FIFO-очередь; активный — pendingQuestions[0], остальные +N more waiting
  pendingPermission: PermissionRequestEvent | null;
  connection: "live" | "replaying" | "stale";
  replayBuffer: CycleEvent[];     // out-of-order буфер live-событий во время replaying для слияния с cycle.follow
  lastSeq: number;
}
```

Reducer:

- `cycle.started/resumed` — установить summary, сбросить stale.
- `stage.*` — обновить stage; не рисовать этапы, которых нет в событиях.
- `step` — обновить step/последнюю активность; не считать `step` завершением. Последовательные завершённые read-only вызовы (`read`, `search_files`/`grep`, `list_dir`) внутри этапа/хода сворачиваются инкрементально через группирующее дерево (`Group Definitions` / `GroupTree` на уровне ссылок, без `O(N)`-пересчёта всей ленты при каждом шаге и без разрыва при подгрузке страниц): ключ группы формируется детерминированно как `(agent, stage_id ?? "main", first_seq)` (длительность считается по `ts` от `started` до `completed`), мутирующие `write`, `error`, `permission` и `question` разрывают группу и остаются видимыми, а раскрытое пользователем состояние группы сохраняется при слиянии `replay + live` (`cycle.follow`).
- `usage` / `budget.warning` (`[P0 OPEN]` до синхронизации `PROTOCOL.md §5`) — накапливать метрики по фактическому `model_id` (резолвя `inherit` через `child.started.model`), ролям (`root/lead`, субагенты; `reviewer` — под gate `DECISIONS.md §6 D11`) и этапам (только при capability `stage`); на `80%` показывать неблокирующий баннер без кражи фокуса. `0.5 fake` маркируется префиксом `Fake ·`.
- `question`/`permission.request` — добавить в `pendingQuestions` / установить `pendingPermission` (при повторном `id` не дублировать); при переходе `waiting_*` обновлять `summary.state`.
- `question.answered`/`permission.resolved` — удалить из `pendingQuestions` / сбросить `pendingPermission`, свернуть карточку в строку «Выбрано: …» и вернуть `summary.state` в `running` (если очередь пуста и нет `waiting_children`).
- `stopped/finished/error` — terminal; отключить действия, кроме итога/повтора.
- `heartbeat` — обновить таймер, не добавлять в ленту.

Renderer при reload: `cycle.status` (все/по папке) → для активного цикла переходит в `connection:"replaying"`, буферизует live `onEvent` в `replayBuffer` и вызывает `cycle.follow(from_seq=1)` (или `last_seq + 1` после snapshot), затем сливает `replayed + replayBuffer` по `seq`/`event_id` без дыр; если ring пуст — применяет snapshot + `pendingQuestions`/`pendingPermission` из `cycle.status` и показывает «история до перезапуска недоступна», не выдумывая шаги.

### 11.4. Восстановление реестра

При старте host:

1. Читает `<session.dir>/active-cycles.json` под `active-cycles.lock`; повреждённый/неизвестной версии — переименовывает в `.corrupt-<ts>` и начинает с пустого, показывает notice.
2. Для каждой записи: проверяет `folderId` в `ShellStore`, `session` по формату, `lastSeq`.
3. Если `state` активный, но sidecar не является child этого host-а: не убивает по PID; проверяет
   `session-dir/checkpoint.json` (mtime/версия) и помечает `recovering`/`crashed`; UI предлагает
   Resume или Stop.
4. `starting` без `cycle.started` → `crashed`; `stopping` без terminal → `crashed`/`stopped` с
   warning.
5. `activeByFolder` перестраивается только по реально активным записям; stale освобождается.
6. Grants не восстанавливаются.

### 11.5. Host state machine

```mermaid
stateDiagram-v2
  [*] --> idle
  idle --> granting: cycle.grant
  granting --> granted: grant issued
  granted --> starting: cycle.start(commit)
  granted --> idle: TTL / cancel
  starting --> running: cycle.started
  starting --> crashed: spawn/ready failure
  running --> waiting_user: question
  waiting_user --> running: answer (очередь пуста)
  waiting_user --> stopping: stop / close
  waiting_user --> error: error fatal / child_crash
  waiting_user --> crashed: sidecar exit / hard kill
  running --> waiting_permission: permission.request
  waiting_permission --> running: allow/deny
  waiting_permission --> stopping: stop / close
  waiting_permission --> error: error fatal / child_crash
  waiting_permission --> crashed: sidecar exit / hard kill
  running --> waiting_children: child.started
  waiting_children --> running: child.finished (последний)
  waiting_children --> stopping: stop / close
  waiting_children --> error: error fatal / child_crash
  waiting_children --> crashed: sidecar exit / hard kill
  running --> stopping: stop / stopAll / close
  stopping --> stopped: stopped
  stopping --> error: error fatal
  stopping --> crashed: timeout / hard kill / sidecar exit
  running --> completed: finished partial=false
  running --> stopped: finished partial=true / stopped
  running --> error: error fatal / child_crash
  running --> crashed: sidecar exit без terminal
  crashed --> recovering: resume requested
  stopped --> recovering: resume requested
  recovering --> running: cycle.resumed
  recovering --> error: checkpoint_unreadable / error fatal
  recovering --> crashed: spawn failure / exit
  completed --> [*]
  stopped --> [*]
  error --> [*]
  crashed --> [*]
```

`granted` живёт только в памяти; после restart его нет. `starting` резервирует папку; `running` и
`waiting_*` — активные состояния. `crashed` и `stopped` могут быть возобновлены только явным
`cycle.start(mode:"resume")`; `completed/error` — терминальные.

---

## 12. Один цикл на проект

### 12.1. Определение проекта

Проект = привязанная папка (`folderId`) с реальным путём (`realpath`, не symlink), выбранная нативным
диалогом. Один и тот же путь, привязанный дважды, дедуплицируется существующим `ShellStore.addFolder`.

### 12.2. Инвариант

- Не более одного цикла в состоянии `granted/starting/running/waiting_user/waiting_permission/waiting_children/stopping/recovering`
  на `folderId`.
- `cycle.grant` проверяет `activeByFolder` и отказывает `cycle_active` с `activeCycleId`.
- `cycle.start(commit)` повторно проверяет под блокировкой; между grant и commit другой цикл мог
  стартовать.
- `starting` резервируется до spawn; если spawn не удался — резерв снимается.
- Sidecar получает `folderToken`; при несовпадении с config — `folder_mismatch`, цикл не стартует.
- В разных папках циклы идут параллельно; это не ошибка.
- Навигация по тредам/папкам не меняет `activeByFolder` и не останавливает цикл.
- `cycle.stopAll` освобождает все папки после terminal.

### 12.3. Гонки

| Гонка | Решение |
|---|---|
| Два `cycle.grant` одновременно | оба могут выдать grant, но commit только один: `activeByFolder` под lock |
| Grant истёк между карточкой и Start | `grant_expired`; новый grant, карточка обновляется |
| Два commit с одним grant | первый потребляет; второй `grant_consumed` |
| Commit с изменённым DTO | hash mismatch → `grant_stale` |
| Sidecar упал сразу после spawn | запись `crashed`; папка освобождается; resume возможен |
| Host упал между reserve и spawn | `starting` без процесса → `crashed`; grant не восстанавливается |

---

## 13. Global stop

### 13.1. UI

- Поздняя фаза v0.0.2, только при host-bridge capability `stop_all` (из `app.info`/`cycle.status`, не из `ready.capabilities` per-folder sidecar); ранний срез показывает локальный Stop и не рисует выдуманный global badge.
- Индикатор `↻ N циклов` в боковом рейле/панели, всегда видим, независимо от открытой папки/треда.
- Клик открывает список: цель, папка, state, stage, «Открыть», «Стоп».
- `Стоп всех` — отдельная кнопка с диалогом подтверждения; доступна из любой папки.
- Пока цикл ждёт permission/question, global stop всё равно доступен.
- Глобальный `Стоп` не скрывается при переходе в другую папку и не требует `folderId`.
- Каждый цикл в списке останавливается одним и тем же `cycle.stop`; `Стоп всех` — `cycle.stopAll`, не набор permission-карточек.

### 13.2. Поведение

1. Renderer `cycle.status` (без фильтра) → список активных.
2. `cycle.stopAll {mode}`; host фиксирует `stopping` для каждого, шлёт `stop`. Ранний срез: `mode:"graceful"`; `interrupt` и `mode:"interrupt"` — только при capability `interrupt` в поздней фазе.
3. Ждёт terminal до 30 с (graceful) / 2 с (interrupt).
4. Не ответившим — SIGTERM, через 2 с — SIGKILL; state `crashed`/`hard_killed`, не `stopped` без
   terminal.
5. Каждый цикл получает terminal event в UI; итог/предупреждение честные.
6. После terminal записи остаются в registry (terminal), `activeByFolder` очищается.

### 13.3. Ограничения

- Global stop не отменяет уже записанные файлы; откат — отдельная safety-функция.
- Global stop не обещает, что текущий tool не выполнился; UI пишет «прервано, шаг мог завершиться».
- Если sidecar завис в uninterruptible syscall, SIGKILL — единственный выход; checkpoint остаётся
  последним durable.

---

## 14. Permissions broker

### 14.1. Текущая модель и разрыв

`[сейчас]` engine: `ultra/careful/smart/always/never` (`safety.py:16`); порядок
`allowlist → danger/secret → confirm → JEV → PreToolUse → tool → PostToolUse` (`loop.py:693-760`);
`never` обходит hard floor; сеть (`web_search/web_fetch`) в `READ_ONLY_ACTIONS` и не спрашивается.
`Deps.approval_mode` по умолчанию `"never"` (`loop.py:801`). UI показывает локализованную заглушку
`t("Local","Локально")` (`studio.tsx:126`), а не режим.

`[v0.0.2 — требуется]`: broker в host + mapping UI-режимов на engine. Это не «новый engine-режим»:
wire-enum `read_only|ask|full` (UI-label для `read_only` — «read-only») — режимы клиента, которые sidecar переводит в `careful/ultra` и allowlist; default `ask`; `never` отсутствует; `Local`/«Локально» — не режим.

### 14.2. Mapping

| UI | Engine `approval_mode` | `allowed_tools` (role ∩) | Сеть | Поведение |
|---|---|---|---|---|
| `read_only` (UI label «read-only») | `careful` | только `READ_ONLY_TOOLS` (`read`, `search_files`, `skill_view`, `code_search`, `wait_children`) + `finish`, `jev_ask` (без MCP `D29`) | `denied` | запись/spawn/сеть/MCP невозможны; hard floor остаётся |
| `ask` | `careful` | роль, кроме сетевых, если `network:"denied"` | `denied`/`gate` | каждое mutating действие спрашивает |
| `full` | `ultra` | роль | `gate` (отдельное разрешение) | рутина без вопросов; danger/secret спрашивают |

Правила:

- `never` **никогда** не выставляется из UI/sidecar. Тест: строка `never` отсутствует в mapping.
- `smart/always` не используются как UI-режимы; только совместимость.
- `read_only` роли (критики/клиенты) блокируют `write` даже в `full`.
- `spawn` ребёнка — пересечение прав; повышение невозможно.
- Сеть — отдельное разрешение; до `network-gate` циклические сетевые действия выключены на уровне
  allowlist, UI это показывает.
- `ask_user` не является approval и не разрешает действие.

### 14.3. Approval flow

```mermaid
sequenceDiagram
  participant L as AgentLoop
  participant S as Sidecar
  participant H as PermissionBroker
  participant R as Renderer
  L->>S: confirm(label, reason) блокируется
  S->>H: permission.request {permission_id, action, reason, risk, files, expires_at}
  H->>H: validate against policy, pending map
  H-->>R: onEvent permission.request
  R->>H: cycle.permission {decision}
  H->>H: validate id, one-shot, scope, expiry
  H-->>S: permission {decision}
  S->>L: confirm returns true/false
  L->>S: step continues or denied
  S-->>H: permission.resolved
  H-->>R: onEvent permission.resolved
```

### 14.4. Контракт approval

- `permission_id` — UUID, генерируется sidecar/host; renderer не создаёт.
- Обязательные поля: `action` (машинное имя), `reason` (человеческий текст), `risk`, `files`
  (relative), `expires_at`.
- `allow_once` — одно действие; `allow_session` — до terminal; `allow_project` — persisted настройка
  проекта (app-data), не в папке.
- `deny`/expiry/close/disconnect → sidecar получает отказ; действие не выполняется; цикл продолжает
  альтернативу или завершает шаг.
- Запись ответа: id, decision, scope, timestamp; без текста секретов.
- `danger/secret/outside_folder/network/package_install` — минимум `allow_once`; `allow_session/
  project` понижаются.
- Повторный ответ другого решения — `permission_already_resolved`; повтор того же — идемпотентен.
- Открытая карточка при terminal/stop — автоматически `deny` с `by:"disconnect"`.

### 14.5. Ask_user vs permission

| Свойство | `ask_user` (question) | permission approval |
|---|---|---|
| Смысл | агенту нужна информация/выбор | агенту нужно разрешение на действие |
| Кто инициирует | модель (действие `ask_user`) | engine gate (`confirm`) |
| Ответ | вариант/свободный текст | allow/deny + scope |
| Влияет на права | нет | да, только на конкретное действие |
| Состояние | `waiting_user` | `waiting_permission` |
| Роли | `can_ask_user` | пересечение ролей/режима |
| Таймаут | нет (до stop/deadline) | 120 с default |
| Обход прав | нет | нет; hard floor остаётся |

---

## 15. `ask_user` в v0.0.2

### 15.1. Статус

`[сейчас]` действия нет (`actions.py:25-41`); `jev_ask` — вопрос к JEV, не владельцу.
`[v0.0.2 — требуется]` + `[engine work]`: UI/fake-core обязан показывать `question` в фазе 0.5; реальный engine получает работу `ask_user` в поздней фазе 6 (`SCOPE.md §1`). Контракт ниже обязателен для клиента и sidecar; **канон — `../PROTOCOL.md §7`** (options-объекты, `default` = id, `answer` = `option_id|text`, `question_id`, `questions.jsonl`).

### 15.2. Engine-контракт

- `ACTIONS["ask_user"] = ActionSpec("ask_user", ("id", "text"), ("options", "default", "why"),
  handler="loop")`.
- Валидация: `id` `[A-Za-z0-9_-]{1,64}`, уникален в цикле; `text` 1..2000; `options` 2..4 объекта
  `{id,label,description?}` (label 1..200); `default` — id опции; `why` 0..500.
- `can_ask_user` роли: false для критиков/клиентов/ревьюеров; true для основного агента только если
  роль/проект разрешает. `can_ask_user:false` → действие отклоняется как protocol/role error, не
  выполняется.
- Loop: после проверки allowlist/прав, но до любого tool; не требует `confirm`; не обходит
  `danger/secret` (вопрос не выполняет действие).
- Состояние `waiting_user`; модель не вызывается; текущий tool не запускается.
- Ответ применяется на безопасной границе, до следующего model call.
- `id` и ответ сохраняются в `<session.dir>/<session>/questions.jsonl` (atomic), не в
  `checkpoint.json`; это очередь, а не второй checkpoint.
- На resume: незавершённый вопрос читается из `questions.jsonl` и эмитится снова; ответ идемпотентен.
- При stop/close/deadline: вопрос помечается `cancelled`, итог `partial:true`, вопрос не теряется.

### 15.3. Сообщения

Событие:

```json
{
  "v": 1,
  "event": "question",
  "event_id": "ev-14",
  "cycle": "...",
  "session": "...",
  "seq": 14,
  "ts": "2026-11-30T22:14:00.000Z",
  "agent": "root",
  "question_id": "q-0001",
  "text": "Мобильная версия или desktop тоже?",
  "options": [{"id":"mobile","label":"Только мобильная"},{"id":"both","label":"Обе"},{"id":"decide","label":"Реши сам"}],
  "default": "mobile",
  "why": "От этого зависит объём правок",
  "step": 6,
  "branch": "root"
}
```

Ответ (stdin):

```json
{"v":1,"id":"cmd-7","cmd":"answer","question_id":"q-0001","option_id":"mobile"}
```

Событие подтверждения:

```json
{"v":1,"event":"question.answered","event_id":"ev-15","cycle":"...","session":"...","seq":15,"ts":"...","agent":"root","question_id":"q-0001","answer":"mobile","by":"owner"}
```

### 15.4. UI

- Карточка в треде: текст, 2–4 варианта, свободный ответ, последствие выбора, `Стоп`.
- Фокус при появлении — на заголовке/`legend`/`role=group`, не на первом варианте и не на `Answer`; `1–4` только переводят фокус на вариант (не выбирают и не отправляют), `Space`/стрелки radiogroup отмечают вариант (`checked`), `Enter` на кнопке `Answer` или отмеченной опции подтверждает именно текущий `checked`-вариант; свободный ответ — `Ctrl+Enter`; `Esc` сворачивает немодальный вопрос (с кнопкой разворачивания) без ответа и **не останавливает** цикл.
- Если фокус на заголовке и ничего не выбрано, `Enter` ничего не делает; `default` только визуально предвыбран и никогда не отправляется сам (включая сценарий `2 + Enter`).
- После ответа карточка сворачивается в строку «Выбрано: …».
- Пока вопрос ждёт, статус «ждёт ответа»; если независимой работы нет — «ждёт, модель не вызывается».
- `aria-live="polite"`; EN/RU; пути/код не переводятся.
- Вопрос не блокирует global stop и переход по папкам.

### 15.5. Независимая работа: честная граница

Текущий локальный `ChildManager.wait_children` синхронный; отдельного планировщика независимых
проверок нет. Поэтому:

- Sidecar может продолжать **уже запущенные** children/tools, если они реально выполняются в
  отдельном потоке; он не создаёт новые и не эмитит фиктивные `child.*`.
- Если независимой работы нет, root ждёт; model calls не выполняются.
- UI не пишет «продолжаю независимые проверки», если таких событий нет.
- Acceptance v0.0.2: вопрос не обрывает запись, ответ идемпотентен, root не вызывает модель во время
  ожидания; независимая ветка проверяется на fake-core и, при наличии, на реальном child.

Это уже, чем целевое «зависимый вопрос не блокирует независимую проверку» из `FUNCTIONAL.md §15`;
расширение планировщика — `[позже]`, без выдачи за готовое.

### 15.6. Ошибки

`question_not_found`, `question_already_answered`, `invalid_answer`, `question_cancelled`,
`payload_too_large`. Ответ на вопрос после terminal — `cycle_terminal`, не «принято».

---

## 16. `stage` в v0.0.2

### 16.1. Статус и решение

`[сейчас]` объекта stage нет; есть `step` и checkpoint. `[v0.0.2 — требуется]` stage — логическая
группировка шагов/событий с одной проверяемой целью. Клиентский fake-core обязан эмулировать stage в фазе 0.5; реальный engine получает его в поздней фазе 6 (`SCOPE.md §1`). Это **не** второй checkpoint и не отдельный
файл `.harness/cycles/<id>/checkpoint.json`.

Выбранный producer: **sidecar `StageTracker` + явные действия агента `stage_start`/`stage_finish`**
`[engine work]` (одно действие `stage` — устаревший вариант; канон — `../PROTOCOL.md §8`).
План stages приходит из карточки/скилла в `cycle.grant`; агент закрывает stage действием; sidecar
эмитит события и хранит текущий stage в session state. Если агент не закрыл stage, при terminal он
помечается `partial`, а не `done`.

### 16.2. Engine-контракт

- `ACTIONS["stage_start"] = ActionSpec("stage_start", ("id","title"), ("goal",), handler="loop")`;
  `ACTIONS["stage_finish"] = ActionSpec("stage_finish", ("id","summary"), ("status","evidence"), handler="loop")`.
- Валидация: `id` совпадает с текущим stage; `summary` 1..1000; `status` `"done"|"failed"|"partial"|"aborted"|"skipped"`;
  `evidence` 0..8 строк по 1..300.
- Loop: журнал `stage_finished`, checkpoint (root), обновление `stage` в state, продолжение цикла;
  следующий stage становится активным, эмитится `stage.started`.
- Промпт: текущий stage title/goal добавляется в system/context; агент обязан закрыть stage или
  честно указать `partial`.
- На finish/stop/error: текущий stage закрывается `done` только если был `stage` с `done`; иначе
  `partial`/`aborted`; оставшиеся — `skipped`; UI видит N/M и пропуски.
- `stage` не создаёт отдельную сессию и не меняет checkpoint ownership.

### 16.3. События

```jsonl
{"v":1,"event":"stage.started","event_id":"ev-8","cycle":"...","session":"...","seq":8,"ts":"...","agent":"root","stage_id":"fix","stage":{"id":"fix","index":2,"total":3,"title":"Исправить","status":"running"}}
{"v":1,"event":"stage.finished","event_id":"ev-12","cycle":"...","session":"...","seq":12,"ts":"...","agent":"root","stage_id":"fix","stage":{"id":"fix","index":2,"total":3,"title":"Исправить","status":"done"},"status":"done","summary":"Правки внесены, тесты 12/12","evidence":["tests: 12 passed"]}
```

Правила:

- Ровно один активный stage; `index` 1..total; `total` — int ≥1 или `null` (неизвестно).
- `stage.finished.status` = `done|failed|partial|aborted|skipped`; `stage.status` в summary совпадает. Wire `done` показывается в UI как `passed`; остальные — как есть.
- `total:null` → UI показывает `Этап N` без `/M`, не выдумывает общий счётчик.
- Если план пуст — один implicit stage `{id:"main",index:1,total:1,title:"Цикл"}`; UI показывает
  `1/1`, а не выдумывает этапы.
- Если sidecar не эмитит `stage` (в раннем срезе фаз 3–5 без capability `stage`), UI показывает только `шаг N` и нейтральную плашку «Этапы не переданы (ранний режим)» — это **ожидаемое поведение** раннего среза, не дефект; обязательные stage-события появляются в поздней фазе 6 (`stage`).

### 16.4. UI

- В статус-карточке: `Этап 2/3 · Исправить`, прогресс stages, текущий шаг.
- В итоге: по каждому stage — статус, что проверено, evidence.
- `stage` не перекрывает чат; раскрывается в детали.
- При stop/interrupt: текущий stage `aborted/partial`, следующие `skipped`; не выдавать за done.

### 16.5. Тесты

- fake-core: 3 stages, переходы, partial, skip, terminal без закрытия.
- sidecar: `stage` action двигает индекс, checkpoint содержит stage, resume продолжает с текущего.
- negative: неизвестный/чужой id → protocol error, не падение; stage после terminal → error.
- UI: N/M, aria-live, EN/RU, no invented stages.

---

## 17. `stop(interrupt)` в v0.0.2

### 17.1. Статус и честная семантика

`[сейчас]` tool-вызов синхронный; прервать уже запущенный Python-tool нельзя. `stop` кооперативный
(`loop.py:457`), checkpoint — раз в 10 шагов. `[v0.0.2 — требуется]` UI и протокол включают
`stop(interrupt)`, но реализация — **best effort**, без обещания мгновенного прерывания.
Разделение фаз: ранний срез — только `graceful`; `interrupt` (и `aborted`/`effect`/`stop.deferred`) —
поздняя фаза 6 v0.0.2, только при capability `interrupt`; `Esc` в диалоге не останавливает цикл.

Определение для v0.0.2:

- `graceful` — дождаться безопасного шага: текущий tool завершается, checkpoint, `stopped`.
- `interrupt` — немедленно запретить новые model calls и новые tools; текущий model call отменяется,
  если клиент поддерживает `cancelled`; текущий tool не прерывается, но его результат помечается
  `aborted` и не считается успехом; sidecar пытается записать checkpoint на ближайшей безопасной
  границе. Если инструмент не поддерживает прерывание, sidecar эмитит `stop.deferred`, и host **отменяет** короткий `interrupt_grace_ms` (2000 мс), переходя на graceful-бюджет вместо принудительного `SIGKILL`. Если же sidecar не отвечает за `interrupt_grace_ms` без `stop.deferred`, host завершает sidecar SIGTERM→SIGKILL; последний durable checkpoint остаётся.
- UI никогда не пишет «мгновенно остановлено»; пишет «прервано; текущий шаг мог завершиться».

### 17.2. UI

При `Стоп` (только поздняя фаза и только при capability `interrupt`; в раннем срезе диалога нет, сразу graceful):

```text
Остановить цикл?
( ) Дождаться безопасного шага — сохранит checkpoint, текущий шаг завершится
( ) Прервать сейчас — новые вызовы модели прекращаются; текущий инструмент может не успеть,
    последняя точка сохранения — шаг N. Непроверенное будет помечено.
[Отмена] [Остановить]
```

- Default — graceful; interrupt — явный выбор с предупреждением.
- `Esc` закрывает диалог без остановки.
- После interrupt кнопки «Продолжить» нет до terminal; затем Resume с предупреждением.

### 17.3. Протокол

```text
Renderer -> Host: cycle.stop {mode:"interrupt"}
Host -> Sidecar: {"cmd":"stop","mode":"interrupt","request_id":"..."}
Sidecar: ack {accepted:true}
Sidecar: stopping {mode:"interrupt"}
Sidecar: step {phase:"aborted"} (если шаг был)
Sidecar: checkpoint (если удалось)
Sidecar: stopped {reason:"interrupt", partial:true, aborted:true, effect:"none|applied|unknown", last_checkpoint:{step:N}}
Host -> Renderer: terminal
```

Если ack/`stop.deferred`/terminal не пришли за `interrupt_grace_ms` (2000 мс):

```text
Host: SIGTERM -> sidecar (process group)
Sidecar: EOF/SIGTERM handler attempts journal flush (не checkpoint)
Host: wait 2000 ms -> SIGKILL (-pgid)
Host: registry state=crashed, hardKilled=true, last_checkpoint=N
Host -> Renderer: normalized status/terminal update (state="crashed", reason="interrupt_timeout", last_checkpoint)
```

### 17.4. Sidecar threading model (обязательный)

- **Reader thread** читает stdin, валидирует команды, складывает в очередь, отвечает `ack`/`error`.
- **Loop thread** выполняет `AgentLoop.run()`; не читает stdin.
- **Event writer** — один mutex/queue; строки не перемешиваются.
- **Permission waiter** — `confirm` блокирует loop thread, но reader thread продолжает принимать
  `permission`, `stop`, `answer`; `stop` будит waiter отказом.
- **Question waiter** — аналогично; answer будит loop thread.
- **Cancel event** — `stop_requested`/`interrupt_requested`; `should_stop` возвращает true; model
  client получает `cancelled` callback, если поддерживает.
- **Tool boundary** — после возврата tool loop проверяет interrupt и завершает шаг `aborted`.
- **Hard timeout** — host, не sidecar; sidecar не пытается убить сам себя.

Эта модель обязательна, иначе `confirm`/`ask_user` заблокируют приём `stop` и global stop не сработает.

### 17.5. Что считается успехом

- `graceful` + `stopped` + checkpoint — успешная остановка, но `partial:true`.
- `interrupt` + `stopped` + checkpoint — успешная остановка, `partial:true`, `aborted:true`, `effect` честный.
- `interrupt` + SIGKILL — `crashed`, `partial:true`, `hardKilled:true`; это не успех и не «пауза».
- `completed` после interrupt невозможен; если sidecar пришлёт `finished partial:false` после
  interrupt, host фиксирует `protocol` error и не показывает успех.

### 17.6. Тесты

- interrupt во время model call (fake slow model) → `aborted`, нет нового model call.
- interrupt во время tool (fake slow tool) → `aborted`, checkpoint или hard kill; UI различает.
- interrupt во время permission/question → waiter просыпается, карточка закрывается `deny/cancelled`.
- interrupt + immediate SIGKILL → `crashed`, last checkpoint, warning.
- graceful vs interrupt: graceful не обрывает запись; interrupt не заявляет «файл цел».
- Повторный stop идемпотентен; stop после terminal — no-op.

---

## 18. Crash, close, restart

### 18.1. Закрытие окна и приложения

`[сейчас]` `window-all-closed` → `app.quit()`; никакого checkpoint.

`[v0.0.2 — требуется]`:

- Закрытие окна не должно молча убивать цикл. В v0.0.2 без tray единственный допустимый режим:
  1. **Close = graceful stop**: перехват `close`/`before-quit` (и Tauri `CloseRequested` + `RunEvent::ExitRequested` с guard-флагом),
     `cycle.stopAll(graceful)`, ожидание checkpoint + kill `-pgid` (`SIGTERM→SIGKILL`) в едином **shutdown budget 5000 мс** (`SECURITY-BLOCKERS.md §1 B7`, `FUNCTIONAL.md §10`), **до** `app.exit(0)`. UI при следующем запуске
     показывает «Остановлено при закрытии; checkpoint шаг N».
  2. *(Вне v0.0.2 / `[позже]`)* Tray-режим «скрыть в tray, цикл продолжается»: в v0.0.2 tray отсутствует и такой режим в настройках не предлагается.
- `before-quit` идемпотентен; повторный quit не запускает второй stopAll.
- Если checkpoint не успел — `crashed`/`closing_timeout`, не «пауза».
- «Пауза» как отдельное состояние в v0.0.2 не обещается; только graceful stop + resume.
- Свёрнутое окно не останавливает цикл (если tray/скрытие реализовано); в v0.0.2 без tray закрытие =
  остановка, это явно в UI.

### 18.2. Crash sidecar

1. Host получает `exit` без terminal.
2. State → `crashed`, `partial:true`, `last_checkpoint` из registry.
3. `activeByFolder` освобождается; grant отозван.
4. UI: баннер «Связь с циклом потеряна; последняя точка — шаг N; шаги после неё могли выполниться
   частично», кнопки `Проверить diff`, `Продолжить с шага N`, `Закрыть`.
5. Resume: `cycle.start(mode:"resume")`; sidecar читает checkpoint; `cycle.resumed`; первый шаг —
   сверка состояния (файлы/тесты), не «продолжаем как ни в чём не бывало».
6. Если `checkpoint.json` нет/повреждён — `checkpoint_unreadable`, resume запрещён; только итог/архив.

### 18.3. Crash host

- Sidecar — child host-а; при смерти host stdin закрывается. Sidecar обязан по EOF сделать graceful
  stop + checkpoint и выйти (если не terminal).
- Registry может остаться `running`; на старте host видит stale `sidecar.pid`, не убивает по PID,
  проверяет session checkpoint и помечает `recovering`/`crashed`.
- Если sidecar ещё жив (orphan), host не «усыновляет» его автоматически: показывает предупреждение и
  предлагает Stop; kill только если совпал `token`/`startedAt` и процесс — потомок этого host-а.
- Причина: нельзя доверять PID после restart (переиспользование PID).

### 18.4. Restart / resume

- Resume всегда явный (`cycle.start(mode:"resume")`), не автоматический.
- Карточка resume: цель, stage, шаг checkpoint, время, предупреждение о partial.
- `cycle` и `session` должны совпадать с registry; иначе `forbidden`.
- После resume: `cycle.resumed`, текущий stage, pending question (если был), затем шаги.
- Старые terminal циклы не возобновляются; `cycle_terminal`.
- Если модель/конфиг недоступны — `error`/`sidecar_unavailable`, не «продолжено».

### 18.5. Матрица «событие × результат»

| Событие | Checkpoint | State | UI |
|---|---|---|---|
| graceful stop | да, на границе | `stopped`, partial | «Остановлено» |
| interrupt, tool успел | да | `stopped`, aborted | «Прервано» |
| interrupt, hard kill | последний durable | `crashed`, hardKilled | «Процесс убит; шаг N» |
| close (graceful) | да | `stopped` | «Остановлено при закрытии» |
| close (timeout) | возможно нет | `crashed` | «Закрытие не подтверждено» |
| sidecar crash | последний durable | `crashed` | recovery banner |
| host crash | sidecar EOF → checkpoint | `recovering`/`crashed` | recovery banner |
| resume | читает | `running` | «Продолжено с шага N» |

### 18.6. Последовательность close/restart

```mermaid
sequenceDiagram
  autonumber
  participant U as Пользователь
  participant H as Host
  participant S as Sidecar
  participant SS as Session
  participant R as Renderer

  U->>H: закрыть окно / Quit
  H->>H: preventDefault, state=stopping
  H->>S: stopAll(graceful)
  S->>SS: завершить текущий шаг
  SS-->>S: checkpoint (temp+fsync+replace)
  S-->>H: stopped partial=true
  H->>H: registry terminal, release folder
  H-->>U: quit

  Note over H,S: Если checkpoint не успел — H делает SIGTERM/SIGKILL<br/>и фиксирует crashed, не paused.

  U->>H: открыть приложение снова
  H->>H: reconcile registry + session checkpoint
  H-->>R: recovery banner «шаг N, возможен partial»
  U->>R: Продолжить с шага N
  R->>H: cycle.start(mode=resume)
  H->>S: spawn + start(resume=true)
  S->>SS: read_checkpoint + restore
  S-->>H: cycle.resumed
  H-->>R: stage + pending question + live events
```

---

## 19. Checkpoint ownership

### 19.1. Единственный владелец

`[сейчас]` `Session.write_checkpoint` (`session.py:92-100`) — атомарная запись temp + fsync +
`os.replace`. `[v0.0.2 — требуется]` sidecar вызывает `Session`, но **не** пишет свой
`checkpoint.json`. Host registry и renderer не являются checkpoint.

| Данные | Владелец | Путь | Формат |
|---|---|---|---|
| Состояние продолжения | `Session` | `<session.dir>/<session>/checkpoint.json` | version 2 JSON (v3 с фазы 6), atomic (`O_EXCL`+`fsync(dir)`) |
| Журнал шагов | `Session` | `<session.dir>/<session>/session.jsonl` | JSONL |
| Транскрипт | `Session` | `<session.dir>/<session>/transcript.jsonl` | JSONL |
| Вопросы ask_user | sidecar/Session | `<session.dir>/<session>/questions.jsonl` | atomic JSON |
| JEV лог | `Session` | `<session.dir>/<session>/jev.log` | text |
| Метаданные цикла | host/sidecar | `<folder>/.harness/cycles/<cycle>/manifest.json` (в `read_only` — `<session.dir>/cycles/<folder_token>/<cycle>/`) | JSON, не checkpoint |
| Реестр циклов | host / sidecar | `<session.dir>/active-cycles.json` (`active-cycles.lock` + `atomic_write`, без `<appData>/cycles.json`) | atomic JSON |
| Grants | host | память | не persist |

- `.harness/cycles/<id>/checkpoint.json` **не создаётся**.
- Snapshot-манифест цикла (safety-фаза) может лежать в `.harness/cycles/<id>/`, но состояние
  продолжения — только session-dir. Реальный snapshot — `[позже]`/safety, не этот документ.
- Host registry не является источником истины для шага/истории; он кэш статуса и resume info.
- Renderer не пишет ни в один из этих путей.

### 19.2. Cadence и события

- Текущий cadence — каждые `checkpoint_every` шагов (10) + finish/steer/terminal
  (`config.py:53`, `loop.py:676`, `loop.py:295`).
- `[v0.0.2 — требуется]` sidecar добавляет checkpoint на graceful stop, close, interrupt (если
  удалось), перед `stopped`/`finished`. В фазах `1..5 core` для Diff/Rewind существует только снимок цикла `base` vs `current` (`result`), а в режиме `read_only` откат заблокирован (метаданные цикла вне workspace). Гранулярный Rewind Timeline (`writes.jsonl` + `WriteHook.before/after`, `target_write_seq`, `stage_id?`) относится к **v0.0.2, поздняя фаза 6** (`checkpoint-per-write`/`stage`) и в раннем срезе не обещается; после `crashed` последняя durable-точка помечается `partial`.
- `checkpoint` event — только после `write_checkpoint`; `durable:true`.
- Если событие потеряно, но файл записан — resume читает файл; host пишет warning о расхождении.

### 19.3. Resume-контракт

- `Session.read_checkpoint` проверяет версию `1/2/3` (`CHECKPOINT_VERSION = 3` в поздней фазе 6; `version 9` и повреждённые — `SessionError`); сохраняет/валидирует `role` (default `"researcher"`, не `"lead"`), `permission_mode`, `allowed_tools`.
- Sidecar `resume` не начинает новый цикл; он вызывает `resume_task`/`AgentLoop.restore`.
- `restore` добавляет предупреждение о partial-шагах; UI повторяет его.
- Если checkpoint `finished:true` — resume запрещён (`SessionError`), UI показывает итог.

---

## 20. Безопасность

### 20.1. Модель доверия

```text
Недоверенный: renderer (web-контент), содержимое файлов/страниц, prompt/AGENTS.md, skill-текст
Доверенный, но узкий: host main (allowlist, grants, permissions, process ownership)
Доверенный локальный: sidecar (только своя папка/сессия, offline by default)
```

### 20.2. Угрозы и контроли

| Угроза | Контроль | Тест |
|---|---|---|
| Renderer вызывает `child_process`/`fs` | sandbox, contextIsolation, preload только rpc/onEvent, статическая проверка | surface test, grep |
| Renderer передаёт executable/argv/path/env | схема не содержит таких полей; `parseRequest` отвергает лишние; host строит argv | fuzz/contract test |
| Скрытый запуск без карточки | `cycle.grant` → card → `cycle.start`; grant one-shot/TTL/hash | grant tests |
| Второй цикл в папке | `activeByFolder`, lock, sidecar folderToken | race tests |
| Подмена папки | realpath/no symlink (`guard.ts`), folderToken | path tests |
| Повышение прав промптом/скиллом | broker в host; role ∩ mode; hard floor; `never` недоступен | permission matrix |
| Секреты в логах/событиях | redaction в sidecar + host; no raw stderr/argv; limits | log scan |
| Prompt injection из файла/страницы | `<untrusted_content>`, no permission change; role/tool allowlist | injection fixtures |
| Поддельная permission-карточка | id/host-side request, renderer only displays; one-shot | spoof test |
| Replay permission/answer | one-shot ids, TTL, terminal cleanup | replay tests |
| Backpressure/DoS | line/size limits, ring, max stages/options/goals, RPC rate | limit tests |
| Malicious sidecar output | schema validate, seq, path check, HTML strip? (renderer escapes) | protocol fuzz |
| Orphan process kill | only own child/token; no arbitrary PID | crash tests |
| Supply chain binary | host-owned path; no renderer override; code signing later | config test |

### 20.3. Renderer hardening

- `contextIsolation:true`, `nodeIntegration:false`, `sandbox:true` (уже есть).
- `will-navigate` блокирует всё, кроме точного URL `dist/renderer/index.html` (не любой `file://` путь в проекте); `will-attach-webview` запрещён; `setWindowOpenHandler` — только https
  через `shell.openExternal` (с проверкой host и запретом control-chars).
- CSP: `default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'none';
  img-src 'self' data:`. Модель/сеть — только sidecar, не renderer.
- Никаких `dangerouslySetInnerHTML` для событий/вопросов; Markdown санитизируется.
- IPC sender check: только main frame приложения.
- Никаких динамических `require`/`import` из пользовательских путей.

### 20.4. Sidecar hardening

- Только локальный stdin/stdout; никакого TCP/Unix socket в v0.0.2.
- Config — host-generated, `0600`; workspace root — realpath; session dir — вне workspace.
- `LocalPort` уже ограничивает path (`tools.py:145-177`); sidecar не добавляет обходов.
- Env allowlist; секреты не в argv; stderr не содержит тел файлов.
- Команды валидируются; неизвестные поля/команды — error; размеры ограничены.
- Не читает чужие сессии; `purge_artifacts` — только свои.
- Модель/провайдер — по конфигу; в тестах fake/offline; сеть цикла — отдельный gate.

### 20.5. Границы данных

- В renderer: относительные пути, тексты цели/вопросов/approval, summary, stage, diff-ссылки.
- В host registry: summary/cursors, без секретов и тел.
- В session-dir: checkpoint/transcript; доступ только sidecar/host, не renderer.
- В `.harness/cycles`: только manifest/stage plan/итог; не checkpoint.
- В логах: пути, хэши, статусы; не содержимое файлов и не секреты.

---

## 21. Файлы и точки изменения

Ни один файл ниже не создан этим документом; таблица — план работ. `[сейчас]` = существует.

### 21.1. Host / shared

| Путь | Статус | Назначение |
|---|---|---|
| `harness-app/src/shared/ipc.ts` | `[сейчас]`, расширить | `RpcRequest`, `BridgeEvent`, `CycleEvent` |
| `harness-app/src/shared/bridge-contract.json` | `[сейчас]`, расширить | `cycle.*`, grants, sidecar argv template |
| `harness-app/src/shared/contract.ts` | `[сейчас]`, расширить | валидация cycle params, host-op реестр |
| `harness-app/src/shared/cycle.ts` | новый | общие типы/схемы цикла |
| `harness-app/src/shared/host-port.ts` | новый | `HostPort`, `SidecarSpawnSpec` |
| `harness-app/src/main/index.ts` | `[сейчас]`, изменить | wiring supervisor, single instance, before-quit |
| `harness-app/src/main/bridge.ts` | `[сейчас]`, изменить | route `cycle.*` в supervisor, не в `buildCommand` |
| `harness-app/src/main/runner.ts` | `[сейчас]` | one-shot CLI; не использовать для duplex |
| `harness-app/src/main/cycle/supervisor.ts` | новый | lifecycle, one-per-folder, global stop |
| `harness-app/src/main/cycle/sidecar-process.ts` | новый | duplex spawn, JSONL, signals |
| `harness-app/src/main/cycle/registry.ts` | новый | atomic state store, reconcile |
| `harness-app/src/main/cycle/grants.ts` | новый | TTL/one-shot/hash |
| `harness-app/src/main/cycle/normalizer.ts` | новый | schema/seq/redaction |
| `harness-app/src/main/cycle/protocol.ts` | новый | sidecar command/event types |
| `harness-app/src/main/permissions/broker.ts` | новый | approval pending, policy, audit |
| `harness-app/src/preload/index.ts` | `[сейчас]` | поверхность не менять |

### 21.2. Renderer

| Путь | Статус | Назначение |
|---|---|---|
| `src/renderer/api/client.ts` | `[сейчас]`, расширить | cycle methods, fake transport |
| `src/renderer/cycle/store.ts` | новый | event reducer, dedupe, bounded |
| `src/renderer/cycle/fake-core.ts` | новый | детерминированный fake-core |
| `src/renderer/cycle/components/CycleLaunchCard.tsx` | новый | цель/срок/скилл/доступ/снимок |
| `.../CycleStatusCard.tsx` | новый | step/stage/timer/stop |
| `.../StageList.tsx` | новый | N/M, статусы |
| `.../QuestionCard.tsx` | новый | ask_user |
| `.../PermissionCard.tsx` | новый | approval |
| `.../StopDialog.tsx` | новый | graceful/interrupt |
| `.../ConfirmDialog.tsx` | новый | нейтральное подтверждение действий владельца (не permission) |
| `.../RecoveryBanner.tsx` | новый | crash/close/resume |
| `.../GlobalCycleRail.tsx` | новый | global stop |
| `src/renderer/studio.tsx` | `[сейчас]`, изменить | интеграция, wire-enum `read_only\|ask\|full` вместо локализованной строки |
| `src/renderer/shell/Composer.tsx` / `quality/useQualityShift.tsx` / `studio/conversations.ts` | `[сейчас]`, изолировать | флаг изоляции отключает `quality.requestCommand` и `setTimeout(1300)` демо-ответ при активном `FakeCycleTransport` или реальном `sidecar` |

### 21.3. Sidecar / engine

| Путь | Статус | Назначение |
|---|---|---|
| `harness/src/harness/sidecar.py` | новый | process loop, reader/writer, lifecycle |
| `harness/src/harness/cycle_protocol.py` | новый | command/event validation, seq |
| `harness/src/harness/stage.py` | новый | StageTracker, plan/state |
| `harness/src/harness/actions.py` | `[сейчас]`, изменить | `ask_user`, `stage` |
| `harness/src/harness/loop.py` | `[сейчас]`, изменить | handlers, wait, interrupt, stage state |
| `harness/src/harness/session.py` | `[сейчас]`, расширить | questions.jsonl, stage в checkpoint |
| `harness/src/harness/cli.py` | `[сейчас]`, изменить | subcommand `sidecar` |
| `harness/src/harness/children.py` | `[сейчас]`, возможно | независимые children/роли (ограниченно) |
| `harness/src/harness/safety.py` | `[сейчас]` | mapping/modes, не `never` |
| `harness/src/harness/tools.py` | `[сейчас]` | atomic write — до live writes, не в этом документе |

### 21.4. Тесты

Новые: `harness-app/tests/cycle/*.test.ts`, `harness-app/tests/cycle/ui/*.test.tsx`,
`harness-app/tests/ui/{cycle-diff-hunk-comments,cycle-rewind-timeline,cycle-tool-folding,cycle-subagents,findings-card,command-palette-cycle,studio-settings,cycle-usage-panel,cycle-budget-warning}.test.tsx` (`NOT RUN`),
`harness-app/e2e/cycle-*.spec.ts` (включая `cycle-diff-steer.spec.ts`, `cycle-a11y-keyboard.spec.ts`, `cycle-narrow.spec.ts`, `cycle-en-ru.spec.ts` — `NOT RUN`),
`harness/tests/test_sidecar_protocol.py`, `harness/tests/test_ask_user.py`, `harness/tests/test_stage.py`,
`harness/tests/test_stop_interrupt.py`, `harness/tests/test_permission_broker_adapter.py`,
`harness/tests/test_cycle_rollback_conflicts.py` (`NOT RUN`), `harness/tests/test_cycle_budget_fuse.py` (`NOT RUN`).
Существующие `tests/bridge.test.ts` (включая `cycle_diff_and_rollback_guard` — `NOT RUN`), `tests/contract.test.ts`, `tests/ipc-contract.test.ts` расширяются. (`[P1 OPEN]`: эти тесты должны быть синхронизированы в `PLAN.md §Test manifest` и `IMPLEMENTATION-BACKLOG.md §13` со статусом `NOT RUN`.)

---

## 22. Тестовая стратегия

### 22.1. Принципы

- Тесты не используют реальные ключи, сеть, пользовательские файлы и реальную модель.
- Fake-core и fake-sidecar — first-class, а не «костыль»: они проверяют весь UI/контракт.
- Реальный sidecar тестируется на временном workspace; live-папка — только после safety-фазы.
- No test may pass by claiming success without a terminal event.
- Каждый acceptance из §23 имеет тест; иначе он не acceptance.

### 22.2. Уровни

| Уровень | Что | Где | Критерий |
|---|---|---|---|
| Unit | DTO/schema, grants, hash, TTL, seq, redaction | `harness-app/tests/cycle/*.test.ts` | reject unknown/bad; one-shot |
| Contract | `parseRequest`, `bridge-contract`, preload surface | `ipc-contract.test.ts`, `contract.test.ts` | no argv/path; surface 2 keys |
| Protocol corpus | `harness-app/tests/fixtures/protocol/{commands,events,invalid,answers,aliases}.jsonl` | `test_protocol_contract.py`, `protocol-contract.test.ts` | canonical `event/cycle/question_id/option_id/aborted`; aliases только на входе host; terminal truth table |
| Supervisor | spawn argv, ready timeout, crash, stopAll, one-per-folder | `supervisor.test.ts` с fake sidecar | deterministic, no real CLI |
| Sidecar protocol | JSONL, ack, status, steer, stop, answer, permission | `test_sidecar_protocol.py` | pure stdout, no log |
| UI (jsdom) | карточки, stage, question, permission, stop dialog, recovery | `cycle/ui/*` | состояния достижимы |
| E2E (Chromium) | fake sidecar, global stop, reload, no process | `e2e/cycle-*.spec.ts` | no network; no spawn in renderer |
| Integration | real sidecar + fake model, temp workspace | `harness/tests/test_cycle_integration.py` | files unchanged; resume |
| Crash | kill -9, SIGTERM, host close | supervisor/integration | last checkpoint; warning |
| Security | hostile RPC, path/symlink, replay, prompt injection | contract/security tests | rejected, no escalation |
| Manual | Electron close/tray, WebKitGTK later | checklist | not jsdom proof |

### 22.3. Fake-core

`FakeCycleTransport` реализует тот же `DesktopApiLike` (`rpc`/`onEvent`), но:

- `cycle.grant`/`start` детерминированы; `cycle`/`session` фиксированы.
- Сценарии: success, stopped, interrupt, error, crash, question, permission, 3 stages, resume,
  global stop, backlog gap.
- Не пишет в проект и не вызывает модель; `onEvent` отдаёт события с задержкой/таймером. При активном `FakeCycleTransport` (или реальном sidecar) перехват `quality.requestCommand` (`Composer.tsx:27`, `useQualityShift.tsx:80-83`) и демо-симуляция `setTimeout(1300)` (`conversations.ts:89`) явно отключаются/изолируются флагом режима цикла.
- UI тесты проверяют все состояния, клавиатуру, EN/RU, отсутствие выдуманных stage/question.
- Fake-core не выдаёт себя за реальный движок: постоянный честный бейдж `Fake core` / `Демо-ядро` отображается в UI **всегда**, когда реальный движок не подключён (а не только в dev-сборке).

### 22.4. Fake sidecar

`tests/fixtures/fake-sidecar.mjs` (Node, не Python) — отдельный процесс, говорит JSONL:

- `ready`, `cycle.started`, `stage.*`, `step`, `question`, `permission.request`, `checkpoint`,
  `stopped/finished`; управляется командами.
- Тесты supervisor спавнят его через тот же `SidecarProcess`, проверяют argv/no shell, таймауты,
  crash, stopAll.
- Никакой модели/сети/файлов; в temp dir.
- Это проверяет host-транспорт до реального Python.

### 22.5. Реальный sidecar (fake model)

- `harness sidecar --offline` с fake/deterministic model (fixture) и temp workspace.
- Сценарии: goal, 3 steps, stage, ask_user, permission, steer, graceful stop, interrupt, kill -9,
  resume.
- Проверки: checkpoint path/version/atomic; stage в checkpoint; questions.jsonl; no `.harness/cycles/
  checkpoint.json`; no writes outside workspace; no network.
- Затем — реальный AgentLoop с fake model, потом реальный провайдер вручную, не в CI.

### 22.6. E2E безопасности

- Playwright: `window.harnessDesktop` keys; injected `window.require` undefined; no `spawn`.
- Hostile renderer: `rpc({type:"invoke",op:"cycle.start",params:{argv:["rm","-rf"]}})` → reject;
  extra `path`/`executable` → `invalid_request`.
- Grant replay: two commits → second `grant_consumed`.
- One cycle: second `cycle.grant/start` → `cycle_active`.
- Permission spoof: unknown `permission_id` → `permission_not_found`.
- Path: `files:["../../etc/passwd"]` → `forbidden`.
- Static scan: only `main/runner.ts` and `main/cycle/sidecar-process.ts` import `node:child_process`;
  `preload`/`renderer` do not.

### 22.7. CI gates

```text
pnpm typecheck
pnpm test                 # vitest, jsdom, contract, supervisor
pnpm build
pnpm test:e2e             # Chromium, fake sidecar, no network
pytest harness/tests -q   # sidecar protocol, ask_user, stage, interrupt, checkpoint
```

Никаких реальных ключей, сети, пользовательских файлов. Feature flags: `cycles=fake|real`,
`ask_user=on|off` (в v0.0.2 acceptance — on), `stage=on`, `interrupt=on`.

---

## 23. Acceptance criteria v0.0.2

Каждый пункт обязателен. `Test` — конкретный тест/файл; `Status` — целевой, не текущий.

| ID | Критерий | Test | Status |
|---|---|---|---|
| A1 | Renderer не может запускать процесс: в `window.harnessDesktop` только `rpc`/`onEvent`, нет `exec/spawn/fs/process/require`. | `cycle/security.test.ts`, Playwright | required |
| A2 | Единственные spawn-точки — main (`runner.ts`, `cycle/sidecar-process.ts`), `shell:false`, argv-массив. | static scan + supervisor test | required |
| A3 | `cycle.grant` выдаёт grant только после валидного draft; карточка показывает цель/срок/скилл/доступ/снимок; без Start процесс не стартует. | grant + UI start-gate | required |
| A4 | `cycle.start` потребляет grant ровно один раз; повтор/старый/изменённый grant → `grant_consumed/stale/expired`. | grant replay tests | required |
| A5 | Один активный цикл на папку; второй старт → `cycle_active`; в разных папках — параллельно. | supervisor race tests | required |
| A6 | `cycle.steer` принимается, применяется на безопасной границе, не обрывает запись; `steer.applied` после checkpoint. | sidecar steer test | required |
| A7 | `cycle.stop(graceful)` завершает текущий шаг, пишет checkpoint, отдаёт `stopped partial:true`. | stop graceful test | required |
| A8 | `cycle.stop(interrupt)` включён в UI/протокол; отменяет новые model calls; текущий tool помечается `aborted`; hard kill честно `crashed`, не success. | interrupt tests | required |
| A9 | `cycle.status` возвращает все/по папке без spawn; `cycle.follow` replay+live по `seq`, gap → warning, не выдумывает историю. | status/follow tests | required |
| A10 | События нормализованы; terminal truth table включает `budget_exceeded`/`seconds_exhausted`/`model_error`/`protocol_errors`/`child_crash`/`crash`/`waiting_children`; `completed` только при `finished {partial:false, stop_reason:"finish"}`; нет raw stdout/stderr/argv. | normalizer/truth-table tests | required |
| A11 | Cycle registry атомарен, переживает restart, stale PID не убивается, activeByFolder восстанавливается. | registry restart tests | required |
| A12 | Global stop доступен из любой папки/треда, останавливает все циклы, эскалирует, не выдаёт hard kill за успех. | multi-folder global stop | required |
| A13 | Permissions broker: `read_only` не пишет/spawn/сеть; `ask` спрашивает mutating; `full` не обходит hard floor; `never` недоступен; approval one-shot/TTL. | permission matrix | required |
| A14 | `ask_user` включён: карточка, `waiting_user`, ответ идемпотентен, вопрос переживает close/resume; независимая работа не выдумывается. | ask_user tests | required |
| A15 | `stage` включён: этап N/M, `stage.started/finished`, checkpoint хранит stage, terminal без закрытия → partial/skipped, UI не выдумывает. | stage tests | required |
| A16 | Checkpoint принадлежит `Session`; нет `.harness/cycles/<id>/checkpoint.json`; sidecar/host/renderer не создают второй. | path/ownership test | required |
| A17 | Close/quit делает graceful stop + checkpoint; timeout → `crashed`; sidecar crash → recovery banner; resume только явный, с предупреждением о partial. | close/crash/restart tests | required |
| A18 | Security boundaries: no path/argv/env from renderer; folder realpath/no symlink; grant/hash; prompt injection не меняет права; redaction. | security suite | required |
| A19 | Client-first: полный UI на fake-core проходит все состояния (включая ask_user/stage/interrupt/global stop) без реального ядра. | fake-core UI E2E | required |
| A20 | Реальный sidecar подключается после fake-core; на temp workspace с fake model; live folder — только после safety-gate. | integration test | required |
| A21 | Ни одно состояние не показывает успех без terminal `finished partial:false`; ошибка/закрытие/прерывание — честный итог. | truth-table + UI tests | required |
| A22 | Feature flags: `cycles=off`, `cycles=fake`, `cycles=real`; `ask_user`/`stage`/`interrupt` включены в v0.0.2 acceptance; выключение не ломает старую Studio. | config/flag tests | required |

---

## 24. Порядок работ (client-first)

### C0. Контракт и fake-core event schema

- Зафиксировать `CycleEvent`, `CycleSummary`, `RpcRequest` cycle-часть, error codes.
- Написать fake-core сценарии; без UI и без Python.
- Gate: contract tests зелёные; fake-core не пишет файлы/сеть.

### C1. Полный UI на fake-core

- Start card, status, stage N/M, question, permission, stop dialog, recovery banner, global rail.
- EN/RU, keyboard, focus, narrow screen.
- Gate: все состояния достижимы; без Start ничего не запускается; `ask_user/stage/interrupt` покрыты;
  A19.

### C2. Host supervisor + fake sidecar

- `CycleSupervisor`, `SidecarProcess`, `CycleRegistry`, `GrantLedger`, `EventNormalizer`,
  `PermissionBroker`.
- Fake sidecar process: JSONL, ready/timeout/crash/stopAll.
- Gate: A1–A5, A9–A12 на fake sidecar; no real CLI.

### C3. Реальный sidecar: протокол и engine-работы

- `harness sidecar`, protocol, reader/loop threads, `ask_user`, `stage`, interrupt.
- Fake model, temp workspace; checkpoint/questions/stage; no live writes.
- Gate: A6–A8, A13–A16; sidecar tests; no network.

### C4. Реальный AgentLoop в live-папке (после safety)

- Только после `snapshot`/`atomic-write`/`rollback`/`permissions`/`network-gate` (фаза 1 docs).
- Live folder, real model — ручной smoke; CI — fake.
- Gate: A17, A18, A20, A21; diff/checkpoint; no data loss.

### C5. Acceptance и выпуск

- Полный прогон typecheck/vitest/build/Playwright/pytest.
- Manual Electron close/tray; Tauri — только после parity/close/license (B7), не «по факту кода».
- Feature flags/rollback; никаких коммитов/релизов без разрешения.

Правило: не начинать C2, пока C1 не зелёный; не начинать C4, пока safety-фаза не закрыта.

---

## 25. Закрытые решения и явные не-обещания

1. **Tauri (`D26` закрыт 2026-12-01):** в фазе 1 закрывается `SEC-07` foundation (`contract-rules.json`, `init-bridge`, `withGlobalTauri:false`, close-foundation, `Cargo.toml` license); `cycle.*` parity — в фазе 3 (`SID-04`). До прогона тестов parity статус `OPEN`.
2. **Один sidecar на цикл (`D6`):** зафиксирован единый долгоживущий `harness sidecar --json --config ...` без `commands.jsonl` spool.
3. **`stage` producer:** требует `stage_start`/`stage_finish` (`D16`, `6 late`); без них UI показывает только шаг.
4. **`ask_user` (`6 late`):** требует действия/состояния в engine; текущий `confirm` — bool.
5. **Независимая работа при `ask_user`:** ограничена уже запущенными children (новые независимые проверки не стартуют — честная граница v0.0.2).
6. **`stop(interrupt)` (`6 late`):** приоритет `stop.deferred` / safe point над `effect:unknown` (`D15`).
7. **Snapshot/atomic/rollback:** `D1–D3` закрыты (`512 MiB` / `5000` файлов, 5 циклов / 7 дней); live writes запрещены до Phase-1 gate.
8. **Permissions scopes (`D22`, `D29`):** `allow_project` хранится в `app-data` по `folder_token` с TTL **7 дней** и ручным отзывом в Settings; MCP запрещён в `read_only`/`waiting_plan`/`read_only`-субагентах (`D29`).
9. **Идентичность проекта:** `folderId` + `realpath`; symlink/переименование папки требует перепривязки.
10. **Модельные ключи и fallback (`N2`):** sidecar читает из `app-data` / `env`, renderer их не видит.
11. **Docs divergence (`DOC-01`):** `README/FUNCTIONAL/PLAN/DECISIONS/PROTOCOL` синхронизированы, `D1–D31` закрыты (`2026-12-01`).
12. **Ничего из этого документа не считается реализованным** до прохождения acceptance §23 (тесты `NOT RUN`).

---

## 26. Трассировка требований

| Требование | Раздел | Acceptance |
|---|---|---|
| Electron/Tauri host как wrapper | §4 | A2, A22 |
| Renderer IPC | §5 | A1, A10 |
| Preload API | §6 | A1 |
| Local sidecar spawn | §7 | A2, A20 |
| `cycle.start/steer/stop/status/follow` | §8 | A3–A9 |
| Grant `cycle` | §8.1, §12 | A3, A4, A5 |
| Event normalization | §10 | A10 |
| State store | §11 | A11 |
| One cycle per project | §12 | A5 |
| Global stop | §13 | A12 |
| Permissions broker | §14 | A13 |
| No renderer process spawn | §5, §6, §20 | A1, A2, A18 |
| Crash/close/restart | §18 | A17 |
| Checkpoint ownership | §19 | A16 |
| Security boundaries | §20 | A18 |
| Test strategy | §22 | all |
| Client-first: fake-core, then real sidecar | §24 | A19, A20 |
| `ask_user` in v0.0.2 | §15 | A14 |
| `stage` in v0.0.2 | §16 | A15 |
| `stop(interrupt)` in v0.0.2 | §17 | A8 |
| Acceptance | §23 | A1–A22 |
