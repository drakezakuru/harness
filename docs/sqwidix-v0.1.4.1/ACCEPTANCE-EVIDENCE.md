# Sqwidix v0.1.4.1 — матрица приёмки

**Статус:** все **50** пунктов из [decisions.json](./decisions.json) (10 зон, волны W1–W4, 3 слияния) реализованы и слиты в `v0.1.4.0-work`; гейт D1 зелёный на финальном SHA `e6ce3db` (внутренняя версия `0.1.12`).

## Зоны и пункты (50/50)

| Волна | Зона | Пункты | Что принято | Доказательство |
|---|---|---|---|---|
| W1 | `Z1A-PERM-JEV` | `H08-S01-06`, `H08-S01-09`, `H08-S02-01`, `H08-S03-08`, `H08-S03-09` (5) | `ScoreAuthorization` + `prompt-user`, `explicitActions`, композитные policy rails + `EnsembleSecurityAnalyzer`, XML-delimiters и нормализация обфускации в JEV, `ProtectedController` floor | `977f401`; `test_z1a_perm_jev.py` |
| W1 | `Z2A-PLUGINS` | `H08-S01-05`, `H08-S02-02`, `H08-S03-07`, `H08-S07-04`, `H08-S10-03`, `H08-S10-12`, `H08-S10-15` (7) | Слияние `plugin-integrity` (canonical `package-digest`, внешнее хранилище грантов, throwaway 40-char git SHA pin, audit `argv+sha256`, worktree symlink check), update-diff consent, `plugins inspect --deep` AST, argv-only + 5с stalled check, пре-инсталляционный сканер безопасности + fail-closed redaction env | `29e2f1c`; `test_z2a_plugins.py` |
| W1 | `Z3-CRON-LOCKS` | `H08-S02-04`, `H08-S08-09`, `H08-S09-07`, `H08-S10-06`, `H08-S10-09` (5) | `owner_started_at` (`/proc/<pid>/stat`) в `handoff.py` и `cron_store.py`, ограниченный `catch_up` (запрет при импорте/синхронизации/смене профиля), preflight `check` (`0`/`1`/`2+`/timeout + `ETXTBSY` retry), `executionId` lease-fencing + startup recovery + запрет запуска paused, отказ исходящих мутаций (`git push`, write `gh`, `publish`) + локальная ветка + `realpath`/`XDG_*` | `e27f726`; `test_z3_cron_locks.py` |
| W2 | `Z1B-SAFETY-GUARD` | `H08-S04-14`, `H08-S06-01`, `H08-S06-08`, `H08-S08-08`, `H08-S10-01`, `H08-S10-05` (6) | `_shell_secret_dumps.py` + `GitHold`, двухступенчатый `destructive_command_refusal` (Deny/Reflect), закрытие записи Git-метаданных (`config`/`hooks/`/worktree/hardlink), хостовая классификация риска MCP + `~/Documents`/`~/Desktop`, точная привязка грантов + `neverBlanket` (без авто-stash), `realpath` защита памяти + `inspect`/`mutate` | `cbaad5b`; `test_z1b_safety_guard.py` |
| W2 | `Z2B-HOOKS` | `H08-S01-01`, `H08-S02-06`, `H08-S04-03`, `H08-S06-11` (4) | Content-addressed ключи хуков `v1:...` + `sqwidix hooks doctor`/`disable --broken`, `HookRuntimeObserver`, чистая комната `Interrupt`/`PermissionResult`, приватный снимок `<session>/guardrails/` | `4be29e2`; `test_z2b_hooks.py` |
| W2 | `Z4A-LOOP-CACHE` | `H08-S03-01`, `H08-S03-02`, `H08-S06-06`, `H08-S06-10`, `H08-S06-12`, `H08-S10-08` (6) | Слияние `prefix-cache-compaction` (`polling` микро-компакция + `ClosedWindow` строго внутри polling + `PromptPrefixPin`), слияние `repeat-guard` (`shown`/`returned`, периоды `1..10`, churn-окно, `note_tree_moved`), `no_progress_circuit_breaker` для `goal` (A20 шаги/секунды) | `c24c018`; `test_z4a_loop_cache.py` |
| W3 | `Z1C-SANDBOX-NET` | `H08-S01-03`, `H08-S02-09`, `H08-S03-05`, `H08-S04-12` (4) | Самопроверка границ песочницы (`verify_sandbox_boundaries`), явный статус полноты `full`/`partial`/`none`, локальный скоупинг `network=deny`/`allowed_hosts`, SSRF-нормализация hex/octal/decimal IPv4 + IP pinning + per-origin approvals + high-entropy query | `86ae616`; `test_z1c_sandbox_net.py` |
| W3 | `Z1D-TRUST-MCP` | `H08-S01-04`, `H08-S02-03`, `H08-S05-01`, `H08-S05-02`, `H08-S09-08` (5) | Trust discovery до подтверждения, `TrustScope` (`folder`/`parent`/`session`) + `--approve`/`--no-approve`, `terminal_sanitize.py` (ANSI/control/bidi), `inherit_mcp_config` + preflight инструментов до спавна, `RLIMIT_AS`/`RLIMIT_CPU` для локальных MCP + чистая комната `SecretManager` | `1587abd`; `test_z1d_trust_mcp.py` |
| W3 | `Z4B-PROTO-RECOVERY` | `H08-S05-08`, `H08-S05-10`, `H08-S06-05`, `H08-S07-03`, `H08-S08-11`, `H08-S09-01` (6) | `takeOverStdout` + append-only `context_edit`, fail-closed квитанции/снимки (`0600`, `refuse, never downgrade`), хостовые статусы `summary_cards.py`, `-c core.fsmonitor=false -c core.quotePath=false`, `requested_model`/`model_fallback`/`workspace_status`/`effects_may_repeat`, Crash Recovery с `file_evidence` (`st_dev`/`st_ino`) и `unknown_outcome` | `89c1942`; `test_z4b_proto_recovery.py` |
| W4 | `Z4C-TOOLS-SUBAGENTS` | `H08-S06-04`, `H08-S10-11` (2) | `auto_background_timeout_ms` (A20, исключая `wait_children`), трёх-осевая таксономия живости воркеров (`session` × `activity` × `resumability`), `checked-seat-stop`, прогресс-уведомления `wait_children`/ACP | `d4806f9`; `test_z4c_tools_subagents.py` |
| W4 | `D1-GATE` | Интеграция и релизный конвейер | Версия `0.1.12`, правило тегов `v0.1.4.*` в `release-desktop.yml`, обновление `РАСШИРЕНИЯ.md` и `CHANGELOG.md`, перенос `add_hooks_parser` в `cli_extras`, сохранение сигнатуры `LocalPort.wait_children`, чистые guards | `e6ce3db`; CI `49341945939` + `49341954198` |

