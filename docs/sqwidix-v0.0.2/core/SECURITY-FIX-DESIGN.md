# Sqwidix v0.0.2 — SECURITY FIX DESIGN (B1–B7, N1–N7)

**Статус документа:** design-only, 2026-11-30. Читались только документы и код; код/тесты не менялись, тесты **NOT RUN**, сервисы, сеть, SSH и секреты не использовались, live writes не выполнялись.
**Предмет:** точный fix для `SECURITY-BLOCKERS.md §1` (B1–B7) и `§2.1` (N1–N7): файлы, функции, контракт, порядок, зависимости, тесты, gate, rollback, residual risk.
**Правило статусов:** `OPEN` — дыра в коде подтверждена; `CLOSED-BY-PLAN` — дыра в коде подтверждена, но полный fix/тест/gate/rollback описан в этом документе; `CLOSED` — только при наличии коммита и лога `passed/failed/skipped`. В этом документе **ни один пункт не `CLOSED`**: `CLOSED-BY-PLAN` не является реализацией и **не открывает** live-write gate.
**Правило работ:** этот документ — не разрешение на код, не gate-evidence и не «приемлемый риск». До отдельного `go` владельца меняется только документация. Пока gate `SECURITY-BLOCKERS.md §2` не пройден с evidence, live writes в пользовательской папке запрещены; разрешены fake-core, temp-workspace и read-only проверки.

Связанные документы: `SECURITY-BLOCKERS.md`, `core/SECURITY-READINESS.md`, `SCOPE.md`, `PLAN.md`, `ARCHITECTURE.md`, `PROTOCOL.md`, `FUNCTIONAL.md`, `DECISIONS.md`, `core/IMPLEMENTATION-BACKLOG.md`.

---

## 0. Сводка: статусы и порядок

| ID | Блокер | Код | План | Дизайн | Зависит от | Волна |
|---|---|---|---|---|---|---|
| B1 | Approval fail-open (`never`/unknown обходят hard floor) | **OPEN** | `CLOSED-BY-PLAN` | §3.B1 | — | 1 |
| B2 | `LocalPort.write` не защищает секреты; нет atomic write | **OPEN** | `CLOSED-BY-PLAN` | §3.B2 | B1, N1, N2 | 2 |
| B3 | Grant проверяется только при наличии `folderId` | **OPEN** | `CLOSED-BY-PLAN` | §3.B3 | контракт; B7 для parity | 1 |
| B4 | Renderer получает CLI path/stderr и задаёт owner password | **OPEN** | `CLOSED-BY-PLAN` | §3.B4 | B6 для UI; B7 для parity | 1 |
| B5 | `stop` не убивает child и не даёт честный `aborted`/`effect` | **OPEN** | `CLOSED-BY-PLAN` | §3.B5 | B1, B2, ENG-04; phase-2 минимум | 2 |
| B6 | `permissionMode` — локализованная строка, не enum | **OPEN** | `CLOSED-BY-PLAN` | §3.B6 | B1 | 1 |
| B7 | Tauri parity, license, close | **OPEN** | `CLOSED-BY-PLAN` (foundation) | §3.B7 | B3, B4, B5, N4, N6; lifecycle phase 5 | 3 |
| N1 | Четыре несовпадающих списка секретов | **OPEN** | `CLOSED-BY-PLAN` | §4.N1 | B2 | 2 |
| N2 | `LocalPort.write` может писать в `.git/` и CLI-конфиги | **OPEN** | `CLOSED-BY-PLAN` | §4.N2 | N1, B2 | 2 |
| N3 | Подтверждение мутаций только в renderer; часть мутаций без grant | **OPEN** | `CLOSED-BY-PLAN` | §4.N3 | B3, B4, B6, B7 | 1 |
| N4 | `stream.stop` — no-op, возвращает `true` | **OPEN** | `CLOSED-BY-PLAN` | §4.N4 | B5, B7 | 2 |
| N5 | SSRF/DNS-rebinding, redirects, network-gate | **OPEN** | `CLOSED-BY-PLAN` | §4.N5 | B1, SAF-05 | 3 |
| N6 | Tauri `withGlobalTauri:true` + широкие capabilities | **OPEN** | `CLOSED-BY-PLAN` | §4.N6 | B7 | 3 |
| N7 | `TurnCheckpointStore` доверяет manifest/blob | **OPEN** | `CLOSED-BY-PLAN` | §4.N7 | N1, B2, SAF-01/02/03 | 2 |

**Смысл статусов.** «Код OPEN» — поведение в текущем коде подтверждено аудитом. «План CLOSED-BY-PLAN» — в этом документе есть полный, проверяемый fix; это статус планирования. «Gate» отдельно остаётся `OPEN` до evidence: коммит, окружение, команда, `passed/failed/skipped`, негативный кейс. Никакая строка «CLOSED-BY-PLAN» не означает «реализовано», «проверено» или «безопасно».

**Порядок владельца сохранён:** B1–B7 security → atomic/snapshot/rollback → `ask_user`/`stage`/`steer`/`stop` → sidecar/bridge → client UI → roles/local → review/arbiter → lifecycle → ideas/server → acceptance/license. Этот дизайн не переставляет фазы `SCOPE.md` и не отправляет поздние работы в v2.

---

## 1. Канонические контракты (целевые)

Ниже — единые определения, на которые ссылаются все пункты. Если реализация расходится с ними, расхождение — дефект реализации, а не альтернативный контракт.

### 1.1. Secret-path policy (N1, B2, N2)

**Единственный источник:** `harness/src/harness/secret_paths.json` (версия + правила). Python-модуль `harness/src/harness/secret_paths.py` — тонкая загрузка/валидация; сгенерированные константы:
- `harness-app/src/shared/secretPaths.generated.ts`;
- `harness-app/src-tauri/src/secret_paths_generated.rs`;
- серверный порт `dontdo/guards/harness_tools.py` — импорт Python-модуля или сгенерированных констант, не собственный список.

**Канонический deny-list (тот же, что `SECURITY-BLOCKERS.md §1 B2`):**

| Категория | Значения |
|---|---|
| Компоненты пути | `.env`, `.npmrc`, `.netrc`, `.htpasswd`, `.git-credentials`, `credentials`, `secret`, `secrets`, `.git` |
| Префиксы имени | `.env.`, `id_rsa`, `id_ed25519`, `id_dsa`, `id_ecdsa` |
| Суффиксы имени | `.pem`, `.key`, `.p12`, `.pfx`, `.session` |
| Точные имена | `harness.env`, `harness-notify.env`, `github_pat`, `authorized_keys`, `known_hosts`, `credentials.json`, `secrets.yaml` |

**Read-allowlist (только чтение; в запись/патч/snapshot не входит):** `.env.example`, `.env.sample`, `.env.template`, `.env.dist`, `*.pub`, `public.pem`.

