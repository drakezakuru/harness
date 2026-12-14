# Ревью 97 принятых пунктов для `0.1.4.1`: что реально не стоит брать, что слить, что отложить

Проверено против текущего кода `v0.1.4.0.7` (`0.1.11`, ветка `v0.1.4.0-work`), `harness/pyproject.toml` (`dependencies = []`), `dontdo/ЗАПРЕТЫ.md` и уже реализованных фич `0.1.4.0.1`–`0.1.4.0.7`.

Главная проблема сырого списка из **97** пунктов — не столько единичные ошибки, сколько **перекрытия по 3–6 пунктов в одну подсистему** (`loop`, `rewind`, `plugins`, `cron`, `memory`, `acceptance`), **противоречащие друг другу контракты** и **вещи, которые уже написаны или ломают лёгкое zero-dep OSS-ядро**.

---

## 1. Выкинуть (`reject`) — уже есть, конфликтует или откровенно лишнее (~14 пунктов)

| ID | Причина отказа (по фактам кода и архитектуры) |
|---|---|
| `H08-S05-03` | **Уже реализовано** в `harness/src/harness/loop.py` (`self._no_progress >= self.limits.no_progress_steps`, строки 2331 и 3397, `PAUSE_NO_PROGRESS`). |
| `H08-S03-03` | **Уже реализовано** почти везде: `start_new_session=True` + `os.killpg(..., signal.SIGKILL)` уже есть в `execution.py`, `execution_base.py`, `verification.py`, `check_presets.py`, `mcp_stdio.py`, `distributed/process.py` (если нужно — максимум проверить `port.py` за 5 строк, не отдельным пунктом). |
| `H08-S07-01` | **Ломает только что принятый `S138-06` (`web_auth.py`, 1773 строки)** и конфликтует с `B8` (`dontdo/ЗАПРЕТЫ.md`): вместо `HttpOnly` подписанной cookie предлагается хранить токен на клиенте (риск XSS/`localStorage`), при том что `Origin`/`Host` fence в `web_auth.py` уже блокирует cross-port запросы. |
| `H08-S04-02` | **Платный шум**: периодические фоновые LLM-вызовы `cache_warming_interval_s` ради прогрева KV-кэша сжигают квоту/RPM провайдера во время ожидания; к тому же `UX-only` (`FSL`). |
| `H08-S04-01` | **Хрупкая экзотика**: перехват GPG `pinentry` / SSH passphrase в модалки Electron — небезопасная работа с сырыми passphrase в JS-мосте и частые поломки TTY/OS agent-сокетов. |
| `H08-S04-05` | **Тяжёлая нативная C-зависимость**: `harness/pyproject.toml` принципиально имеет `dependencies = []` (чистый stdlib wheel). Тащить `tree-sitter` ради подсветки синтаксиса в `write`/`edit` лишнее — для Python хватает stdlib `ast.parse`, а остальное и так проверяют проектные тесты. |
| `H08-S09-04` | **Та же проблема `tree-sitter-bash`**: ломает zero-dependency OSS-пакет. Если усиливать разбор shell в `safety.py`, делать на базе Python stdlib (`shlex` / рекурсивный парсер подкоманд) без C-бинарников; иначе — в `reject`/`optional`. |
| `H08-S06-03` | **Преждевременная сложность**: `hibernation_idle_secs` нужен многопользовательскому облаку с сотнями idle-вкладок, а не локальному Electron + CLI (`0` отдачи при риске рассинхрона кэшей). |
| `H08-S06-07` | **Размножение транспортных режимов**: reverse SSH `-R` локальный провайдер-брокер дублирует/усложняет уже вынесенный `sqwidix-remote`; лучше просто использовать ключи `0600` и обычный туннель при необходимости. |
| `H08-S07-06` *(часть про Design Mode)* | **UI-bloat в Electron**: встроенный DOM-инспектор с кликом по элементам и кроп-скриншотами дублирует `browser`-субагента и утяжеляет `harness-app/`. *(Оставить можно только кнопку «Цитировать в ввод», если вообще нужно в `0.1.4.1`.)* |
| `H08-S09-06` *(часть про non-streaming retry)* | **Риск скрытого двойного биллинга (`B29` / `nightly.yml`):** автоматический повтор запроса в non-streaming при пустом/оборванном SSE опасно близко подходит к неявному retry на сбой (`test_http_502_becomes_model_error_without_an_implicit_retry`). В `tools` оставить стоит только диагностику битого JSON аргументов (`archive_read` уже дублируется компакцией). |
| `H08-S10-01` *(часть про авто `git stash`)* | **Тихая мутация дерева пользователя**: автоматический `git stash` перед опасными командами ломает dirty index и сбивает пользователя (Sqwidix уже использует явные снапшоты). Привязка грантов к точной нормализованной команде — ок, `git stash` — убрать. |
| `H08-S08-01` | **Хрупкий форматтер для LLM**: жёсткое требование строковых маркеров `FILES_REVIEWED:/CHECKS:/CODE:` ломает свободные ревью-задачи; достаточно структурированного ревью + check diff, без текстовой бюрократии. |
| `H08-S10-07` | **Фоновый демон памяти**: отдельный фоновый `maintainer`-проход + `memory validate` по каталогу заметок — классический «мусор из конкурентов» поверх уже имеющихся `memory.py` и `project_memory.py`. |

