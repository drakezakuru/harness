# Sqwidix v0.0.4 — установка, Tauri-паритет, честное имя и настоящий rewind

> **Состояние на входе.** `v0.0.3` доказана как **CLI + Electron + live LLM**: `2335 passed / 1 skip / 58 deselected`, `385` Vitest, `71` Chromium, mock и live Electron, живой `live_eval`. Доказательства — [ACCEPTANCE-EVIDENCE v0.0.3](../sqwidix-v0.0.3/ACCEPTANCE-EVIDENCE.md).
>
> **Пробелы на входе.** Tauri не запускал цикл; пакеты не содержали движок; реальный первый запуск не был проверен; rewind умел только «до цикла». У v0.0.3 были ложнозелёные гейты: генератор перезаписывал файлы при `--check`, а parity-корпус состоял из отрицательных случаев. Актуальный статус по каждому пункту — в приёмке ниже.

## Навигация

- [PLAN.md](./PLAN.md) — `V4-P0-01`..`V4-P5-03`, фазы и жёсткие гейты.
- [IDENTITY.md](./IDENTITY.md) — карта переименования, совместимости и замороженных интерфейсов.
- [BUGS.md](./BUGS.md) — аудит дефектов на входе, до `V4-BUG-25`, с `file:line`.
- [TAURI-READINESS.md](./TAURI-READINESS.md) — чего не хватает Tauri-хосту, включая runtime и origin-политику.
- [USER-GUIDE.md](./USER-GUIDE.md) — установка, первый цикл, копирование отчёта и политика данных при удалении.
- [CLIENT-NEEDS.md](./CLIENT-NEEDS.md) — что нужно клиенту, чтобы считать релиз установимым (по итогам клиентского ревью).
- [REVIEWS.md](./REVIEWS.md) — два независимых критика: архитектура и безопасность; что принято в план.
- [SESSION-HANDOFF.md](./SESSION-HANDOFF.md) — хост `amazon-kokoleka`, live-профиль, sandbox, инварианты.
- [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md) — фактически выполненные проверки и незакрытые гейты.

---

## Границы `v0.0.4`

**Обязательно (release blockers):**
1. **Пакет содержит движок.** Пользователь ставит `.deb`/AppImage на чистую Ubuntu без Python/Node/venv и запускает реальный цикл. Нет PATH-фолбэка на случайный `harness`.
2. **Tauri — полноценный хост.** Rust-супервизор duplex sidecar, `cycle.start` как stream, control-команды, host-op паритет, native confirm/picker.
3. **`D10` rename** `harness` → `sqwidix` с рабочим alias `harness`, миграцией данных и замороженными IPC-каналами до `0.x`.
4. **Настоящий rewind** к любому `write_seq` с блобами, CAS, квотами и UI только по доступным точкам.
5. **Правда гейтов:** реальный `gen_secret_paths --check`, позитивный parity-корпус, `check-docs` для активных каталогов.
6. **Онбординг и документация пользователя:** первый запуск, настройка модели, что реально, а что нет; uninstall с политикой данных.

**Не входит:**
- `board-narrator` (`D23`) — без потребителя.
- Новые продуктовые поверхности (идеи, remote CLI, панель) — отдельные решения.
- Замена Electron на Tauri; renderer один.

---

## Решения (`V4-D1` .. `V4-D7`)

| ID | Решение | Значение |
|---|---|---|
| **`V4-D1`** | **Фокус** | Только установимость, паритет хостов, идентичность, rewind и правда гейтов. Новые фичи — после. |
| **`V4-D2`** | **Rename staged + alias** | `sqwidix` — основное имя; `harness` CLI/import/env остаются рабочими. IPC-каналы `harness:rpc`/`harness:event` и `window.harnessDesktop` **не переименовывать** в 0.x. Удаление alias — `v0.1.0`. |
| **`V4-D3`** | **Rewind без имитации** | Блобы before/after для каждой записи, `--target-write-seq`, preview привязан к цели, UI показывает только восстановимое. |
| **`V4-D4`** | **Mock в CI, live nightly** | CI — детерминированный mock. Live — отдельный opt-in nightly; `502` — провал, не skip. |
| **`V4-D5`** | **Один renderer, два хоста** | Общий контракт и общий корпус; Rust вызывает Python CLI там, где это CLI; native-части (профиль, confirm, picker, diagnostics) реализуются в Rust явно. |
| **`V4-D6`** | **Self-contained пакет** | Движок входит в артефакт (frozen Python/standalone или установленная зависимость пакета). Отсутствие движка — явная ошибка установки, не тихий PATH-фолбэк. |
| **`V4-D7`** | **Клиентский путь — гейт** | Релиз не принимается без: install → first run → модель → цикл → rewind → export → uninstall → data policy на чистой машине. |

---

## Топ-блокеры на входе

Текущие результаты и оставшиеся релизные гейты — в [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md).

1. **`V4-BUG-01/02` (Tauri не запускает цикл):** host-op заглушка плюс отсутствие Rust-супервизора duplex sidecar. Control-команды (`start/steer/stop/answer/...`) не имеют диспетчера.
2. **`V4-BUG-20` (пакет без движка):** Tauri ищет `harness` в resources/data/PATH, но `resources` не объявлены; чистый пользователь получает окно без агента.
3. **`V4-BUG-13/15` (false-green гейты):** `gen_secret_paths.py` игнорирует `--check` и всегда перезаписывает; parity-корпус содержит только негативные кейсы, поэтому заглушка проходит `cargo test --test parity`.
4. **`V4-BUG-03` (rewind):** backend отвергает `--target-write-seq`; preview игнорирует цель; UI в real mode скрывает исторические точки.
5. **`V4-BUG-14/16/17` (безопасность Tauri):** bridge доступен с loopback-страниц; кадры не редактируются; смена провайдера без native consent; нет native confirm/picker.
6. **`V4-BUG-06` (идентичность):** `harness`/`sqwidix`/`Harness Desktop` одновременно, без миграции данных.

---

## Базовые доказательства

- [v0.0.3 ACCEPTANCE-EVIDENCE](../sqwidix-v0.0.3/ACCEPTANCE-EVIDENCE.md) — что реально проверено и где была поправка про `--check`.
- [v0.0.3 PLAN](../sqwidix-v0.0.3/PLAN.md) и [BUGS](../sqwidix-v0.0.3/BUGS.md) — история, не текущий статус.