**Алгоритм `is_secret_path(path)` (обязателен для Python/TS/Rust):**
1. Отклонить NUL, пустой путь и управляющие символы (`ord < 0x20`); выполнить `unicodedata.normalize("NFKC", path)` (и эквивалентную NFKC-нормализацию в TS/Rust), отклонить `:` (NTFS ADS); нормализовать `\` → `/`; разбить на компоненты.
2. Для каждого компонента: `casefold()`, удалить хвостовые `.` и пробелы (Windows-совместимость); пустые пропустить.
3. Сработать, если компонент равен любому из components, начинается с любого prefix, оканчивается любым suffix, или basename равен exact name.
4. Абсолютный путь не освобождает от проверки: проверяется каждый компонент, включая родителя. Запрещено вызывать `.resolve()` **до** `lstat`/`O_NOFOLLOW`.
5. `.git` — deny для read/write/patch/snapshot/undo; исключение только для будущего явного VCS-grant (N2), не для tool-записи.
6. Read-allowlist применяется **только** в `LocalPort.read` и только после проверки выхода за workspace, `dir_fd` (`O_NOFOLLOW`) и `st_nlink == 1`/`st_dev`; в `write`/`patch`/`snapshot`/`undo` он не действует.

**Контексты применения:**
- `LocalPort.read` — deny, если `is_secret_path` и basename не в read-allowlist.
- `LocalPort.write` — deny всегда, до `mkdir`/resolve/write, независимо от approval mode.
- `patch._safe_workspace_path` — deny всегда, до чтения/записи.
- `snapshot`/`TurnCheckpointStore` — исключить и записать `excluded:[{path,reason}]`, `complete:false`; не падать.
- `safety.secret_reason` — использует тот же модуль для approval-причины, но B2 не полагается на неё.

**VCS/CLI-config policy (N2):** дополнительно deny:
- любой компонент `.git` (включая `.git/config`, `.git/hooks/*`, `.git/info/*`);
- `.harness/` для tool-записи (snapshot/ledger пишет только собственный модуль вне tool-порта);
- точные имена CLI-конфигов: `harness.toml`, `harness-notify.toml`, `desktop.toml`, `harness.env`, `harness-notify.env`.
Запись в эти пути возможна только через отдельный main/snapshot-модуль с grant; `LocalPort`/`patch` — никогда.

### 1.2. Atomic write contract (B2)

Новый модуль `harness/src/harness/atomic_write.py`:

```python
@dataclass(frozen=True)
class WriteReceipt:
    path: Path
    created: bool
    base_sha256: str | None
    result_sha256: str
    mode: int

def atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None,
                       expected_base_sha256: str | None = None,
                       create_parents: bool = False) -> WriteReceipt: ...
def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8", **kwargs) -> WriteReceipt: ...
```

**Алгоритм (обязательные шаги):**
1. Пошагово открыть каждый компонент от корня `workspace` через `dir_fd` с флагами `O_NOFOLLOW | O_DIRECTORY` (запрещено вызывать `path.parent.resolve()` до `lstat`!); при `create_parents=True` отсутствующие каталоги создаются через `os.mkdir(..., dir_fd=...)` и переоткрываются тем же безопасным шагом; проверить совпадение `st_dev` с корнем `workspace`.
2. Если target существует: `os.lstat(name, dir_fd=parent_fd)`, отклонить symlink, специальный файл и любой hardlink (`st.st_nlink != 1` или `st.st_dev != root_dev` — чтобы hardlink на `.env` не читался и не утекал в `base_sha256`/snapshot); прочитать/вычислить `base_sha256` через `os.open(..., O_RDONLY | O_NOFOLLOW, dir_fd=parent_fd)`; при `expected_base_sha256` и несовпадении — `ConflictError` без записи.
3. Temp в том же каталоге (`parent_fd`): `.{name}.{pid}.{uuid}.tmp`, `os.open(..., O_CREAT|O_EXCL|O_WRONLY|O_NOFOLLOW, 0o600, dir_fd=parent_fd)`.
4. Запись всех байтов, `flush`, `os.fsync(fd)`, `close`; при любой ошибке — `os.unlink(..., dir_fd=parent_fd)` temp.
5. `os.replace(temp, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)` (atomic rename в том же каталоге).
6. `os.fsync(parent_fd)` (`fsync` каталога до закрытия `dir_fd`).
7. `fchmod` — до rename для нового файла; для существующего сохранять `stat.S_IMODE` (или явный `mode`), не полагаться на `chmod` после записи.
8. Вернуть `WriteReceipt`; `result_sha256` — от записанных байтов, `base_sha256` — от прежнего содержимого.

То же правило `dir_fd` + `O_NOFOLLOW` + `st_nlink == 1` + `st_dev` обязательно для `LocalPort.read` и `snapshot`.

**Применение:** `LocalPort.write`, `patch.apply_search_replace`, `patch.apply_unified_diff`, `TurnCheckpointStore.save` (blob/manifest), `TurnCheckpointStore.undo`, snapshot manifest, per-write checkpoint (поздняя фаза, но helper общий). `write_text`/`write_bytes` в этих путях запрещены; `chmod 0600` после записи не считается atomic.

### 1.3. Approval и permission (B1, B6)

**Engine-режимы:**

```python
APPROVAL_MODES = frozenset({"ultra", "careful"})          # user-selectable engine modes
LEGACY_APPROVAL_MODES = frozenset({"smart", "always"})    # migration only, mapped, not UI values
TEST_ONLY_APPROVAL_MODES = frozenset({"never"})           # only --unsafe-auto in tests
```

`never` не входит в `APPROVAL_MODES`, не принимается `chat --mode`/`run --mode`, не выставляется из UI/конфига пользователя. Тестовый стенд: отдельный флаг `--unsafe-auto` + предупреждение в stderr; без флага `never` — `ValueError`.

**Truth table `needs_confirmation` (после hard floor):**

| mode | read-only action | routine mutating | danger/secret |
|---|---|---|---|
| `ultra` | allow | allow | **ask** |
| `careful` | allow | **ask** | **ask** |
| `always` (legacy) | allow | ask | ask |
| `smart` (legacy) | allow | allow | ask |
| `never` (test only) | allow | allow | **ask** (hard floor не отменяется) |
| unknown | **ask/deny** | **ask/deny** | **ask/deny** |

**Порядок одного действия (целевой):**
`allowlist` → `hard floor (danger/secret)` → `mode` → `confirm` → `JEV` → `PreToolUse` → *(при `updated_input` повтор: `actions.validate` → `allowlist` → `hard floor` → `mode` → `confirm` → `JEV`)* → `tool` → `PostToolUse` → checkpoint.
Hard floor вызывается **отдельно** и не может быть отменён режимом или `PreToolUse` `updated_input`. Если `confirm` не задан, любое `ask` — отказ (fail-closed), а не «нет callback — значит можно». В `hooks.py` command-хуки при `OSError`/`SubprocessError` (timeout) работают **fail-closed** (`allow=False, decision="deny"`), получают очищенный `env` (без `HARNESS_OWNER_PASSWORD` и секретов хоста) и `start_new_session=True` на POSIX. Проектные хуки (clean-room ZCode 4.0 + Claude Code) требуют явного подтверждения доверия по `sha256` при первом обнаружении/изменении; запросы прав от субагента маршрутизируются в родительский UI с явным указанием инициатора (`child_id`/роль), а сообщения между агентами никогда не дают согласия пользователя.

**UI `PermissionMode`:**

```ts
export const PERMISSION_MODES = ["read_only", "ask", "full"] as const;
export type PermissionMode = typeof PERMISSION_MODES[number];
export const ENGINE_MODE: Record<PermissionMode, "careful" | "ultra"> = {
  read_only: "careful", ask: "careful", full: "ultra",
};
```

Mapping:
- `read_only` → `careful` + единый `READ_ONLY_TOOLS = frozenset({"read", "search_files", "skill_view", "code_search", "wait_children"})` (без `write`/`spawn`/любых mutating tools, без `browser_open`/`web_*`, которые сейчас включены в `children.py:14`, и с полным запретом MCP по `D29`);
- `ask` → `careful`.
- `full` → `ultra`; только явный выбор; hard floor, JEV, hooks сохраняются.
- `never` отсутствует в enum, UI, bridge, конфиге; неизвестное значение — `invalid_request`.

Локализованная строка — только label (`permissionLabel(mode)`), не значение. Смена языка не меняет mode.

### 1.4. Bridge contract (B3, B7, N3)

`harness-app/src/shared/bridge-contract.json` остаётся единственным источником операций; версия повышается при добавлении полей/операций. Новые поля операции:

```json
{
  "folder": "required" | "optional" | "none",
  "mutation": true,
  "confirmation": "native" | "grant",
  "grant": "preview" | "diff" | "apply" | "cycle" | "...",
  "issuesGrant": "...",
  "permission": true
}
```

- `folder:"required"` — `folderId` обязателен; отсутствие → `forbidden/folder_required` **до** spawn, без fallback на `desktop.toml`.
- `folder:"optional"` — можно без папки, только для явного **не-мутирующего** allowlist (`doctor`, `parity.catalog`, `desktop.resources.get`, `execution.policy.get`, `server.status`); мутирующие `desktop.resources.set`, `execution.policy.set`, `server.worker`/`server.check` не используют тихий `desktop.toml` fallback и требуют `confirmation:"native"` (§3.B3, §4.N3).
- `folder:"none"` — папка не нужна и не принимается; неизвестное лишнее поле отклоняется.
- `mutation:true` — операция меняет состояние; требует `confirmation` или `grant`.
- `confirmation:"native"` — main-issued one-shot подтверждение владельца (N3); `grant` — multi-step grant (B3/B7).
- `permission:true` — операция принимает `permission` enum (cycle/agents); main валидирует.

**Validator parity:** правила `checkParam` не дублируются вручную. `harness-app/src/shared/contract-rules.json` содержит типы/границы/коды ошибок (i64 и UTF-8 байты); `contract.ts` и `src-tauri/src/contract.rs` — тонкие интерпретаторы одного JSON; `ContractError` в `contract.ts:41-46` обязан нести `category` и распознаваться `isBridgeError` в `bridge.ts:254-264` (иначе ошибки падают как `protocol/bridge_error`); `BuildContext` TS/Rust поддерживает `{workspace}` строго из `assertBoundFolder` (для `code.search` и аналогичных ops). Python reference-validator `harness/src/harness/desktop_contract.py` используется тестом. Общий corpus `harness-app/tests/fixtures/bridge-cases.json` проверяет `category+code` и `code.search` в Electron fixture, Rust integration и Python contract-test.

### 1.5. IPC DTO (B4)

**Целевые DTO (TS и Rust совпадают по полям):**

```ts
interface AppInfo { version: string; platform: string; profile: "configured" | "missing"; operations: string[]; } // no cli
interface InvokeResult { ok: boolean; op: string; exitCode: number | null; frames: CliFrame[]; text: string; error?: BridgeError; } // no stderrTail
type BridgeEvent = ... // state не содержит stderrTail
type RpcRequest = ... // auth.set с password отсутствует; auth.requestUnlock без payload
```

`text` остаётся только для ops с `kind:"text"`; для `kind:"json"` renderer получает `frames`. Параметры `paramsJson`/`settingsJson` и `task.steer` `{text}` передаются через `stdin`, а не в `argv` (`/proc/<pid>/cmdline`); дочерним CLI передаётся очищенный `env` (allowlist), а `HARNESS_OWNER_PASSWORD` — только серверным/auth операциям (clean-room Antigravity). Единая redaction (включая PEM, URI userinfo, literal password, `Authorization: Basic`, `Cookie`, JWT) выполняется в main/engine до любого DTO, `unified_diff`, экспорта (`cli.py:1213`, `chat_repl.py:98-115`), `_brief()` (`loop.py:764-769`), `crash-*.txt` (`0600` atomic) и лога. `BridgeError {category, code, message, exitCode}` — единственный канал ошибок; сырой stderr в renderer не попадает.

### 1.6. Grants и confirmation tokens (B3, N3)

| Grant | Scope | TTL | Одноразовость | Кто выдаёт |
|---|---|---|---|---|
| `preview` | folder | 15 мин | да, на upload/run | `sync.preview` после успеха |
| `diff` | folder+staging | 60 мин | нет; held на один apply | `sync.diff` |
| `apply` | folder+staging | 24 ч | нет | `sync.apply` |
| `cycle` | folder+draft | 15 мин | да, на `cycle.start` | `cycle.grant` после карточки запуска |

**Confirmation token (N3):**
- Main создаёт запись `{id, op, folderId, paramsSha256, expiresAt, used}` после **нативного** диалога владельца (Electron `dialog.showMessageBox`, Tauri dialog plugin); renderer не может подтвердить программно.
- Renderer передаёт `confirmationId` в `invoke`/`stream.start`; main проверяет op/folder/paramsSha256/TTL/one-shot и потребляет.
- `confirmed:true` из renderer, `--yes` в argv, catalog `action.confirm` — **не** доказательство; main их игнорирует.
- Токен не пересекает IPC в виде секрета; renderer видит только `id` и статус диалога.

### 1.7. Stop / abort contract (B5, N4)

```python
StopMode = Literal["graceful", "interrupt"]
Effect = Literal["none", "applied", "unknown"]

@dataclass
class Report:
    summary: str
    partial: bool
    stop_reason: str
    steps: int
    usd: float
    session: str
    limitations: str = ""
    aborted: bool = False
    effect: Effect = "none"
    aborted_step: int | None = None
```

- `stopped` event/status: `aborted: bool`, `effect: none|applied|unknown`, `aborted_step`; `partial:true` сохраняется.
- `stopped aborted:false` (graceful, tool доработал) ≠ `stopped aborted:true` (interrupt/незавершённый шаг).
- Прерванный шаг не получает `passed`: `step.aborted`/`kind:"step_aborted"`, не `report` успеха.
- `TerminalStatus`: `waiting_user` — **non-terminal** состояние (`PROTOCOL.md §6.1`, `ENGINE-PLAN.md §6.2`), поэтому в `TerminalStatus` **не** добавляется; `status_for_stop("stopped")` маппит в `TerminalStatus.stopped`, а evidence содержит `aborted`/`effect`/`aborted_step`.
- `stop.deferred`: если tool не поддерживает interrupt, событие + graceful завершение; `effect` — `applied|unknown`, не `none` по умолчанию; host **отменяет** короткий таймер `interrupt_grace_ms` (2000 мс) и переходит на graceful budget (не убивая sidecar `SIGKILL` как `crashed`).
- `max_children` — строго «одновременно»: активные + очередь; уменьшение при завершении; либо явное переименование в `max_spawn_total` (выбрано «одновременно», §3.B5).
- `stream.stop` возвращает `{status:"stopped"|"not_found"}` и реально убивает child (SIGTERM → grace → SIGKILL); после stop новых frames нет.

### 1.8. Network policy (N5)

`harness/src/harness/network_gate.py`:
- default deny; разрешение per project/session/once, хранится в конфиге/сессии, не в renderer;
- `web_search`, `web_fetch`, `browser_*` и `skills_marketplace` (`skills.search` / CLI `skills install`) требуют network grant; `READ_ONLY_ACTIONS` больше не освобождает сеть от approval;
- каждый redirect hop перепроверяется; подключение — к проверенному IP с исходным `Host`/SNI; запрещены private/loopback/link-local/reserved/multicast/unspecified и metadata `169.254.169.254` (включая `http://127.0.0.1|localhost|::1` в `skills_marketplace.py:100-125`);
- DNS-rebinding: резолв один раз, connect к проверенному IP, peer-check; повторный DNS не влияет;
- Playwright: `context.route("**/*")` проверяет каждый URL, задаётся `service_workers="block"`, отключаются WebRTC/`ws://` к приватным адресам, межсайтовые куки/auth и опасные веб-разрешения; при этом честно документируется, что без локального egress-прокси полноценный IP-pinning внутри сетевого стека Chromium невозможен (clean-room Antigravity);
- без gate сетевые tools не входят в allowlist роли; UI показывает причину.

### 1.9. Snapshot / checkpoint ownership (B2, N7)

- Snapshot: `.harness/cycles/<id>/manifest.json` + blobs; `.gitignore` для `.harness/`; исключения `.env`, ключи, `.git`, `node_modules`, кэши, symlink, ignored; `excluded:[{path,reason}]`, `complete:false`; лимит объёма; не падать на секрете.
- Checkpoint продолжения — только `Session.write_checkpoint` (`session.py:92`), `<session.dir>/<session>/checkpoint.json`; второго `checkpoint.json` в `.harness/cycles/<id>/` нет.
- `TurnCheckpointStore` — либо обёртка над каноническим snapshot, либо legacy TUI-only; в `AgentLoop` подключается только канонический snapshot. `undo` не читает путь вне `state_dir`, `blob` — только basename, id — regex, manifest id = имя каталога, atomic write.

### 1.10. Parity contract (B7)

Electron и Tauri проходят один corpus:
- одинаковые op/params/folder → одинаковые `category/code`;
- grant/confirmation проверяются одинаково;
- renderer surface = `rpc`/`onEvent` (Electron preload) и `harnessDesktop` (Tauri adapter без `__TAURI__`);
- ни один host не отдаёт `cli`/`stderrTail`/env/password;
- close/quit → stop → checkpoint → exit; ошибки закрытия видимы, не «успех».

### 1.11. Gate / evidence protocol

`CLOSED` присваивается только когда одновременно:
1. код в репозитории и тест в каноническом файле `PLAN.md §Test manifest`;
2. тест **запущен** на зафиксированном коммите; evidence: commit, environment, command, exit, `passed/failed/skipped`, log (без секретов);
3. негативный кейс (обход) действительно не проходит;
4. старые сценарии не сломаны (JEV, server steer, handoff, SQLiteSession, server children);
5. для UI — jsdom + Chromium/manual Tauri/Electron, где применимо.

Без evidence — `OPEN`. `CLOSED-BY-PLAN` — только design, не gate.

---

## 2. Порядок и зависимости

### 2.1. Волны