---

## 2. Жёстко слить / устранить противоречия (иначе сделаете 3–6 версий одного и того же)

1. **Прямое противоречие в `sqwidix cron` (`H08-S01-02` vs `H08-S09-07`)**:
   - `H08-S01-02` просит: **`exit 0` + пустой stdout → пропустить тик**;
   - `H08-S09-07` просит: **`exit 0` → запустить тик, `exit 1` → пропустить тик**.
   - **Решение:** выбросить `H08-S01-02` (нестандартный POSIX-контракт), оставить **`H08-S09-07`** (`0` = запуск, `1` = тихий пропуск без расхода шагов/секунд A20, `2+`/таймаут = алерт + retry при `ETXTBSY`).

2. **Шесть пересекающихся `loop` / `repeat-guard` пунктов (`S03-04`, `S05-03`, `S06-10`, `S06-12`, `S08-07`, `S10-08`)**:
   - `S05-03` уже в коде (`_no_progress`), `S03-04` + `S06-12` + `S08-07` + `S10-08` делают похожие детекторы повторов, а `S06-10` — отдельный circuit-breaker для `goal`.
   - **Решение:** объединить в **1 единый модуль/правило** (`H08-S06-12 + H08-S10-08`: детектор повторов по `shown`/`returned` с периодами `1..10`, сброс при реальной мутации дерева `note_tree_moved`, и `H08-S06-10` backoff по секундам/шагам только для автономного `goal`). **`H08-S03-04`, `H08-S05-03`, `H08-S08-07` — отбросить как дубли.**

3. **Четыре пересекающихся `rewind` / `checkpoints` пункта (`S01-07`, `S03-10`, `S04-13`, `S10-10`)**:
   - В `0.1.4.0.2` (`S133-13`) цикл намеренно упростили. Тащить обратно per-hunk `reconcile` + LLM `"Summarize side-quest"` (`S04-13`) и закладки `/resume save` + fork (`S01-07` + `S03-10`) и CoW `GIT_INDEX_FILE` (`S10-10`) в один релиз — переусложнение `rewind.py`.
   - **Решение:** слить `H08-S01-07` + `H08-S03-10` (единый `/rewind` `Esc Esc` с 3 режимами отката: диалог+файлы / диалог / файлы + fork) и при желании `H08-S10-10` (временный `GIT_INDEX_FILE` в `snapshot.py`). **`H08-S04-13` (per-hunk reconcile + LLM summary side-quest) — в `reject` или `0.1.4.2`.**

4. **Шесть пересекающихся `plugins` пунктов (`S01-05`, `S02-02`, `S07-04`, `S07-05`, `S10-03`, `S10-12`, `S10-15`)**:
   - **В `H08-S10-12` хвост про `Origin/Host` в `sqwidix web` УЖЕ реализован в `web_auth.py`**, а canonical `package-digest` пересекается с `S02-02` (`secret_grant_revision`) и `S10-15` (гранты доверия вне хешируемого каталога).
   - **Решение:** слить `H08-S02-02 + H08-S10-12 (только package-digest) + H08-S10-15` в один чистый контракт целостности и грантов; оставить `H08-S01-05` (update-diff consent) и `H08-S10-03` (пре-инсталляционный сканер unicode/injection/secrets); **`H08-S07-05` (MCP Ledger с маркер-блоками)** лучше вынести отдельно или в `0.1.4.2`.