## Гейт на финальном SHA `e6ce3db`

| Проверка | Результат |
|---|---|
| `acceptance.yml` (`49341945939`) — `core-and-wheels` | **success**: `4194 passed, 1 skipped` (`docker daemon not available`), `59 deselected`; `36 passed`; `1 passed` (`browser_artifacts`); `Minimal CLI static surface matched`; `Wheel acceptance: 5 tests executed, no skips` |
| `acceptance.yml` (`49341945939`) — `server-and-pg` | **success**: `58 passed` (`server_deps`) + `745 passed` (`backend` + Alembic PG roundtrip) |
| `acceptance.yml` (`49341945939`) — `desktop-renderer` | **success**: `typecheck` + `build` + **83 files / 446 vitest passed** + **70 Playwright E2E passed** |
| `acceptance.yml` (`49341945939`) — `desktop-native` | **success**: Electron-only (Chromium sandbox **3 passed** + хеши renderer) |
| `acceptance.yml` (`49341945939`) — `docs-and-guards` | **success**: `check-docs` 0 errors, `gen_secret_paths` 0, `secret_scan` `183/0` (`4912 scanned`), `rename_guard` `455 files, no unreviewed identifiers` |
| Матрица (`run-bench-matrix.sh --print-plan`) | **8/8**: `core`, `wheel`, `server`, `backend`, `pg_roundtrip`, `frontend`, `desktop_engine`, `electron` |
| `nightly.yml` (`49341954198`, `scenario=http-502`) | **success** (`http-502` green за 22с) |
| Зависимости ядра (`harness/pyproject.toml`) | `dependencies = []` (чистый Python stdlib) |

## Проверка Draft Release (Electron-only)

Workflow `release-desktop.yml` по тегу `v0.1.4.1` собирает x64/arm64 Electron `.deb` (`0.1.12`) и SPDX (`4` файла), подписывает `SHA256SUMS` (**4 строки**) через `cosign` и создаёт черновик ровно с **8 вложениями** (`6` артефактов сборки + `ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md`). Независимая проверка вложений фиксируется в [WORK.md](./WORK.md).

Публикация — отдельное решение владельца и в DoD сборки не входит.