| Волна | Работы | Почему так | Live writes |
|---|---|---|---|
| 0 | этот документ; contract/DTO decisions | сначала фиксируются контракты, чтобы не кодировать вслепую | запрещены |
| 1 | B1 → B6 → B4 → B3 → N3 | approval/enum/IPC/folder/confirmation не пишут пользовательские файлы; можно проверять на temp/fake | запрещены |
| 2 | N1 → B2 → N2 → N7 → B5 → N4 | единый secret list до write-guard; atomic до live-write; containment; stop после safe write | запрещены до gate |
| 3 | N5 → B7 → N6 | network-gate и parity/close/license/surface — после bridge/stop; close foundation не тянет phase 5 | запрещены до gate |
| 4 | evidence и live-write gate | все тесты + ручное закрытие + negative cases | разрешены только после полного gate |

**Почему B3 раньше B2:** B3 меняет только bridge/contract и не касается файлов; его тесты не требуют live writes. **Почему B2 после N1:** нельзя чинить запись «тем же списком», пока списка нет. **Почему B5 после B2:** interrupt безопасен только с atomic write и snapshot. **Почему B7 после B3/B4/B5/N4:** parity проверяет уже исправленные grant/DTO/stop; close использует stop. **Почему N5 в волне 3:** network-gate не должен блокировать исправление записи/остановки, но до acceptance обязателен.

### 2.2. Граф зависимостей

```
B1 ──► B6
 │      │
 ├──► B2 ◄── N1 ◄── N2
 │      │        │
 │      ├──► B5 ◄┘
 │      │     │
 │      │     └──► N4 ◄── B7
 ├──► B3 ──────────────► N3
 │      │                 │
 │      └──► B7 ◄── B4 ◄──┘
 │              │
 │              └──► N6
 └──► N5 (SAF-05)
N7 ◄── N1/B2/SAF-01..03
```

**Forward-gate dependencies (честно):** B2 окончательно закрывается только после `SAF-02` (atomic) и `SAF-01` (snapshot); B5 — после `ENG-04` (полный interrupt) для полного закрытия, gate берёт phase-2 минимум; B7 — после `SAF-07`/`SID-06` (close/sidecar) для полного lifecycle, gate берёт foundation. Это не отменяет исправления; это запрещает объявлять `CLOSED` раньше связанного gate.

### 2.3. Параллелизм

- B1, B6, B4, B3, N3 можно вести параллельно после согласования DTO/contract (волна 1), но B3/N3 мержат после B4, чтобы не дважды менять `ipc.ts`.
- N1 и B2 — последовательно; N2 после N1; N7 после B2.
- B5 и N4 — последовательно по контракту `stream.stop`; engine-часть B5 можно начать после B1.
- N5, B7, N6 — после волны 2; N6 после B7 (surface).
- Никакая волна не начинается, пока предыдущая не прошла свой gate; исключение — read-only/fake-core проверки.

---

## 3. Блокеры B1–B7

### 3.B1. Approval fail-open: `never` и unknown обходят hard floor

**Факты кода.** `harness/src/harness/safety.py:119-136` — `never` возвращает `None` до guard, unknown — `None`; `guard_reason` (`:114-116`) не вызывается. `loop.py:163,801` — `approval_mode="never"` по умолчанию; `cli.py:162-181` — у `run` нет `--mode`, но есть `--intake ultra` и `--auto-mode` (`:178-181`); `chat_p` (`:187`) принимает `never`; в `harness local run` (`cli.py:329,1858`) `--mode` занят boolean-флагом. `loop.py:722-743` — danger/secret считаются, но `ask is None`, а `PreToolUse` стоит после них и при `updated_input` (`:740-741`) не перепроверяет `actions.validate()`/hard floor/`confirm`/JEV; `hooks.py:170-180` при ошибке/таймауте возвращает `allow=True` и передаёт полный `os.environ`. `test_approval_mode.py:52-57` закрепляет баг.

**Точный fix.**

1. `safety.py`:
   - `APPROVAL_MODES = {"ultra","careful"}`; `LEGACY_APPROVAL_MODES = {"smart","always"}`; `NEVER` — только `TEST_ONLY`.
   - `MODE_PROMPT_HINT` без пользовательского `never`; предупреждение для `--unsafe-auto`.
   - `needs_confirmation(mode, action, danger, secret=None) -> str | None`:
     * `guard = danger or secret`; `if guard: return guard` — до любой логики режима;
     * read-only action → `None`;
     * `never` → `guard` (None для рутины, но hard floor уже отработал);
     * `ultra/smart` → `None` для рутины, guard для опасного;
     * `careful/always` → `guard` или `"режим {mode}"`;
     * неизвестный/`None` → `"неизвестный режим {mode!r}: требуется подтверждение"` (fail-closed).
   - `looks_like_secret_path`/`secret_reason` импортируют `secret_paths` (N1), но B1 не зависит от N1 для fail-closed.
2. `loop.py` + `hooks.py`:
   - `_execute` явно: `guard = guard_reason(action, s.workspace)`; `ask = guard or needs_confirmation(...)`; если `ask` и `confirm` отсутствует/вернул false — `_done_step(..., "отказ владельца/нет подтверждения")`, tool не вызывается.
   - `PreToolUse`: либо запретить `updated_input`, либо после `updated_input` обязательно перепроверять `actions.validate()` и заново прогонять `allowlist → guard_reason → needs_confirmation → confirm → JevGate`.
   - `hooks.py`: при `OSError`/`SubprocessError` (timeout) — **fail-closed** (`allow=False, decision="deny"`); передавать command-хуку очищенный `env` (без `HARNESS_OWNER_PASSWORD` и секретов хоста) и `start_new_session=True` на POSIX; проектные хуки требуют trust-подтверждения по `sha256` (ZCode 4.0 + Claude Code).
   - `Deps.approval_mode: str | None = None`; `_build`/`Shared` требуют явный mode: `ValueError`, если `None`; `never` — только при `deps.unsafe_auto` (новое поле, default False).
   - `_execute` повторно проверяет `should_stop` перед tool (B5), но B1-фикс не полагается на это.
3. `cli.py`:
   - `run_p.add_argument("--mode", choices=("careful","ultra"), required=True)`; развести `local run --show-mode` (бывший boolean `--mode` на `cli.py:329,1858`) и `--mode careful|ultra`; покрыть `--intake` и `--auto-mode` (`cli.py:178-181`) тем же fail-closed правилом без `never`; `--unsafe-auto` — скрытый тестовый флаг, печатает предупреждение; без `--mode` — usage error, ни одного tool.
   - `chat --mode` choices `ultra|careful|smart|always` (без `never`); `/mode never` в `tui/chat_repl.py:484-488` отклоняется, кроме `--unsafe-auto`.
   - `_default_deps` не задаёт mode; `run`/`chat` передают `dataclasses.replace(deps, approval_mode=args.mode, unsafe_auto=...)`; `offline_worker.py:257`, `server_runtime.py:370-373` — явный mode или `allow_write=False`.
4. `handoff`/`Report`: mode записывается в step/evidence как `approval_mode`, чтобы отчёт не терял режим.
5. Тест, закрепляющий баг, удалить/переписать: `test_never_and_default_do_not_ask` больше не существует в старом виде.

**Порядок.** 1) safety; 2) loop; 3) CLI/server/offline; 4) тесты/доки.

**Зависимости.** B6 (UI enum) — после B1; B4 (bridge не передаёт mode) — независимо. B1 не зависит от N1 для fail-closed, но secret-guard использует N1.

**Тесты.**
- `harness/tests/test_permissions_matrix.py::test_unknown_mode_fails_closed`
- `::test_never_cannot_bypass_hard_floor`
- `::test_run_requires_explicit_mode`
- `::test_server_runtime_requires_explicit_mode`
- `::test_confirm_absent_denies_ask`
- `::test_never_unreachable_from_chat`
- `::test_pre_tool_use_revalidates_hard_floor`
- `::test_hook_failure_fails_closed`
- `::test_intake_and_local_run_require_explicit_mode`
- `harness/tests/test_approval_mode.py` — переписать под новый контракт (не закреплять default `never`).

**Gate.** `harness run` без `--mode` завершается usage до модели/tool; `never` недостижим из UI/конфига; `guard_reason` вызывается до mode; unknown → ask/deny; ни один mutating tool не выполняется без явного mode. Evidence: тесты + `rg` по `Deps(`/`approval_mode` (все call sites явные).

**Rollback.** Revert коммита B1; старый `never`-default **не** включать. `unsafe_auto` — compile/test-only, не release-config. При откате release остаётся read-only/fake-core; live writes запрещены.

**Residual risk.** Hard floor — эвристика (`danger/secret`), не видит `.git/config` (N2), Prompt injection управляет намерением, `ultra`/`full` всё ещё пишет; `confirm` — человеческий клик.

---

### 3.B2. `LocalPort.write` не защищает секреты; нет atomic write

**Факты кода.** `tools.py:216-233` — `write_text` + `chmod 0600`, без secret-guard; `read` (`:170-189`) — неполный список; `patch.py:25-33` — свой `_SECRET_NAMES`, уже; `patch.py:57,115,157` — `write_text`; `TurnCheckpointStore.save` падает на секрете; `dontdo/guards/harness_tools.py` уже atomic, но не LocalPort.

**Точный fix.**

1. `harness/src/harness/secret_paths.py` + JSON (N1): единый `is_secret_path`, `is_secret_read_denied`, `is_vcs_or_config_path`, `read_allowlist`.
2. `harness/src/harness/atomic_write.py` — по §1.2; `WriteReceipt`.
3. `tools.py`:
   - Запрещено вызывать `self._resolve(path)` **до** проверки symlink/hardlink (`tools.py:217` — мёртвый код!). Открытие ведётся пошагово от корня `workspace` через `dir_fd` (`O_NOFOLLOW | O_DIRECTORY`), с проверкой `st_nlink == 1` и `st_dev` (исключает hardlink на `.env`), а затем `if is_vcs_or_config_path(rel) or is_secret_path(rel): raise ToolError("защищённый путь: запись запрещена")`.
   - `LocalPort.write`: после `dir_fd`/secret/VCS-проверок — `atomic_write_text(..., mode=0o600)` (§1.2); `invalidate` read tracker после успеха.
   - `LocalPort.read`: тот же пошаговый `dir_fd` (`O_NOFOLLOW | O_DIRECTORY`) + `st_nlink == 1` + `st_dev`, затем `is_secret_read_denied(rel)` + read-allowlist (`*.pub`, `public.pem`, `.env.example/...`); не глотать `ImportError` на `dontdo.guards.secrets` (`tools.py:198-203`) без `safety.redact`, а `untrusted()` (`tools.py:43-45`) экранирует `</untrusted_content>`; абсолютный путь проверяется так же (включая `NFKC` и запрет `:`).
   - `LocalPort.search_files` (`tools.py:235-247`) и `code_search.py:202-244,301` (`sniper_search` для `code.search`): проверять `self._ws`/`dir_fd` (отклоняя выход за `workspace` и симлинки `leak.py -> .env`), исключать `_is_protected`/`.harness/`/`is_secret_read_denied`, пропускать `snippet` через `redact()` и оборачивать в `untrusted()`.
   - `_resolve` не ослаблять; symlink/hardlink негативные тесты (включая hardlink на `.env` при `read` и `snapshot`).
4. `patch.py`:
   - `_safe_workspace_path` вызывает `assert_write_path_allowed` (canonical) вместо локального `_SECRET_NAMES`; `.git`/CLI-config — deny; path containment сохраняется.
   - `apply_search_replace`: read → `atomic_write_text` с `expected_base_sha256` от прочитанного; `apply_unified_diff`: собрать результат, `atomic_write_text` per file; manifest/undo — atomic.
   - `TurnCheckpointStore.save`: для секретного пути — `excluded` + `complete:false`, не exception; blob/manifest через `atomic_write_bytes`; `undo` — atomic, containment (N7).
5. `safety.py`: `secret_reason` использует `secret_paths` (одна таблица); `READ_ONLY_ACTIONS` не расширять.
6. Snapshot (phase 1): `harness/src/harness/snapshot.py` — manifest с hash/size/mode, `excluded`, `complete:false`; `LocalPort`/patch не вызывают snapshot напрямую; loop — после `SAF-01`.
7. Server port `dontdo/guards/harness_tools.py` — импортирует canonical list; atomic-код не дублировать, либо оставить обёртку с parity-тестом.

**Порядок.** N1 (§4.N1) → atomic helper → LocalPort.write/read → patch.apply_* → TurnCheckpointStore → snapshot → parity Rust/TS.

**Зависимости.** B1 (mode не отменяет guard), N1 (список), N2 (VCS/config), SAF-01/SAF-02 для полного закрытия snapshot/atomic. B5 использует atomic для безопасного interrupt.