5. **`PromptPrefixPin` + микро-компакция (`S03-01`, `S03-02`, `S06-06`)**:
   - Осторожно с `H08-S03-02` (`ClosedWindow` сворачивает старые `read`): если делать его на каждом ходе, он **ломает KV-префикс кэш провайдера** (и напрямую конфликтует с `H08-S03-01` и `H08-S06-06`)!
   - **Решение:** `H08-S03-02` запускать **строго внутри окна `polling` компакции `H08-S03-01`**, никогда вне его.

6. **Два пересекающихся `network_gate` / `safety` пункта (`S04-12` уже частично в коде)**:
   - В `network_gate.py:39` уже есть `ip.ipv4_mapped` (`::ffff:`). Оставить только недостающую часть `H08-S04-12` (нормализация hex/octal/decimal IPv4 + pinning IP до HTTP-клиента + флаг high-entropy query).

---

## 3. Лучше перенести в `0.1.4.2` (полезно, но раздувает `0.1.4.1` сверх меры)

Даже без дублей ~70 пунктов в одном релизе — слишком большой ком (для сравнения: `0.1.4.0.1..0.1.4.0.7` делались по **1–10** пунктов). Что разумно переложить из `0.1.4.1` в `0.1.4.2` без потери качества:

1. **Блок памяти (`H08-S01-10`, `H08-S10-04`)** — `MEMORY.md` двусторонний sync + FTS5 + `/memory inbox` не критичен для безопасности/стабильности сейчас, но тащит миграции и рефакторинг `memory.py`/`project_memory.py`.
2. **Тяжёлая Linux-песочница сверх `bwrap` (`H08-S09-02` `privateLoopback` seccomp + `H08-S09-03` `bwrap --overlay` CoW + `H08-S04-06` transient systemd user scope)** — требует rootless/kernel-зависимого тестирования (и в `0.1.4.2` уже лежит `H08-S08-10` и `H08-S10-13`, им место **в одном sandbox-релизе `0.1.4.2`**!).
3. **Тяжёлый UI-декор и мульти-вкладки (`H08-S08-05` advisory file claims + block git, `H08-S08-06` checkpoint rail)** — в `0.1.4.2` проще сделать чистым UI-слоем после стабилизации `/rewind` в `0.1.4.1`.
4. **Дополнительная обвязка `AcceptanceBoard` (`H08-S08-03` post-review diff-impact, `H08-S07-07` evidenceRefs SHA-256)** — в `0.1.4.2` уже лежит `H08-S10-14` (`EvidenceSpan` + стагнация), логично объединить всю эволюцию `AcceptanceBoard` туда!
5. **`H08-S07-05` (MCP Ledger с маркер-блоками)** — если `sqwidix plugins` работает поверх JSON/TOML стора, текстовый ledger с маркер-блоками избыточен на старте `0.1.4.1`.

---

## 4. Итоговая выжимка: что точно стоит оставить в «сухом» ядре `0.1.4.1` (~35–40 сильных пунктов)

Если выкинуть дубли, уже существующее, C-зависимости и перенести тяжёлую память/`bwrap`/`rail` в `0.1.4.2`, в **`0.1.4.1` остаётся компактный, безопасный и сверхполезный релиз**:

