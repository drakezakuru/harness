# Внешние ревью `v0.0.4`

Два независимых критика и клиентский агент читали первую редакцию плана и код. Ниже — что они нашли и **как это принято** в план. Отчёты не пересказываются целиком; все существенные пункты сведены в [BUGS.md](./BUGS.md) и [PLAN.md](./PLAN.md).

## 1. Архитектурный критик

**Вердикт первой редакции: «No, not executable as written».**

| Находка | Принято |
|---|---|
| Phase 2 исправляет только host-заглушку, но в Tauri нет **runtime цикла**: duplex sidecar, stream `cycle.start`, control-команды. `V3-P4-02` фактически выброшен. | `V4-BUG-02`, `V4-P2-02` — порт supervisor/normalizer/grants/registry; E2E полного цикла. |
| «Те же Python CLI», что Electron, — неверно для `model.*` и `diagnostics`: они native. Нет модели в `store.rs`, нет preview-кэша. | `V4-P2-03` — матрица «CLI vs native», профиль и picker в Rust, config bytes. |
| Clean-install не может пройти: пакет не содержит движок, `resources` не объявлены, Tauri ищет PATH. | `V4-BUG-20`, `V4-P3-01` — self-contained движок, без PATH-фолбэка. |
| Gate P1 невозможен по порядку: Tauri собирается только после toolchain в P2; артефактов ещё нет; смешение имён противоречит alias. | Гейт P1 разделён: Python/Electron/миграция/guard; Tauri — в P2; артефакты — в P3. |
| Масштаб rename занижен: 295 файлов `from harness`, 52 `import harness`, 115 `HARNESS_*`, install/surfaces/Cargo/release/UI. Простой re-export не работает — нужен `sys.modules`. | `V4-P1-01/02/04` — полная карта, shim, dual expectations, пути скриптов/артефактов/UI. |
| Rename двигает `userData`/`app_data_dir` без миграции; переименование IPC-каналов ломает инварианты без пользы. | `V4-P1-03`, `V4-BUG-06/07`: миграция/dual-read; каналы и `window.harnessDesktop` заморожены. |
| P4-01 не может собрать блобы: journal пишет только хеши, `loop.py` не в списке; у UI нет RPC доступных последовательностей. | `V4-P4-01` включает `loop.py` и content capture; `V4-P4-03` — RPC точек, снятие фильтра. |
| `gen_secret_paths --check` не существует; parity только негативный; P0-01 не закрывает `V4-BUG-11`. | `V4-P0-04`, `V4-P2-05`, `V4-P0-05`; BUG-13/15/11. |
| Документы обещают больше кода: пакеты уже собираются релизным workflow; rewind-точки в UI скрыты, а не показаны; CI уже ставит Rust. | Тексты v0.0.4 исправлены: пакеты «собираются, но без движка»; rewind-проблема описана точно; CI — «есть, но не покрывает host-op». |

## 2. Критик безопасности

**Вердикт: «Security-ready plan: NO» для первой редакции.**

| Находка | Принято |
|---|---|
| Tauri bridge доступен с `http://localhost:*`/`127.0.0.1:*` по префиксу; любой локальный сервер получает RPC. | `V4-BUG-14`, `V4-P2-04`: точный origin, dev только debug, негативный тест. |
| Rust не редактирует `frames` и не делает NFKC; fullwidth `.ｅｎｖ` проходит. | `V4-BUG-16`, `V4-P2-04`: redaction parity + NFKC-фикстуры. |
| Смена провайдера без native consent при пустом профиле; в Tauri нет store-профиля и native confirm/picker. | `V4-BUG-17`, `V4-P2-03/04`: consent на любую смену, `confirmation: native`, `with_handlers`. |
| `gen_secret_paths --check` — фиктивная проверка (всегда перезапись, exit 0). | `V4-BUG-13`, `V4-P0-04`: рендер в память и сравнение; `--write` отдельно. Поправка внесена в v0.0.3 evidence. |
| Parity-корпус негативный → `cargo test --test parity` зелёный при заглушке. | `V4-BUG-15`, `V4-P2-05`. |
| Preview отката игнорирует `targetWriteSeq`, кэш не привязан к цели, native summary без цели. | `V4-BUG-18`, `V4-P4-02`. |
| Блобы/GC не обеспечены; `WriteHook` строит путь без валидации; `prune_snapshots` без вызовов. | `V4-BUG-19`, `V4-P4-01`: O_NOFOLLOW/dir-fd, CAS, квоты до записи, GC с исключением активных. |
| Sandbox установленного артефакта недоказуем: AppImage nosuid, SUID в user-writable, mock E2E без sandbox, verify-build только grep. | `V4-BUG-25`, `V4-P3-03`: sandbox по формату, runtime-assert, запрет `--no-sandbox`, clean-install. |
| CI/release supply chain: mutable actions, `npx --yes @tauri-apps/cli@2`, fallback `pnpm install`, нет подписей. | `V4-BUG-21`, `V4-P5-02`: SHA-пины, locked install, подписи/SBOM. |
| HTTP MCP «connected» означает только probe; executor отсутствует. | `V4-BUG-08`, `V4-P5-01`, решение `V4-O1`. |

## 3. Клиентский агент

**Вердикт: «v0.0.4 as planned is not yet an installable product».**

Главное: пакет без движка; первые десять минут — симуляция; модель настраивается файлом; rewind не доказан; нет пользовательской документации и политики удаления. Полный список — [CLIENT-NEEDS.md](./CLIENT-NEEDS.md); он добавлен в план как P3-01/P3-04/P3-05 и в критерий приёмки.

## 4. Что изменено после ревью

1. Добавлены `V4-BUG-13..24` (false-green, Tauri security/runtime, packaging, onboarding, uninstall, supply chain).
2. Phase 1 больше не требует Tauri-сборки; toolchain и WebKitGTK — P2-01.
3. Phase 2 теперь включает настоящий Rust supervisor и позитивный parity-корпус.
4. Phase 3 начинается с self-contained движка и заканчивается клиентским путём установки/удаления.
5. Phase 4 включает `loop.py`, preview-привязку, RPC доступных точек и безопасность blob-хранилища.
6. Phase 5 — supply-chain пины, подписи, nightly live.
7. В v0.0.3 evidence внесена поправка: `gen_secret_paths --check` не проверял дрейф.