**Тесты.**
- `harness/tests/test_atomic_write.py::test_secret_path_write_denied`
- `::test_patch_atomic_write`
- `::test_env_not_in_snapshot`
- `::test_write_id_ed25519_denied`
- `::test_read_credentials_json_denied`
- `::test_symlink_hardlink_traversal_denied`
- `::test_hardlink_secret_read_and_snapshot_denied`
- `harness/tests/test_secret_paths.py::test_secret_list_parity_py_ts_rs`
- `::test_matrix_all_layers`
- `harness/tests/test_cycle_snapshot.py::test_snapshot_excludes_and_marks_incomplete`
- `harness/tests/test_cycle_rollback_conflicts.py` (base/result hash, 3-way) — phase 1.

**Gate.** Ни один tool не читает/пишет/патчит секретный путь; `.env`/`id_ed25519`/`credentials.json`/`.pfx`/`authorized_keys` не пишутся; каждая live-запись atomic с `base/result sha256`; snapshot содержит `excluded`/`complete:false`; списки Python/TS/Rust совпадают; негативные `..`/symlink/hardlink/`.env.`/`.pfx` не проходят.

**Rollback.** `atomic_write` и `secret_paths` — отдельные коммиты; при откате release возвращается к предыдущему тегу, **не** к `write_text`-пути. Feature flag `safe_write` может отключать только новые snapshot-фичи, но не secret-deny/atomic в release. Старые циклы не читаются без миграции `.harness` версии.

**Residual risk.** Эвристика имён не ловит секреты в произвольных файлах/содержимом; symlink/hardlink TOCTOU до `openat/O_NOFOLLOW` (helper снижает, но не устраняет все гонки); права владельца/рута; секреты в stdout/stderr (B4); Windows path semantics.

---

### 3.B3. Grant проверяется только при наличии `folderId`

**Факты кода.** `bridge.ts:128-134` — grant только `if (folder && ...)`; `bridge.ts:229-238` — `folderId?`; `bridge.rs:224-231` — та же логика; `bridge-contract.json` — grants `preview/diff/apply`, `cycle.*` нет; без folder используется `sessionDir/desktop.toml` (`bridge.ts:141`, `bridge.rs:255`).

**Точный fix.**

1. `bridge-contract.json`: добавить `folder` для каждой операции (или вывести: `workspace:true`/`ssh:true`/`grant` ⇒ `required`); `folder:"none"` — только явный allowlist. Версия контракта +1.
2. `shared/ipc.ts::parseRequest` (invoke/stream.start): после `isOperation` — `const requireFolder = spec.grant !== undefined || spec.workspace === true || spec.ssh === true || spec.folder === "required"`; если `requireFolder && raw.folderId === undefined` → `ContractError("forbidden","folder_required")` **до** `handle`/spawn; `folder:"none"` + `folderId` → `invalid_request`.
3. `main/bridge.ts::run`: защитная проверка `if (spec.grant && !folderId) throw forbidden/folder_required`; `if ((spec.workspace || spec.ssh) && !folderId)` — то же; `folder()` больше не принимает `undefined` для этих ops; `configFor(folder)` только при наличии folder и пишет `<id>.toml` **атомарно (`0600`)** без `[server]`; `desktop.toml` fallback — только для не-мутирующих allowlisted no-folder ops (`doctor`, `parity.catalog`, `desktop.resources.get`, `execution.policy.get`, `server.status`); мутирующие `desktop.resources.set`, `execution.policy.set`, `server.worker`/`server.check` не используют `desktop.toml` fallback и требуют `confirmation:"native"`.
4. `src-tauri/src/ipc.rs::parse_request` + `bridge.rs::run_op`: те же проверки; `run_op` не строит config без folder для required и пишет `configFor` атомарно (`0600`, без окна прав до `set_permissions`); ошибка `forbidden/folder_required`.
5. `ContractError` (`shared/contract.ts:41-46`) получает поле `category` (`invalid_request`, `forbidden`, `invalid_contract`, ...), `isBridgeError` (`bridge.ts:254-264`) распознаёт его без деградации в `protocol/bridge_error`; `BuildContext` в `contract.ts` и `contract.rs` поддерживает `{workspace}` строго из `assertBoundFolder` (для `code.search`).
6. `cycle.*` (phase 3, но контракт фиксируется сейчас): `cycle.grant` выдаёт `cycle` grant (folder+draft, TTL 15 мин, one-shot; списывается атомарно до `await`); `cycle.start` требует grant; `cycle.stop` — `cycleId`, принадлежащий folder; `cycle.*` все `folder:"required"`, `workspace:true`.
7. Contract-test обходит все операции с `folderId` и без; для grant — без preview/diff; `bridge-cases.json` проверяет `category+code` и `code.search`.

**Порядок.** Контракт/поля → TS validator → bridge.ts → Rust → corpus/parity (B7).

**Зависимости.** B7 (parity) для одинакового поведения; `bridge-cycle` phase 3 для реальных `cycle.*`; B4 для отсутствия пути/argv в renderer.

**Тесты.**
- `harness/tests/test_desktop_bridge_protocol.py::test_granted_op_requires_folder`
- `::test_workspace_op_requires_folder`
- `::test_cycle_start_requires_grant`
- `::test_cycle_stop_wrong_folder`
- `harness-app/tests/bridge.test.ts::granted_op_without_folder_is_forbidden`
- `::contract_error_preserves_category_and_code`
- `::code_search_workspace_placeholder`
- Rust integration `granted_op_without_folder_is_forbidden`
- `test_electron_tauri_parity` (B7).

**Gate.** Нет пути, где grant-операция или workspace/ssh-операция выполняется без folder и grant; нет spawn CLI для такого запроса; Electron/Tauri одинаковы; `desktop.toml` не используется как обход.

**Rollback.** Contract version bump + revert; старый fallback не возвращать (он и есть дыра). `cycles=real` feature flag off; `cycle.*` не регистрируются, пока sidecar не готов.

**Residual risk.** Grant привязан к folder/staging, не к файлам; TTL/часы; owner выбирает папку (symlink отклоняется при bind); no-folder allowlist (`doctor`, `parity.catalog`, config ops) остаётся.

---

### 3.B4. Renderer получает CLI path/stderr и может задавать owner password

**Факты кода.** `bridge.ts:51-58` — `appInfo.cli`; `ipc.ts:34-48` — `stderrTail` в `InvokeResult`/`state`; `bridge.ts:145` — `HARNESS_OWNER_PASSWORD`; `ipc.ts:62,123-127` — `auth.set(password)`; `LeftDock.tsx:28`, `review.ts:27` читают; Tauri `bridge.rs:88-103,598`, `ipc.rs:263-274`; Tauri runner redacts, Electron runner — нет.

**Точный fix.**

1. `shared/ipc.ts`:
   - `AppInfo` без `cli` (только `version/platform/profile/operations`).
   - `InvokeResult` без `stderrTail`; `BridgeEvent.state` без `stderrTail`.
   - `RpcRequest`: удалить `auth.set` с `password`; добавить `auth.requestUnlock` (без payload) и `auth.clear`; `parseRequest` отклоняет `auth.set`/лишние поля.
   - `BridgeError` — единственный канал ошибок; `text` — только `kind:"text"` и redacted.
2. `main/bridge.ts`: `appInfo` без `cli`; `run`/`stream.start` не кладут stderr в результат/событие; `handle` `auth.requestUnlock` вызывает `options.secretProvider.unlock()`; пароль только в main-памяти/OS keychain; `HARNESS_OWNER_PASSWORD` передаётся в `env` **только** серверным/auth операциям, не всем CLI-командам; `folder_token` фиксируется при `folder.choose`/`cycle.grant` (не пересчитывается поздно из `workspace.root` в `configFor`); `keyFile` проверяется через `lstat` (не symlink) и `0600` (как `sync_transport.py:267-279`); `clear` при quit.
3. `main/runner.ts` + `bridge-contract.json`: перенести `--params-json {paramsJson}` (`parity.*`), `--settings-json` и `task.steer` `{text}` из `argv` в `stdin`; очищать `env` детей (allowlist вместо `{ ...process.env }`); `RawRun.stderrTail` остаётся внутренним; `asResult` логирует redacted (`main/redact.ts`, те же паттерны, что Tauri) и **не** добавляет поле в DTO.
4. Renderer + `main/index.ts`: `LeftDock.tsx` убрать показ `info.cli`; `review.ts` не читает `stderrTail`; ошибки — `RpcError.info.category/code/message`; UI-текст не содержит путей CLI; `main/index.ts:29-35,61` ограничивает `will-navigate` точным URL `dist/renderer/index.html` (не любой `file://`), запрещает `will-attach-webview`, проверяет `event.senderFrame` и валидирует URL/host/control-chars для `shell.openExternal` и `setWindowOpenHandler`.
5. Tauri `ipc.rs`/`bridge.rs`: `AppInfo` без `cli`; `InvokeResult` без `stderr_tail`; `BridgeEvent::State` без `stderr_tail`; `AuthSet` удалить/заменить `AuthRequestUnlock`; `runner.rs` делает `env_clear()` + allowlist (вместо `runner.rs:99-103`), проверяет `keyFile` (`lstat`/0600) и применяет `redaction` до DTO/лога.
6. Secret provider: Electron `safeStorage` + зашифрованный файл/keychain; Tauri `keyring` crate; `unlock()` — main-owned native prompt (или keychain lookup), renderer не видит ввод; env не логируется; `auth_state` — только `passwordSet`.
7. Redaction parity: общий список паттернов в `harness-app/src/shared/redaction-rules.json` (включая PEM-блоки, URI-userinfo, literal password, `Authorization: Basic`, `Cookie`, JWT) → TS, Rust и Python `safety.py`; единый `redact` для `stderr`, `frames`, `text`, `unified_diff` (`sync_transport.py:1476`), `export_session_markdown` (`cli.py:1213` и `chat_repl.py:98-115` + atomic/secret-check), `AgentLoop._brief()` (`loop.py:764-769`, плюс обновление `label` после `PreToolUse.updated_input`) и `crash-*.txt` (`loop.py:612-619`, писать `0600` atomic); тест parity. `HARNESS_OWNER_PASSWORD` в env не попадает в логи/ошибки.

**Порядок.** DTO TS → main bridge/runner/redact → renderer → Rust DTO/runner → tests.

**Зависимости.** B6 (UI mode) для одновременного изменения renderer; B7 parity; keychain-дизайн phase 3; N3 (renderer confirmation) — тот же native-owner канал.

**Тесты.**
- `harness-app/tests/bridge.test.ts::app_info_has_no_cli_path`
- `harness-app/tests/ipc-contract.test.ts::invoke_result_has_no_stderr`
- `::state_event_has_no_stderr`
- `::auth_set_from_renderer_rejected`
- `harness/tests/test_desktop_bridge_protocol.py::test_owner_password_never_from_renderer`
- `::test_ipc_payload_has_no_secrets`
- Rust unit `app_info_and_invoke_dto_have_no_cli_or_stderr`
- redaction parity test.

**Gate.** В IPC-полезной нагрузке нет CLI path, stderr, env, password; `auth.set` из renderer отклоняется; `authState` не содержит пароль; события/логи redacted; DTO TS/Rust совпадают по отсутствующим полям.

**Rollback.** DTO version bump; renderer/main/Tauri выпускаются вместе; revert коммита. Не возвращать `cli`/`stderrTail` как «совместимость»: это дыра. Keychain-провайдер можно заменить на main-prompt, но не на renderer-password.

**Residual risk.** XSS может вызывать разрешённые ops; `text` stdout может содержать данные репозитория; redaction неполон (неизвестные форматы); пароль в памяти main до закрытия; native prompt можно спуфить UI-текстом, но не подделать возврат.

---

### 3.B5. `stop` не убивает child и не даёт честный `aborted`/`effect`

**Факты кода.** `loop.py:457-470` — `should_stop` на границе, `_stopped` только `partial=True`; `Report` (`:125-141`) без `aborted/effect`; `children.py:113-155` — `join()` без cancel; `children.py:72-79` — `_spawn_attempts` кумулятивен; `handoff.py:94-101` — `TerminalStatus` не содержит `waiting_user` (и по `PROTOCOL.md §6.1` `waiting_user` — non-terminal); `_execute` (`:693-760`) не проверяет stop перед tool; `runner.rs:132-136,184-224` убивает только прямой PID без `process_group(0)` и не делает `abort()` на `stderr_task`; Electron `detached:false` не изолирует группу.

**Точный fix.**