1. **Безопасность, права и JEV (максимальный ROI)**:
   `H08-S01-04` (trust discovery), `H08-S01-06` (`ScoreAuthorization` + `prompt-user`), `H08-S01-09` (`explicitActions`), `H08-S02-01` (policy rails + `EnsembleSecurityAnalyzer`), `H08-S02-03` (`inherit_mcp_config`), `H08-S02-09` (`network=deny` scope lock), `H08-S03-08` (JEV XML/obfuscation hardening), `H08-S03-09` (`ProtectedController` floor), `H08-S04-12` (SSRF IP-pinning / hex IPv4), `H08-S04-14` (`secret-dump` hold `.env`/`.netrc`), `H08-S05-01` (`trust` parent/session + `--approve`/`--no-approve`), `H08-S05-02` (ANSI/bidi sanitize в `trust`/`plugins`), `H08-S06-01` (`destructive_command_refusal` Deny/Reflect), `H08-S06-08` (запись git-метаданных закрыта), `H08-S06-09` (только если сделать явной эвристикой секретов/длин без ложных срабатываний — иначе тоже skip!), `H08-S08-08` (хостовый риск MCP + `~/Documents`/`~/Desktop`), `H08-S09-08` (`RLIMIT_AS`/`RLIMIT_CPU` для локальных MCP), `H08-S10-05` (`realpath` escape guard + read-only `inspect`).
2. **Плагины и хуки**:
   `H08-S01-01` (`v1:` hook keys + `hooks doctor/disable`), `H08-S01-05` (update-diff consent), `H08-S02-02` + `H08-S10-12` (`package-digest` без повторного `Origin/Host`) + `H08-S10-15` (гранты вне хеша + `argv`/`sha256` лог), `H08-S02-06` (`HookRuntimeObserver`), `H08-S03-07` (`plugins inspect --deep` AST-подсказки), `H08-S04-03` (`Interrupt` + `PermissionResult` hooks), `H08-S06-11` (снимок хуков в private `<session>/guardrails/`), `H08-S07-04` (`argv`-only + 5s stalled check), `H08-S10-03` (pre-install scanner на injection/unicode/secrets).
3. **Надёжность движка, протокол, чекпоинты и crash-recovery**:
   `H08-S02-04` (`owner_started_at` `/proc/<pid>/stat` от PID reuse), `H08-S01-08` (`maybeCleanup` пустых worktree), `H08-S01-07` + `H08-S03-10` + `H08-S10-10` (единый `/rewind` + `GIT_INDEX_FILE` без `reconcile` bloat), `H08-S03-01` + `H08-S03-02` (polling микро-компакция + `ClosedWindow` строго внутри неё) + `H08-S06-06` (`PromptPrefixPin`), `H08-S03-05` (`full` vs `partial` sandbox report), `H08-S05-08` (`takeOverStdout` + append-only `context_edit`), `H08-S05-10` (`0600` откат + отказ на симлинках/бинарниках), `H08-S06-05` (статусы карточек строго от хоста, не от текста `BLOCKED:`), `H08-S06-10` + `H08-S06-12` + `H08-S10-08` (единый `RepeatGuard` + `goal` circuit-breaker), `H08-S07-03` (`-c core.fsmonitor=false -c core.quotePath=false`), `H08-S08-11` (`requested_model`/`model_fallback`/`effects_may_repeat`), `H08-S09-01` (`unknown_outcome` crash recovery + `st_dev`/`st_ino`), `H08-S10-11` (`session × activity × resumability` + `checked-seat-stop`).
4. **Cron, провайдеры, UX/чат (`sqwidix chat` + Electron)**:
   `H08-S09-07` + `H08-S08-09` + `H08-S10-06` + `H08-S10-09` (`0/1/2+` check-контракт, запрет `catch_up` при импорте, `executionId` lease-fencing, блок `git push`/`gh api`/publish в unattended cron), `H08-S05-04` (`env:VAR`/`!command`) + `H08-S08-12` (proxy-headers вне child env + check ключа), `H08-S09-05` (`start` buffering при failover + типизированные кулдауны), `H08-S01-11`+`H08-S04-16` (`/btw`), `H08-S02-05` (Escape stack в Electron), `H08-S02-07` (plan→build handover), `H08-S02-08` (suggestion chips), `H08-S04-17` (`[Pasted text #n]` + `Ctrl-S` steer), `H08-S05-06` (`shell-mismatch-hint`), `H08-S05-09` (скрытие пустых сессий + изоляция MCP секретов), `H08-S07-02` (ANSI/OSC санитайзер вывода), `H08-S08-02` (`120s/600s` stalled индикатор), `H08-S10-02` (`completion-gate`).
