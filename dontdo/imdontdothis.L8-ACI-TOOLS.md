# dontdo/imdontdothis — пакет L8-ACI-TOOLS (записи этой сессии)

Отдельный файл, чтобы аддитивные правки других пакетов в общем `imdontdothis.md` не конфликтовали.

## 2026-11-28 — L8-ACI-TOOLS, агент Sqwid, эта сессия

- **пропущена-проверка**: `pytest backend/tests -q` без `--continue-on-collection-errors` останавливается на
  55 ошибках коллекции (13.04 с): в worktree нет `deploy/...` и `researchers/scanners/...`, standing-пакет
  `harness` в общем venv старее ожидаемого (`ModelDeadline`, `parse_physical_limits`), нет `jev_consult`.
  На чистом HEAD `baffd56` — те же 55 ошибок, списки файлов побайтово совпадают (`diff` пустой).
- **проверено-заново**: полный прогон с `--continue-on-collection-errors` доведён до сводки:
  `126 failed, 7282 passed, 34 skipped, 115 errors, 5 subtests passed in 862.30s (0:14:22)`.
  По unit-набору текущее дерево `110 failed, 4825 passed, 90 errors`, чистый HEAD —
  `110 failed, 4804 passed, 90 errors`; списки `FAILED`/`ERROR` построчно совпадают,
  разница ровно +21 новый тест. Оставшиеся 16 failed / 25 errors integration-only прогнаны по ID
  на чистом `baffd56` → `16 failed, 25 errors`, списки совпадают (`IDENTICAL_INTEGRATION_FAILURES`).
  Тесты не ослаблялись, чужие падения не чинились (вне scope).
- **не-смог / честный фолбэк**: в этой среде нет бинарника `ripgrep` (`shutil.which("rg") is None`),
  поэтому реальный поиск идёт встроенным сканером с limitation `ripgrep недоступен`. Вызов `rg`
  и разбор его вывода проверены на настоящем subprocess-замещении (argv: `--line-number`, `--column`,
  `--fixed-strings`, `--max-columns`), но не на установленном ripgrep.
- **не-смог**: «Поколение 2: перезапуск на модели own/gpt-6.1-sol после смены дефолта» — действие
  контроллера харнесса; в этой сессии `HARNESS_MODEL=zakapi/hy4-flash`. Изнутри агента модель не менял.
- **не-делал**: коммитов в main/LIVE, деплоя, откатов чужой работы не было. Коммит в свою ветку
  разрешён правилами и делается только по требованию разрешения конфликта (см. REPORT.md).

## 2026-11-28 — L8-ACI-TOOLS, адресный ремонт (эта сессия)

- **исправлено**: флейковый `harness/tests/test_server_worker.py::test_lease_expiry_gives_lost_not_cancel_ack`.
  Был `lease_ttl=0.01` при `heartbeat_every=0.02`: аренда истекала до первого вызова модели, гонка старта
  executor-потока давала `chat.entered.wait(10) == False` (воспроизведено: `1 failed in 10.05s`).
  Теперь аренда длинная до входа в модель, затем `0.005`; все assert'ы сохранены. 100/100 прогонов,
  полный гейт `2084 passed, 3 skipped` дважды — зелёный.
- **не-делал**: коммитов, слияний, деплоя, ослабления тестов. Чужие падения не трогал.