1. `harness/src/harness/cancel.py` (новый): `StopMode`, `CancelToken` (`request(mode)`, `requested`, `mode`, `reason`, `deadline`), `StopDeferred`.
2. `loop.py`:
   - `Report` + `aborted/effect/aborted_step` (§1.7); `_finish(..., aborted=False, effect="none", aborted_step=None)`; `_stopped(mode, ...)`.
   - `_execute` в начале: `if self.s.cancel.requested`: `graceful` → `_stopped("graceful", aborted=False, effect="none")`; `interrupt` → `_stopped("interrupt", aborted=True, effect="none", aborted_step=self.step+1)`, tool не вызывается.
   - `_done_step`: для `aborted` — `kind:"step_aborted"`/`step.aborted`, не `passed`; `effect`:
     * tool не вызывался → `none`;
     * tool вернул успех до stop → `applied`;
     * tool упал/неизвестно → `unknown`.
   - `stop.deferred`: если `interrupt` во время non-cancellable tool — событие, затем graceful; `effect` не `none` по умолчанию; host **отменяет** короткий таймер `interrupt_grace_ms` (2000 мс) и ждёт по graceful-budget.
   - `_model_step` проверяет `cancel` до/после модели; `should_stop` остаётся совместимым, но `CancelToken` — источник истины.
   - `handoff.py`: `waiting_user` в `TerminalStatus` **не** добавляется (согласовано с `PROTOCOL.md §6.1` и `ENGINE-PLAN.md §6.2`); `status_for_stop("stopped")` → `TerminalStatus.stopped`; evidence содержит `aborted`/`effect`/`aborted_step`.
3. `children.py` + `hooks.py`:
   - `ChildHandle {child_id, role, thread, cancel, report, started_at}`; `ChildManager._active: dict`; `_pending`.
   - `spawn` лимит: `len(_active)+len(_pending) >= max_children` → отказ «одновременно не более N»; `wait_children` перемещает batch в `_active`, в `finally` уменьшает; `state()` сохраняет `active` (на resume active не восстанавливать как живые, только pending).
   - `stop(child_id|all, mode)`: `cancel.request`; `join(timeout)`; если жив — `partial/aborted`, не daemon-поток без учёта; `wait_children` принимает `CancelToken` и изолирует/прерывает дочерние процессы; `hooks.py` использует `start_new_session=True` на POSIX.
   - `_run_child` передаёт `CancelToken` ребёнку; `AgentLoop` ребёнка проверяет.
4. `server_children.py`/`server_runtime.py`: per-child stop/abort маппится на тот же `ChildReport`/`aborted`; если сервер не поддерживает — `stop.deferred`/`unsupported`, не «успех».
5. Host `stream.stop` — N4 (`detached:true` + kill `-pgid` в Node, `process_group(0)` + `stderr_task.abort()` в Rust); `cycle.stop`/sidecar stop — phase 3; B5 gate берёт engine + host stop.

**Порядок.** cancel.py → Report/handoff → `_execute`/`_done_step` → children/hooks → server path → host N4.

**Зависимости.** B1; B2 (atomic безопасный interrupt); `ENG-04` для полного interrupt; `PROTOCOL.md §6.3`; phase 2 — минимальные `aborted/effect` + per-child stop; полный UI/`stop(interrupt)` — поздняя фаза 6. B7 close использует stop.

**Тесты.**
- `harness/tests/test_stop_interrupt.py::test_stop_does_not_leave_child_running`
- `::test_aborted_is_not_passed`
- `::test_max_children_per_batch`
- `::test_stop_before_execute_skips_tool`
- `::test_graceful_stop_has_aborted_false`
- `::test_interrupt_unknown_effect`
- `harness/tests/test_stop_no_child_leak.py`
- `harness/tests/test_max_children_per_batch.py`
- `harness/tests/test_handoff.py::test_aborted_effect_fields_and_waiting_user_non_terminal`
- `harness/tests/test_desktop_bridge_protocol.py::test_stream_stop_kills_child` (N4).

**Gate.** После stop нет работающих child/потоков/pgid; `stopped aborted:false` ≠ `aborted:true`; прерванный шаг не `passed`; `effect` записан; `max_children` соответствует «одновременно»; `TerminalStatus` согласован с `PROTOCOL.md §6.1`.

**Rollback.** `stop_interrupt` flag для phase-2 поведения; graceful всегда; `Report` поля additive; при откате UI не показывает interrupt, но `aborted/effect` остаются в контракте. Полный interrupt не возвращать в «v2».

**Residual risk.** Синхронный Python/OS-syscall нельзя прервать; внешние процессы/серверные задачи; `effect=unknown` при краше; LLM уже мог инициировать side effect; child thread на C-extension может не остановиться — `partial`, не «успех».

---

### 3.B6. `permissionMode` — локализованная строка, а не enum

**Факты кода.** `studio.tsx:126` — `t("Local","Локально")`; `workspace.tsx:93` — `"smart"`; `Composer.tsx:60`, `settings/ModelsPolicySection.tsx:91` — строка как значение; `tests/ui/conversation-local.test.tsx:26` — `permissionMode:"Ask"`; в shared-контракте enum нет. В `children.py:14` `browser_open`/`web_*` включены в `READ_ONLY`; в `loop.py:929-939` `resume_task` берёт `role = cp.get("role", "lead")` и не хранит `permission_mode`/`allowed_tools` в `checkpoint.json`; `memory_runtime.py:75-95` и `skills.py:138` вставляют данные в `<hidden_prompt>` в system-сообщении (`loop.py:234`) без экранирования `</hidden_prompt>`.

**Точный fix.**

1. `harness-app/src/shared/permissions.ts`:
   - `PERMISSION_MODES`, `PermissionMode`, `ENGINE_MODE`, `READ_ONLY_TOOLS = ["read", "search_files", "wait_children"]` (без `write`/`spawn`/сети), `permissionLabel(mode, t)` — label только.
   - `parsePermissionMode(value): PermissionMode` — unknown → `ContractError("invalid_request","unknown_permission")`.
2. `shared/ipc.ts`: `invoke`/`stream.start` — опциональный `permission?: PermissionMode` только для `spec.permission:true`; `cycle.start` — обязательный `permission`; `parseRequest` валидирует enum; `confirmed` не влияет на mode.
3. `renderer/studio.tsx`: state `permissionMode: PermissionMode = "ask"`; `setPermissionMode`; label через `permissionLabel`; убрать `t("Local","Локально")` как значение. `renderer/workspace.tsx`: `useState<PermissionMode>("ask")`. `Composer.tsx`/`ModelsPolicySection.tsx` — selector отдаёт enum, показывает label; `studio/types.ts` — тип.
4. `harness/src/harness/permissions.py`: `PermissionMode(StrEnum)`; `engine_mode`; `allowed_tools(mode, role)`; `read_only` = role ∩ `READ_ONLY_TOOLS` (`{"read", "search_files", "wait_children"}`, убрать `browser_open`/`web_*` из `children.py:14`), `ask` → careful, `full` → ultra; `never` отсутствует.
5. `loop.py` + `memory_runtime.py` + `skills.py`:
   - `_build`: `permission_mode` → `approval_mode=engine_mode(...)`, `allowed &= allowed_tools(...)`; `_run_child` наследует (маршрутизация запросов прав субагента к родителю с указанием инициатора, clean-room ZCode 4.0); `spawn` в `read_only` отсутствует; bridge/CLI передают enum, не строку.
   - `checkpoint.json` + `resume_task` (`loop.py:929-939`): сохранять и валидировать `role` (безопасный default `"researcher"`, не `"lead"`), `permission_mode` и `allowed_tools`.
   - `memory_runtime.py:75-95`, `skills.py:138`, `skills_kb.py:564`: перенести вставки памяти/скиллов из `<hidden_prompt>`/`role:"system"` в `<untrusted_content>` с экранированием закрывающих тегов.
6. UI tests: смена языка не меняет mode; selector не отдаёт `"Локально"`/`"Ask"`.

**Порядок.** shared enum → main validation → renderer → Python mapping/resume/untrusted_content → tests.

**Зависимости.** B1 (engine modes/fail-closed); B3/B4 (передача), N3 (main-side confirmation); N5 (`read_only` не должен получать сеть без gate).

**Тесты.**
- `harness-app/tests/protocol-contract.test.ts::permission_mode_enum`
- `harness/tests/test_permissions_matrix.py::test_ui_mode_mapping`
- `::test_read_only_cannot_write_or_spawn`
- `::test_resume_task_preserves_role_and_mode`
- `::test_memory_and_skills_escaped_in_untrusted_content`
- `harness-app/tests/ui/permission-selector.test.tsx::permission_selector_returns_enum`
- `test_desktop_bridge_protocol.py::test_unknown_permission_rejected`
- `tests/ui/conversation-local.test.tsx` — обновить `permissionMode` на enum.

**Gate.** В протоколе только `read_only|ask|full`; ни одна локализованная строка не управляет правами; unknown → `invalid_request`; `read_only` не пишет/не spawn; `never` отсутствует.

**Rollback.** `permission_enum` migration flag; default `ask`; старые строки игнорируются/отклоняются, не маппятся в `full`. UI без selector остаётся `ask`, не `never`.

**Residual risk.** Ошибка mapping (`read_only` всё ещё сеть/браузер — N5); owner выбирает `full`; label может ввести в заблуждение; старые сохранённые `"smart"` мигрируются в `ask`, не в `full`.

---

### 3.B7. Tauri parity, close-checkpoint, license

**Факты кода.** `contract.rs:8` уже встраивает общий `bridge-contract.json`; `contract.ts`/`contract.rs` — две реализации правил; `bridge.rs:224` повторяет grant; `app_info.cli`; `stderr_tail`; `Cargo.toml` без license; `harness-app` AGPL без LICENSE; `lib.rs` без close-handler; Electron `app.quit()` без `before-quit`; `withGlobalTauri:true`; `src-tauri/tests` нет.

**Точный fix.**

1. **Contract parity:** `contract-rules.json` + corpus `bridge-cases.json` (§1.4). `contract.ts`/`contract.rs` интерпретируют одни правила и возвращают одинаковые `category/code`; Python `desktop_contract.py` — reference для `test_desktop_bridge_protocol.py`. `bridge-contract.json` версия +1; `cycle.*` — phase 3.
2. **Parity tests:** Electron fixture `harness-app/tests/bridge-parity.test.ts` (fake `invokeCli`, temp store) и Rust integration `src-tauri/tests/parity.rs` (создать каталог) прогоняют один corpus: grant/folder, unknown op/param, DTO без cli/stderr, stream.stop, close. Python test сравнивает коды всех трёх.
3. **Close/quit:**
   - Единый shutdown budget во всех документах и обоих host: **5000 мс** (`before-quit` / Tauri close).
   - Electron `main/index.ts`: `let quitting=false`; `app.on("before-quit", (event) => { if (quitting) return; event.preventDefault(); quitting=true; void bridge.shutdown({timeoutMs:5000}).finally(()=>app.exit(0)); });`
   - `bridge.shutdown`: stop all streams/sidecars (N4, `SIGTERM→grace→SIGKILL(-pgid)` на POSIX **до** `app.exit(0)`), wait bounded, clear password/grants, emit `shutdown`; sidecar phase 3 — `stop` command + checkpoint; CLI foundation — SIGTERM handler in `cli.py` translates to stop/checkpoint; no checkpoint → warning, not success.
   - Tauri `lib.rs`: guard `shutting_down: AtomicBool` чтобы `CloseRequested` (предотвращает повторный выход из всего приложения и дубль `ExitRequested`) и `RunEvent::ExitRequested` выполняли `bridge.shutdown().await` + `SIGTERM→SIGKILL(-pgid)` **до** `app.exit(0)`. `bridge.shutdown` async in `bridge.rs`.
   - Test close: fake CLI writes checkpoint on SIGTERM; both hosts wait and checkpoint exists; kill -9 path shows warning.
4. **License:** добавить `harness-app/LICENSE` (AGPL-3.0-or-later), `backend/LICENSE`; `harness-app/src-tauri/Cargo.toml` `license = "AGPL-3.0-or-later"`; `harness-app/NOTICE`/`THIRD_PARTY_NOTICES.md`; `harness/NOTICE` уже; server roles не перелицензировать (quarantine/reference); `license-notices` phase 7 gate.
5. **Surface (N6):** `withGlobalTauri:false`; capabilities only `core:default` + `dialog:allow-open` (не `dialog:default`); узкий `init-bridge` (`initialization_script` в `src-tauri/src/lib.rs`, без `@tauri-apps/api` и без `window.__TAURI__`), открывающий только `window.harnessDesktop = { rpc, onEvent }`; `harness_rpc` validates window label/URL + `on_navigation`; Electron `ipcMain` validates `senderFrame`, exact `will-navigate` (`dist/renderer/index.html`) и запрещает `will-attach-webview`.
6. **Close-checkpoint scope:** foundation — host stop → CLI/sidecar checkpoint → exit; полный resume/deadline/close UX — phase 5 (`lifecycle`). Gate B7 требует foundation, не весь lifecycle.

**Порядок.** contract-rules/corpus → TS/Rust validators → parity tests → close handlers → license → N6 surface → parity all.

**Зависимости.** B3/B4/B5/N4; `SID-06`/`SAF-07` для полного close; `protocol-contract` phase 3; лицензии `DECISIONS.md §5`.

**Тесты.**
- `harness/tests/test_desktop_bridge_protocol.py::test_electron_tauri_parity`
- `::test_contract_rules_parity`
- `harness-app/tests/bridge-parity.test.ts`
- `src-tauri/tests/parity.rs`
- `::test_close_saves_checkpoint`
- Electron close smoke; Tauri close integration; `test_license_notice.py` (expand).
- `test_tauri_renderer_surface_parity` (N6).

**Gate.** Electron и Tauri проходят один contract-test на одном corpus; закрытие обоих сохраняет checkpoint (foundation); license/NOTICE на месте; renderer-surface совпадает; два валидатора не расходятся; `app.info` без cli, DTO без stderr.

**Rollback.** Contract version bump; parity corpus/CI нельзя отключать в release (только dev skip с явным логом); close-handler можно отключить dev-флагом `HARNESS_SKIP_CLOSE_CHECKPOINT=1` с предупреждением, но release gate требует включённым; license-файлы additive (revert не должен возвращать релиз без них).

**Residual risk.** Drift двух языков; платформенные различия (WebKitGTK/Chromium); неподписанные сборки; Tauri core API до N6; close-checkpoint не гарантирует при SIGKILL; phase 5 lifecycle не входит в B7.

---

## 4. Новые gaps N1–N7

### 4.N1. Четыре несовпадающих списка секретов

**Факты.** `safety.py:26-28`, `tools.py:28,180-189`, `patch.py:22,31`, `guard.rs:10-17`, `dontdo/guards/harness_tools.py:25,45` расходятся; `read("id_ed25519")`, `read("credentials.json")`, `patch("id_rsa")`, `write("secrets.yaml")` возможны.

**Точный fix.**
1. `harness/src/harness/secret_paths.json` — единственная таблица (§1.1) + `version`/`sha256`.
2. `secret_paths.py` — загрузка, `is_secret_path`, `is_secret_read_denied`, `is_read_allowed`, `assert_write_path_allowed`; падает при неизвестной версии/полях.
3. Кодогенератор `scripts/gen_secret_paths.py` (Python stdlib, без сети) → `src/shared/secretPaths.generated.ts` + `src-tauri/src/secret_paths_generated.rs` с header `generated from ... version/hash`; `--check` в CI.
4. Заменить локальные константы в `safety.py`, `tools.py`, `patch.py`, `dontdo`, `guard.rs`, `guard.ts`, `is_excluded` (Electron/Tauri) на канонические.
5. `tools.read`/`patch`/`snapshot` используют один API; `read_allowlist` — только read.
6. Parity-тест: один corpus путей прогоняется Python/TS/Rust; расхождение — fail.

**Порядок.** JSON → Python → generator → TS/Rust → замена констант → parity.

**Зависимости.** B2; SAF-01/02 для snapshot/atomic closure.

**Тесты.**
- `harness/tests/test_secret_paths.py::test_secret_list_parity_py_ts_rs`
- `::test_matrix_all_layers`
- `::test_read_allowlist_only`
- `::test_unknown_secret_schema_rejected`
- `harness-app/tests/secret-paths.test.ts`
- Rust `secret_paths_parity`.

**Gate.** Один версионированный список/хеш во всех слоях; нет локальных `SECRET_NAMES`; `.env`/`id_ed25519`/`credentials.json`/`secrets.yaml`/`.pfx`/`authorized_keys` дают одинаковый deny; generator `--check` чистый.

**Rollback.** JSON/versioned; revert генерации и констант; старые списки не восстанавливать (это и есть дыра); generator можно оставить, но без `--check` не мержить.

**Residual risk.** Эвристика имён; новые форматы секретов; `read_allowlist` может открыть лишнее; содержимое файлов не проверяется.

---

### 4.N2. `LocalPort.write` может писать в `.git/` и CLI-конфиги

**Факты.** `tools.py:216-233` не проверяет `.git`/`harness.toml`; серверный `WorkspaceTools` защищает `.git`; локальный — нет; запись в `.git/config`, hooks, `harness.toml` — персистентность/эскалация.

**Точный fix.**
1. `secret_paths.py` добавить `is_vcs_or_config_path`: компонент `.git`; `.harness/` (tool-запись); exact `harness.toml`, `harness-notify.toml`, `desktop.toml`, `harness.env`, `harness-notify.env`.
2. `LocalPort.write`, `patch._safe_workspace_path`, `TurnCheckpointStore.save/undo` вызывают его до resolve/write; `.gitignore` **не** блокируется (нужен для `.harness/`), `.git/` — блокируется.
3. Snapshot исключает `.git`/`.harness`/config и пишет `excluded`; `.harness/cycles/<id>/` пишет только snapshot-модуль (не tool).
4. Отдельный grant `config_write` — только будущий main-issued, не UI v0.0.2; без него deny. `desktop.resources.set`/`execution.policy.set` не пишут project files.
5. Tauri/Electron `isExcluded`/`SECRET_NAMES` — тот же generated list; preview не staging `.git`.

**Порядок.** N1 → policy → LocalPort/patch → snapshot → GUI exclusion.

**Зависимости.** N1, B2.

**Тесты.**
- `harness/tests/test_secret_paths.py::test_vcs_and_config_write_denied`
- `::test_gitignore_allowed_but_git_dir_denied`
- `test_atomic_write.py::test_harness_toml_write_denied`
- Electron/Tauri `isExcluded` parity.

**Gate.** Без отдельного grant нельзя менять `.git`/CLI-конфиги; `.git` не попадает в snapshot/preview; `.gitignore` можно писать; обе оболочки одинаковы.

**Rollback.** Policy-файл versioned; при откате `.git` deny не снимать; grant-механизм можно не выпускать (deny остаётся).

**Residual risk.** `package.json` scripts/Makefile остаются доступны по дизайну; git hooks через другие пути; config write grant может стать обходом, если его выдаёт renderer — только main.

---

### 4.N3. Подтверждение мутаций только в renderer; часть мутаций без grant

**Факты.** `renderer/api/client.ts` проверяет `action.confirm`/`opts.confirmed` в renderer; `parity.command/create/versioned` уже содержат `--yes` в argv; `execution.policy.set`, `desktop.resources.set`, `task.steer`, `task.cancel`, `task.cancelTree`, `task.pause/unpause`, `sync.download` без grant; XSS может вызвать `invoke` напрямую.

**Точный fix.**
1. `bridge-contract.json`: `mutation:true` + `confirmation:"native"` для `parity.plain/command/create/versioned`, `execution.policy.set`, `desktop.resources.set`, `task.steer/cancel/cancelTree/pause/unpause`, `sync.download`, `server.worker/check` (для мутирующих `desktop.resources.set`/`execution.policy.set`/`server.*` запретить `folder:"optional"` fallback на `desktop.toml`); `task.run`/`sync.upload/apply/rollback` — существующий grant + `confirmation:"grant"`. (Clean-room Antigravity: карточки подтверждения рендерятся в изолированном UI-контейнере без сети и с проверкой реального клика.)
2. Main `ConfirmationBroker` (Electron/Tauri):
   - `confirm.request` RPC без payload, кроме `op/folderId/params`; main валидирует contract, вычисляет `paramsSha256`, открывает native dialog с локализованным описанием (без сырых секретов), при `Allow once` создаёт `{id, op, folderId, paramsSha256, expiresAt (2 мин), used:false}`.
   - `invoke`/`stream.start` принимают `confirmationId`; main проверяет и потребляет; несовпадение/повтор/TTL → `forbidden/confirmation_invalid`; spawn не выполняется.
   - `confirmed:true`/`--yes`/catalog `action.confirm` — UX-only, main игнорирует.
3. `parseRequest`: `confirmationId` — UUID, только для `mutation` ops; лишнее поле — `invalid_request`.
4. Renderer `client.ts`: для mutation сначала `confirm.request`, затем `invoke`; `opts.confirmed` удалить/пометить deprecated; `--yes` остаётся в argv, но не является доказательством.
5. Tests use injectable `ConfirmationBroker` (fake returns allow/deny) and direct `invoke` bypass attempts.

**Порядок.** Contract flags → broker → parse/invoke → renderer → tests.

**Зависимости.** B3 (folder/grant), B4 (no renderer secrets), B6 (permissions), B7 (parity).

**Тесты.**
- `harness-app/tests/bridge.test.ts::mutation_requires_main_side_confirmation`
- `::renderer_confirmed_flag_ignored`
- `::confirmation_token_bound_to_params`
- `::confirmation_one_shot`
- `::confirmation_wrong_folder_rejected`
- `test_desktop_bridge_protocol.py::test_direct_invoke_mutation_forbidden`
- Tauri parity.

**Gate.** Ни одна mutation-операция не выполняется без main-side native token/grant; renderer `confirmed`/`--yes` не обходят; direct `invoke("parity.command")` → `forbidden`; токен не переиспользуется.

**Rollback.** Broker можно заменить на «только grant» для multi-step, но не на renderer-bool; `confirmation_required` default deny. Revert contract flags возвращает дыру — не делать в release.

**Residual risk.** XSS может запросить карточку/спам диалогов; owner fatigue; UI spoofing вокруг native dialog; token живёт 2 мин в памяти; params hash не скрывает секреты из params (redaction).

---

### 4.N4. `stream.stop` — no-op, возвращает `true`

**Факты.** `bridge.ts:238` — `return this.streams.has(streamId)`; `bridge.rs:618-621` — то же; `runner.ts` не имеет handle для kill; `runner.rs` `kill_on_drop` не отменяет future.

**Точный fix.**
1. `main/runner.ts`: `runCli(..., limits & {onSpawn?: (child) => void})`; `invokeCli` принимает `AbortSignal`/`onSpawn`; registry в `LocalFolderBridge`/отдельном `StreamRegistry`:
   ```ts
   interface StreamHandle { streamId: string; op: string; stop(graceMs: number): Promise<"stopped"|"not_found">; }
   ```
   `stream.start` сохраняет handle; `stream.stop` вызывает `stop(2000)`: SIGTERM, ждать exit, SIGKILL, вернуть `{status}`; на POSIX `detached:true` + kill process group (`process.kill(-pgid)`), чтобы дочерние CLI-процессы тоже умерли (при `stop.deferred` от sidecar короткий таймер `2000 мс` отменяется с переходом на graceful-budget); после stop frames не эмитятся.
2. `shared/ipc.ts`: `stream.stop` response `{status:"stopped"|"not_found"}` (не bool); `StreamState` добавить `cancelled_local` или использовать `failed` с `cancelled_local` category; renderer не считает stop успехом, пока не пришёл state.
3. Tauri `bridge.rs` + `runner.rs`: `StreamEntry` с `tokio::process::Child`/`JoinHandle` под Mutex; `StreamStop` remove + kill process group (`process_group(0)` на POSIX вместо убийства только прямого PID в `runner.rs:132-136,184-224`) + `timeout` + `stderr_task.abort()`; `run_op` принимает `CancellationToken`; `runner.rs` `run_cli` возвращает handle/select.
4. Host `shutdown` (B7) останавливает все streams.

**Порядок.** registry → TS bridge/runner → Tauri → tests.

**Зависимости.** B5 (engine stop semantics), B7 (parity/close), SID-02 (sidecar stop) для полного sidecar.

**Тесты.**
- `harness/tests/test_desktop_bridge_protocol.py::test_stream_stop_kills_child`
- `::test_stream_stop_not_found`
- `harness-app/tests/stream-stop.test.ts`
- Rust `stream_stop_kills_child`
- E2E `cycle-stop` (позже).

**Gate.** `stream.stop` убивает child за N мс; после stop нет frames; `not_found` честный; оба host одинаковы; close использует тот же реестр.

**Rollback.** Registry additive; при откате `stream.stop` не возвращать no-op bool; UI не обещает stop, если handle нет.

**Residual risk.** SIGKILL оставляет temp-файлы/локи; внуки вне process group; Windows job objects; CLI может игнорировать SIGTERM.

---

### 4.N5. SSRF/DNS-rebinding и отсутствие network-gate

**Факты.** `tools.py:48-59` — `_public_http` резолвит, `urllib.request.urlopen` (`:68-76`) резолвит снова; redirects не перепроверяются; `safety.py:111` — web в `READ_ONLY_ACTIONS`; network-gate phase 1 отсутствует; `169.254.169.254` блокируется только на первом резолве. `skills_marketplace.py:100-125,234-262` (`skills.search` в `bridge-contract.json:824` и CLI `skills install`) разрешает любой `https://` и `http://127.0.0.1|localhost|::1` через голый `urlopen` без `network_gate`/DNS-pinning/проверки редиректов и пишет без `O_NOFOLLOW`/atomic в `~/.claude|codex|gemini|hermes/skills`. `skills_kb.py:362-382` (`SkillLoader._target`) не проверяет выход за `self.root`/symlink и отдаёт файл в `role:"system"` (`:564`).

**Точный fix.**
1. `harness/src/harness/network_gate.py`: `NetworkPolicy` (default deny; scope project/session/once; allowlist hosts/ports; `allow_private=false`), `NetworkGate.authorize(action, url)`; решение пишется в step/evidence; без grant/approval — `ToolError`.
2. `tools.py` + `skills_marketplace.py` + `skills_kb.py`:
   - `_public_http` → `resolve_checked(url)` возвращает `(host, port, selected_ip, family)`; проверяет **все** IP из `getaddrinfo`, запрещает private/loopback/link-local/reserved/multicast/unspecified, metadata `169.254.169.254`, IPv6 ULA/link-local;
   - `GuardedHTTPConnection`/`HTTPSConnection` подключается к `selected_ip`, передаёт `Host`/SNI, `check_hostname`; не повторяет DNS;
   - redirects: max 5, каждый `Location` проходит `resolve_checked` заново; cross-scheme только http(s); auth headers не переносятся на другой host;
   - `UrllibWebClient.fetch`/`search` и `skills_marketplace.py` (`skills.search`/`skills install`) направляются через `network_gate` + `GuardedHTTPConnection` (убрать автодоступ `skills.search` без gate; loopback запрещён без явного dev-разрешения), а запись `SKILL.md`/`skills-index.json` переводится на `atomic_write` + `O_NOFOLLOW` containment;
   - `SkillLoader._target` (`skills_kb.py:362-382`): добавить containment относительно `self.root` + `O_NOFOLLOW`, вывод оборачивать в `<untrusted_content>` вместо `role:"system"`;
   - `PlaywrightBrowser`: `context.route("**/*")` проверяет каждый request, abort private/redirect, задаётся `service_workers="block"`, отключаются WebRTC/`ws://` к приватным адресам, режутся межсайтовые куки/auth и опасные веб-разрешения; явно документируется невозможность полноценного IP-pinning в Chromium без локального egress-прокси (clean-room Antigravity).
3. `safety.py`: убрать `web_search`/`web_fetch` из `READ_ONLY_ACTIONS` для approval; network-gate — отдельное разрешение; `browser_open` — тоже.
4. `LocalPort.web_search/web_fetch/browser_*`: вызывают `network_gate.authorize` до драйвера; без gate tool не входит в allowlist роли (`read_only`/`ask`/`full`).
5. UI: карточка network permission (project/session/once), default deny; ошибка типизированная, не «сеть недоступна».

**Порядок.** policy → resolver/connection → clients/marketplace/skills_kb → Playwright route → safety allowlist → tests.

**Зависимости.** B1, SAF-05; `FUNCTIONAL.md §6.2`.

**Тесты.**
- `harness/tests/test_network_gate.py::test_default_deny`
- `::test_redirect_to_loopback_blocked`
- `::test_dns_rebinding_blocked`
- `::test_metadata_endpoint_blocked`
- `::test_private_ipv6_blocked`
- `::test_web_fetch_requires_grant`
- `::test_read_only_has_no_network_without_gate`
- `::test_skills_marketplace_ssrf_blocked`
- `::test_skills_kb_traversal_and_symlink_blocked`
- browser route test (Playwright optional).

**Gate.** private/loopback/link-local/metadata не достигаются ни на одном hop (включая `skills_marketplace`); сеть требует явного разрешения; redirect/rebinding не обходят; `read_only` не ходит в сеть без gate; `SkillLoader` не выходит за `self.root`.

**Rollback.** `network_gate` feature flag; при выключенном gate сетевые tools **не** в allowlist (default deny), а не «разрешены». Revert не возвращает `_public_http`-only.

**Residual risk.** Разрешённый egress может эксфильтровать данные в URL; DLP нет; DNS/DoH/прокси; redirect с credentials; без локального egress-прокси браузерный стек Chromium не даёт полноценного IP-pinning при DNS-rebinding (смягчается `service_workers="block"` и отключением WebRTC/`ws://`).

---

### 4.N6. Tauri отдаёт renderer глобальный `__TAURI__` сверх preload

**Факты.** `tauri.conf.json` — `withGlobalTauri:true`; capabilities `core:default`, `dialog:default`; Electron preload — только `rpc`/`onEvent`; `renderer/main.tsx:15-35` строит адаптер из `window.__TAURI__`.

**Точный fix.**
1. `tauri.conf.json`: `withGlobalTauri:false`; CSP (`script-src 'self'; connect-src 'none'`; renderer не ходит в сеть).
2. `capabilities/default.json`: только `core:default` + `dialog:allow-open` (не `dialog:default`); окно `main`; никаких `event:*`, `path:*`, `fs:*`, `process:*`, `shell:*`.
3. `src-tauri/src/lib.rs` + `renderer/main.tsx`: заменить `window.__TAURI__` на узкий `init-bridge` (`initialization_script`), открывающий только `window.harnessDesktop = { rpc, onEvent }` (без зависимости `@tauri-apps/api` в `package.json`); `__TAURI__` отсутствует.
4. Tauri `harness_rpc(window: WebviewWindow, request)`: проверить `window.label()=="main"` и URL (tauri origin) + `on_navigation` (`userActivation`); иначе `forbidden`. Electron `ipcMain.handle`: `event.senderFrame.url` — только точный `dist/renderer/index.html`, `event.sender.id` main window; `will-navigate` (вне `dist/renderer/index.html`) / `will-attach-webview` — deny.
5. Parity test: `Object.keys(window).includes("__TAURI__") === false`; `harnessDesktop` поверхность ровно 2 метода (`["onEvent", "rpc"]`); capabilities snapshot.

**Порядок.** config/capabilities → init-bridge/renderer → host validation → parity test.

**Зависимости.** B7 (parity); Tauri build.

**Тесты.**
- `harness/tests/test_desktop_bridge_protocol.py::test_tauri_renderer_surface_parity`
- `harness-app/tests/tauri-surface-parity.test.ts` (jsdom)
- Tauri integration `no_global_tauri_and_only_harness_rpc`
- manual WebKitGTK smoke.

**Gate.** Renderer surface одинаков в Electron/Tauri; `__TAURI__` отсутствует; лишние capabilities удалены; IPC sender проверен; CSP не ослаблен.

**Rollback.** `withGlobalTauri` не возвращать; при откате Tauri может не работать — лучше отключить Tauri-сборку, чем открыть global API. Узкий `init-bridge` сохраняется без `__TAURI__`.

**Residual risk.** Tauri core API через другие plugin; platform differences; devtools; renderer XSS всё ещё доверенен для разрешённых ops.

---

### 4.N7. `TurnCheckpointStore`: доверие manifest и незадействованность в цикле

**Факты.** `patch.py:183-202` — `undo` берёт `checkpoint_id`/`blob` из manifest без basename/containment; `/undo` (`tui/chat_repl.py:417-421`); store не подключён к `AgentLoop`; `save` падает на секрете.

**Точный fix.**
1. `patch.py`:
   - `_CHECKPOINT_ID_RE = r"^turn-\d{4,}-\d{1,20}$"`; `checkpoint_id` только regex, не путь; `manifest.id` должен совпадать с именем каталога.
   - `blob` — только basename `^blob_\d+\.dat$`; `(root/target_id/blob).resolve()` containment в `root/target_id`; `lstat` no symlink.
   - `item["path"]` — `_safe_workspace_path` + relative; manifest schema/лишние поля; `list_checkpoints` skip malformed.
   - `save`/`undo` — `atomic_write_bytes/text`; `save` на секрете → `excluded`/`complete:false`, не exception; `undo` восстанавливает только валидные пути.
2. `TurnCheckpointStore` — legacy TUI; в `AgentLoop` подключается канонический `snapshot.py` (SAF-01) + `Session.write_checkpoint`; не два владельца checkpoint.
3. `tui/chat_repl.py` `/undo` передаёт id после regex; ошибки типизированы; не принимает путь.
4. Tests: traversal `../`, absolute `/etc/passwd`, blob `../../`, symlink checkpoint dir, manifest id mismatch, secret path excluded.

**Порядок.** regex/containment → atomic → save exclusion → wiring snapshot → tests.

**Зависимости.** N1/B2, SAF-01/02/03; `FUNCTIONAL.md §5`.

**Тесты.**
- `harness/tests/test_rollback_path_traversal_rejected.py::test_rollback_path_traversal_rejected`
- `::test_blob_must_be_basename`
- `::test_manifest_id_mismatch_rejected`
- `::test_symlink_checkpoint_rejected`
- `::test_secret_path_excluded_not_fatal`
- `harness/tests/test_snapshot_wired_to_loop.py::test_snapshot_wired_to_loop`.

**Gate.** Ни один путь вне `state_dir` не читается/пишется; blob/id/manifest валидируются; undo atomic; snapshot подключён к циклу; секрет не валит snapshot.

**Rollback.** Store можно оставить TUI-only (не подключать к loop), но containment обязателен; revert не должен возвращать доверие manifest.

**Residual risk.** Локальный злоумышленник с доступом к `state_dir` (0600); manifest tamper внутри root; snapshot secrets heuristic; legacy store миграция.

---

## 5. Сквозной план

### 5.1. Карта файлов (новые/изменяемые)

| Путь | Тип | Пункты |
|---|---|---|
| `harness/src/harness/secret_paths.json` / `secret_paths.py` | new | N1, B2, N2 |
| `harness/src/harness/atomic_write.py` | new | B2 |
| `harness/src/harness/snapshot.py` | new | B2, N7, SAF-01 |
| `harness/src/harness/cancel.py` | new | B5 |
| `harness/src/harness/network_gate.py` | new | N5 |
| `harness/src/harness/permissions.py` | new | B6 |
| `harness/src/harness/desktop_contract.py` | new | B7 |
| `harness/src/harness/{safety,loop,tools,patch,children,handoff,cli,hooks,skills_marketplace,skills_kb,memory_runtime,skills,sync_transport}.py` | edit | B1–B6, N5 |
| `harness/src/harness/{offline_worker,server_runtime,server_children}.py` | edit | B1, B5 |
| `dontdo/guards/harness_tools.py` | edit | N1, B2 |
| `harness-app/src/shared/{ipc,contract}.ts`, `bridge-contract.json`, `contract-rules.json` | edit/new | B3, B4, B6, B7, N3 |
| `harness-app/src/shared/secretPaths.generated.ts` | generated | N1 |
| `harness-app/src/main/{bridge,runner,index}.ts`, `redact.ts`, `confirm.ts` | edit/new | B3, B4, B7, N3, N4 |
| `harness-app/src/preload/index.ts` | edit | B4, N3 |
| `harness-app/src/renderer/{studio,workspace,main}.tsx`, `studio/types.ts`, `core/LeftDock.tsx`, `studio/review.ts`, `api/client.ts`, `shell/Composer.tsx`, `settings/ModelsPolicySection.tsx` | edit | B4, B6, N3 |
| `harness-app/src-tauri/src/{bridge,ipc,runner,guard,lib,contract}.rs`, `secret_paths_generated.rs` | edit/generated | B3, B4, B7, N1, N6 |
| `harness-app/src-tauri/{tauri.conf.json,capabilities/default.json,Cargo.toml}` | edit | B7, N6 |
| `harness-app/LICENSE`, `harness-app/NOTICE`, `backend/LICENSE` | new | B7 |
| `scripts/gen_secret_paths.py` | new | N1 |
| `harness-app/tests/fixtures/bridge-cases.json`, `bridge-parity.test.ts`, `stream-stop.test.ts`, `ipc-contract.test.ts` | new/edit | B3-B7, N3, N4 |
| `harness/tests/{test_permissions_matrix,test_atomic_write,test_secret_paths,test_stop_interrupt,test_stop_no_child_leak,test_max_children_per_batch,test_network_gate,test_rollback_path_traversal_rejected}.py` | new | B1-B7, N1-N7 |

### 5.2. Contract/schema versions

- `bridge-contract.json`: `version: 2`; добавляются `folder`, `mutation`, `confirmation`, `permission`, `cycle.*` (phase 3). Старый `version:1` не принимается новыми host; оба host в одном релизе.
- `secret_paths.json`: `version: 1`, `sha256`; генератор пишет header; несовпадение → fail.
- checkpoint: `CHECKPOINT_VERSION` остаётся 2 до `stage`/phase 6; новые поля `aborted/effect` additive; v3 — только stage, `test_server_children_recovery.py` обновить (v3 принимается, v9 отклоняется).
- snapshot: `.harness/cycles/<id>/schema.json` с версией; старые циклы без миграции не читаются.

### 5.3. Test manifest delta

Добавить/уточнить в `PLAN.md §Test manifest` (все `NOT RUN`):

| Пункт | Канонический тест |
|---|---|
| B1 | `test_permissions_matrix.py::{test_unknown_mode_fails_closed,test_never_cannot_bypass_hard_floor,test_run_requires_explicit_mode,test_server_runtime_requires_explicit_mode,test_confirm_absent_denies_ask,test_pre_tool_use_revalidates_hard_floor,test_hook_failure_fails_closed,test_intake_and_local_run_require_explicit_mode}` |
| B2 | `test_atomic_write.py::{test_secret_path_write_denied,test_patch_atomic_write,test_env_not_in_snapshot,test_write_id_ed25519_denied,test_read_credentials_json_denied,test_symlink_hardlink_traversal_denied,test_hardlink_secret_read_and_snapshot_denied}`; `test_cycle_snapshot.py::test_snapshot_excludes_and_marks_incomplete` |
| B3 | `test_desktop_bridge_protocol.py::{test_granted_op_requires_folder,test_workspace_op_requires_folder,test_cycle_start_requires_grant,test_cycle_stop_wrong_folder}`; `bridge.test.ts::{granted_op_without_folder_is_forbidden,contract_error_preserves_category_and_code,code_search_workspace_placeholder}` |
| B4 | `bridge.test.ts::app_info_has_no_cli_path`; `ipc-contract.test.ts::{invoke_result_has_no_stderr,state_event_has_no_stderr,auth_set_from_renderer_rejected}`; `test_owner_password_never_from_renderer` |
| B5 | `test_stop_interrupt.py::{test_stop_does_not_leave_child_running,test_aborted_is_not_passed,test_max_children_per_batch,test_stop_before_execute_skips_tool,test_graceful_stop_has_aborted_false,test_interrupt_unknown_effect}`; `test_stop_no_child_leak.py`; `test_handoff.py::test_aborted_effect_fields_and_waiting_user_non_terminal` |
| B6 | `protocol-contract.test.ts::permission_mode_enum`; `test_permissions_matrix.py::{test_ui_mode_mapping,test_read_only_cannot_write_or_spawn,test_resume_task_preserves_role_and_mode,test_memory_and_skills_escaped_in_untrusted_content}`; UI selector test |
| B7 | `test_desktop_bridge_protocol.py::{test_electron_tauri_parity,test_contract_rules_parity}`; `bridge-parity.test.ts`; `src-tauri/tests/parity.rs`; close test; `test_license_notice.py` |
| N1 | `test_secret_paths.py::{test_secret_list_parity_py_ts_rs,test_matrix_all_layers,test_read_allowlist_only,test_unknown_secret_schema_rejected}` |
| N2 | `test_secret_paths.py::{test_vcs_and_config_write_denied,test_gitignore_allowed_but_git_dir_denied}`; `test_atomic_write.py::test_harness_toml_write_denied` |
| N3 | `bridge.test.ts::{mutation_requires_main_side_confirmation,renderer_confirmed_flag_ignored,confirmation_token_bound_to_params,confirmation_one_shot,confirmation_wrong_folder_rejected}`; `test_direct_invoke_mutation_forbidden` |
| N4 | `test_desktop_bridge_protocol.py::{test_stream_stop_kills_child,test_stream_stop_not_found}`; `stream-stop.test.ts`; Rust integration |
| N5 | `test_network_gate.py::{test_default_deny,test_redirect_to_loopback_blocked,test_dns_rebinding_blocked,test_metadata_endpoint_blocked,test_private_ipv6_blocked,test_web_fetch_requires_grant,test_read_only_has_no_network_without_gate,test_skills_marketplace_ssrf_blocked,test_skills_kb_traversal_and_symlink_blocked}` |
| N6 | `test_desktop_bridge_protocol.py::test_tauri_renderer_surface_parity`; renderer-surface test; Tauri integration |
| N7 | `test_rollback_path_traversal_rejected.py::{test_rollback_path_traversal_rejected,test_blob_must_be_basename,test_manifest_id_mismatch_rejected,test_symlink_checkpoint_rejected,test_secret_path_excluded_not_fatal}`; `test_snapshot_wired_to_loop.py` |

### 5.4. Gate runbook (design; не запускать сейчас)

1. **Unit/contract:** `pytest harness/tests/...` по списку; `pnpm vitest` для bridge/ipc/ui; `cargo test` для Tauri; `scripts/gen_secret_paths.py --check`.
2. **Negative:** повторять обходы: `run` без mode, unknown mode, `.env`/`id_ed25519` write, grant без folder, `auth.set`, `stream.stop` no-op, redirect loopback, manifest traversal, Tauri `__TAURI__`, renderer `confirmed`.
3. **Integration:** temp-workspace end-to-end: snapshot → write → crash/kill -9 → rollback; close Electron/Tauri; parity corpus.
4. **Evidence:** commit, env, command, exit, passed/failed/skipped, log; no secrets; приложить к `SECURITY-BLOCKERS.md §4`.
5. **Live-write gate:** только после B1–B7 + N1/N2/N4 + snapshot/atomic/rollback/network-gate phase 1; feature flag `cycles=real` остаётся off до ручного включения.

### 5.5. Rollback playbook

- Каждый пункт — отдельный commit/PR; merge order по волнам; contract version bump вместе с host/renderer.
- Security fix не имеет runtime-«off» в release: откат = revert commit + предыдущий тег, не включение старого поведения. Dev-only флаги (`unsafe_auto`, `stop_interrupt`, `network_gate`, `permission_enum`) могут отключать новую функциональность, но **не** hard floor/secret deny/atomic в release.
- Snapshot/`.harness` схема версионируется; старые циклы не читаются без миграции; rollback не удаляет пользовательские файлы.
- Close-handler: dev-флаг `HARNESS_SKIP_CLOSE_CHECKPOINT=1` только с предупреждением; release gate требует включённым; иначе Tauri-сборка отключается.
- License: additive; revert не должен выпускать релиз без LICENSE/NOTICE.
- После rollback — повторить gate; статус снова `OPEN`, не `partial security`.

### 5.6. Residual risk register

| Риск | Где | Мера | Остаток |
|---|---|---|---|
| Prompt injection / намерение модели | все | approval/allowlist, read-only | не устраняется; `full` пишет |
| Эвристики danger/secret/redaction | B1/B2/B4/N1 | шаблоны, canonical list | неизвестные форматы/содержимое |
| Symlink/hardlink TOCTOU | B2/N7 | пошаговый `dir_fd` (`O_NOFOLLOW`), `st_nlink == 1`, `st_dev` | гонки внутри неизолированного дерева |
| Renderer XSS | B4/N3/N6 | минимум DTO, native confirm | разрешённые ops остаются |
| Owner fatigue | N3 | diff/effect preview, один вопрос | клик без просмотра |
| Host parity drift | B7/N6 | corpus, CI | язык/платформа |
| Unsigned builds | B7 | release checklist | подпись вне scope |
| Server mode trust boundary | B1/B2 | opt-in, отдельный контур | phase 6 |
| stdout/stderr data | B4 | redaction, typed errors | полный DLP нет |
| Local attacker state dir | N7 | 0600, containment | доступ владельца/рута |
| Network egress | N5 | default deny, hop-check, Playwright `service_workers="block"` | без egress-прокси Chromium не делает IP-pinning; разрешённая эксфильтрация |
| Sync syscall/child | B5/N4 | CancelToken, kill `-pgid` | C-extension/внуки |
| Snapshot incompleteness | B2/N7 | `excluded/complete:false` | секрет в произвольном файле |
| Windows path semantics | B2/N1 | `NFKC`, casefold/trailing dots, запрет `:` (ADS) | короткие 8.3-имена на Windows |
| License gaps | B7 | LICENSE/NOTICE, quarantine | 38 roles rights |

### 5.7. Owner requirements preservation

Дизайн **не** ослабляет и не переставляет решения владельца:

- **v0.0.2, не v2.** `ask_user`, `stage`, `stop(interrupt)`, глобальный `Стоп`, арбитр, идеи, серверный режим остаются в v0.0.2; B5 gate берёт phase-2 минимум, полный interrupt — поздняя фаза 6; B7 close — foundation, lifecycle — phase 5.
- **Живая папка.** Работа в открытой папке, не в подменной копии; per-folder `--config` (`bridge.ts:97-107`); snapshot в `.harness/cycles/<id>/`, checkpoint — `Session.write_checkpoint` (`session.py:92`), второго `checkpoint.json` нет.
- **Один цикл на проект.** `CycleRegistry`/grant; разные папки — параллельно; B3 не разрешает grant-операцию без folder.
- **Start/цель/срок.** Без `Start` ничего не запускается; цель, скилл-рецепт, срок/«до стопа»; `ask_user`-вопрос о лимите — только поздняя фаза; B1/B6 не добавляют автоматический запуск.
- **Graceful stop раньше interrupt.** Ранний `Стоп` не прерывает текущий tool; B5 добавляет честные `aborted`/`effect`, не выдаёт `aborted:true` за успех; `stop.deferred` — не успех.
- **Права.** `read_only|ask|full` enum; mapping `careful/ultra`; `never` недостижим; `full` только явно; выход за папку/удаление/сеть/установка/платёж — отдельное разрешение; промпт/скилл не повышают права; `.env`/ключи не пишутся.
- **Снимок/откат.** Снимок до первой правки; исключения видны; `complete:false`; base/result hash; 3-way; созданные/удалённые файлы; свежая правка владельца не затирается; импортированные патчи не получают прав.
- **Ревью.** Отдельная подсессия/контекст; ревьюер не пишет; два разногласия → арбитр (поздняя фаза); до арбитра — пауза/отчёт, не выдуманный вердикт.
- **Закрытие.** Полное закрытие = stop → checkpoint → exit; `paused` ≠ `recovered after crash`; kill -9 — предупреждение; свёрнутое окно не останавливает цикл; B7 gate — foundation.
- **Бюджет/сеть.** По умолчанию unlimited; провайдерские лимиты; сеть — отдельное разрешение (N5), не `READ_ONLY_ACTIONS`; сервер — opt-in, не по умолчанию.
- **Роли/субагенты.** `roles/local/*.md`; registry во всех call sites; `max_turns`→`Limits.steps`; `background` — очередь до `wait_children`; критики read-only, `can_ask_user:false`; implementer foreground; model precedence; English default.
- **Клиент.** Renderer не запускает процесс и не строит argv/env; единственный spawn — main; preload только `rpc`/`onEvent`; B4/N6 сохраняют эту границу; серверные роли — quarantine/reference; hoplite — clean-room.
- **Статусы/лицензии.** `NOT RUN` не «готово»; `harness` MIT+NOTICE; `harness-app`/`backend` AGPL + LICENSE; `Cargo.toml` license; 38 ролей не перелицензировать; `roles/local` писать заново.
- **Секреты.** Никаких обещаний «секреты не читаются»; redaction — страховка; B4 убирает CLI path/stderr/password из renderer, но не делает XSS безопасным.

### 5.8. Что дизайн сознательно не делает

- Не добавляет `ask_user`/`stage`/`stop(interrupt)`/global stop/arbiter/ideas/server mode в ранние фазы; не отправляет их в v2.
- Не вводит второй checkpoint, вторую рабочую копию, второй layout.
- Не разрешает renderer argv/env/путь/password; не расширяет preload.
- Не заменяет JEV/hooks/approval одним «умным» промптом.
- Не обещает, что эвристики secret/danger/redaction полны.
- Не объявляет ни один пункт `CLOSED` без коммита и лога; не открывает live-write gate этим документом.
