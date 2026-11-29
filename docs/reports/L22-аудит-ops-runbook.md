## 0. Вердикт

**Runbook в текущем виде неисполним и небезопасен.** Режим — только чтение: ни код, ни документ, ни сервер не изменялись.

Критические блокеры:

1. **P0-0 не может дать свежий архив.** `create_backup` проверяет архив сразу после сборки, а `verify_archive` отвергает `manifest.json` больше 8 МиБ (`backend/swarmdeck/ops/backup.py:130,227`). В свежем архиве от 27.11 18:01 manifest = **11 056 795 Б**. Поэтому backup-job падает с `BackupError` с 23.11, а не «просто не запускается таймер».
2. **TMPDIR, который прописан в drop-in, не существует.** `/var/tmp/swd-backup-verify` отсутствует (`test -d` → rc=1). `tempfile.TemporaryDirectory()` не создаёт родителей, значит backup упадёт даже после включения таймера.
3. **`restore_for_upgrade` и `allow_revisions` в коде отсутствуют.** `restore_backup` жёстко требует `manifest.schema_revision in schema_heads()` (`ops/restore.py:111-112`). Старый архив 0097 на коде с head 0099 будет отклонён, а не «развёрнут в новую БД».
4. **Миграций 0100, 0101, 0102 в репозитории нет.** Есть только 0097_dense_runtime, 0098, 0099. Шаги P1-4 «0100 → 0101» выполнить нечем.
5. **Live-БД стоит на `alembic_version=0097`, но это другая миграция.** В live-релизе `panel-main-5fc07dd3` (0.0.532) есть `0097_budget_price_estimated.py`, добавляющая `budget_reservations.price_estimated`. Колонок `swarm_alerts.delivery_state` и остальных шести в БД нет. Репозиторный `0097_swarm_alert_delivery.py` имеет тот же `revision="0097"` и на live будет **молча пропущен**. Это не «0097 потерян», а коллизия ID между live и репозиторием.
6. **Release 1 rollback в описанном виде не существует.** В `/srv/swarmdeck/releases` только `panel-main-5fc07dd3`; старые drop-in `.bak-*` указывают на `cf6a6b57`, `9ee47ba8`, `dd1eea7a`, которых на диске нет. `update-server.sh` содержит `ln -sfn /srv/swarmdeck /srv/swarmdeck/current` — это ломает release-раскладку одной командой.
7. **Нет ни одной точной команды freeze/drain/первых 15 минут.** «Оба таймера» не названы, хотя активных swarmdeck-таймеров семь; 2 зависших scope не останавливаются; `roy-worker` с `MemoryMax=infinity` и 18.66 ГиБ current не ограничивается.

Итог: **No-go до исправления P0-0 и появления 0100/0101 + rollback-копии релиза.** После этого runbook можно доводить до исполнимого.

## 1. Пропущенные шаги/команды

| Шаг | Чего нет | Точная команда/действие |
|---|---|---|
| P0-0: включить backup | Нет проверки, что backup **вообще проходит**; нет создания TMPDIR; нет выбора «таймер или scheduler job»; нет lock от параллельных backup | Сначала правка `MAX_MANIFEST_BYTES` и текста ошибки. Затем: `sudo install -d -o swarmdeck -g swarmdeck -m 0700 /var/tmp/swd-backup-verify`<br>`sudo systemctl enable --now swarmdeck-backup-hourly.timer`<br>`sudo systemctl start swarmdeck-backup-hourly.service`<br>`sudo journalctl -u swarmdeck-backup-hourly -n 80 --no-pager` |
| P0-0: manifest > 8 МиБ | В runbook нет обязательной правки кода; без неё любой свежий архив отвергается | В `backend/swarmdeck/ops/backup.py:130`: `MAX_MANIFEST_BYTES = 64 * 1024 * 1024`. В `verify_archive` (`:265`) для `BackupError` писать `str(exc)`, а не только `type(exc).__name__`. Добавить тест: manifest 9–63 МиБ проходит `verify_archive`. |
| P0-0: TMPDIR для in-process job | В `swarmdeck.service` нет `Environment=TMPDIR`; `PrivateTmp=yes` делает `/var/tmp` приватным и не тем путём, что на хосте | `sudo install -d -o swarmdeck -g swarmdeck -m 0700 /srv/swarmdeck/data/tmp`<br>`printf '[Service]\nEnvironment=TMPDIR=/srv/swarmdeck/data/tmp\n' \| sudo tee /etc/systemd/system/swarmdeck.service.d/91-backup-tmp.conf`<br>`sudo systemctl daemon-reload` (применять в окне restart) |
| P0-0: не дублировать backup | `scheduler_jobs.backup` включён, `swarmdeck-backup-hourly.timer` включается отдельно; после снятия gate будет два backup | Выбрать одно: `UPDATE scheduler_jobs SET enabled=false, revision=revision+1 WHERE name='backup';` **или** не включать hourly. Проверить: `SELECT name,enabled,last_due_at FROM scheduler_jobs WHERE name IN ('backup','restore_test');` |
| P0-0: lock backup | Два backup могут идти одновременно (hourly + scheduler), оба пишут в один каталог и делают `pg_dump` | Drop-in: `ExecStart=`<br>`ExecStart=/usr/bin/flock -w 600 /run/swarmdeck-backup.lock /usr/local/bin/swarmdeck-ops backup`<br>`TimeoutStartSec=3600`<br>`Nice=10`<br>`IOSchedulingClass=idle` |
| P0-0: снять свежий архив | Нет команды и критерия «архив валиден» | `sudo /usr/local/bin/swarmdeck-ops backup`<br>`ARCH=$(ls -1t /srv/swarmdeck/backups/swarmdeck-backup-*.tar.gz \| head -1)`<br>`sudo /usr/local/bin/swarmdeck-ops verify "$ARCH"`<br>`sudo /usr/local/bin/swarmdeck-ops check-restore "$ARCH"`<br>Ожидание: `архив исправен`, `восстановление проверено: таблиц 159`, exit 0. |
| P0-0: restore старого 0097 на копии с 0099 | Нет `restore_for_upgrade`; не указано, каким кодом восстанавливать; нет `REASSIGN OWNED`; нет `alembic upgrade head` на копии; нет очистки | Двухфазный путь без правки кода:<br>`sudo /usr/local/bin/swarmdeck-ops restore /srv/swarmdeck/backups/<валидный-0097>.tar.gz --new-db swd_upgrade_0097 --artifact-root /srv/swarmdeck/data/artifacts.swd_upgrade_0097`<br>`ROLE=$(sudo sed -n 's/.*user=\([^ ]*\).*/\1/p' /etc/swarmdeck/secrets/restore_test.dsn)`<br>`sudo -u postgres psql -d swd_upgrade_0097 -c "REASSIGN OWNED BY \"$ROLE\" TO swarmdeck_migrator;"`<br>`MIG="$(sudo cat /etc/swarmdeck/secrets/migration.dsn) dbname=swd_upgrade_0097"`<br>`cd /srv/staging/359d5ab/backend`<br>`sudo -u swarmdeck env SWARMDECK_MIGRATION_DSN="$MIG" SWARMDECK_MIGRATOR_ROLE=swarmdeck_migrator /srv/swarmdeck/releases/panel-main-5fc07dd3/venv/bin/python -B -m alembic upgrade head` |
| P0-0: доказать, что restore работает, а не только manifest | `check_restore` сверяет только counts; `verify_archive` — только manifest + `pg_restore --list`; нет проверок quarantine, constraints, indexes, sequences | После restore/upgrade: `SELECT version_num FROM alembic_version;` = 0099; `sudo -u postgres pg_amcheck -d swd_upgrade_0097 --all --heapallindexed --parent-check`; `SELECT count(*) FROM pg_constraint WHERE NOT convalidated;` = 0; `SELECT count(*) FROM pg_index WHERE NOT indisvalid;` = 0; quarantine SQL из §3; smoke приложения на копии. |
| P0-0: очистка после проверки | `restore_backup` при успехе **не удаляет** новую БД; `check_restore` удаляет только свою | `sudo -u postgres psql -d postgres -c 'DROP DATABASE IF EXISTS swd_upgrade_0097 WITH (FORCE);'`<br>`sudo rm -rf /srv/swarmdeck/data/artifacts.swd_upgrade_0097` |
| P0-0: weekly check-restore | `restore_test` — scheduler job, а `scheduler.tick` возвращается до jobs при `paused`/`dispatch_ready=false` (`services/scheduler.py:229-231`). Сейчас gate закрыт, последний успех 22.11 | Ручной прогон: `sudo /usr/local/bin/swarmdeck-ops check-restore <архив>`; после снятия gate проверить `scheduler_runs` за воскресенье. |
| P0-0: 24 ч наблюдения | Нет SQL-критерия «0 падений backup/retention» | `SELECT name,status,due_at,detail FROM scheduler_runs r JOIN scheduler_jobs j USING(job_id) WHERE j.name IN ('backup','retention') AND due_at > now()-interval '24 hours' ORDER BY due_at DESC;` — не должно быть `failed`. |
| P1-2/P1-4: 0100/0101 | Файлов нет; runbook ссылается на несуществующие ревизии | Создать `0100_runtime_reconcile.py` (`down_revision="0099"`) и `0101_budget_price_estimated.py` (`down_revision="0100"`), обе — идемпотентные. 0100: 7 колонок `swarm_alerts` + индекс + backfill. 0101: `budget_reservations.price_estimated` только `IF NOT EXISTS`. |
| P1-2/P1-4: граф миграций | Нет предпроверки «одна голова» и сверки live/repo | `cd <repo>/backend && python -B -m alembic heads` — ровно `0101 (head)`; `python -B -m alembic history -r 0096:head`; `psql -d swarmdeck -At -c "select version_num from alembic_version;"` — одна строка. |
| P1-2/P1-4: репетиция на копиях | Нет матрицы «fresh DB» + «архив 0097» | На копии fresh: `alembic upgrade head`, затем `alembic check`; на копии из 0097: `alembic upgrade head`, затем `alembic check`. Обе должны дать одинаковую схему. |
| P1-2: 0097_dense backfill | `UPDATE roy_nodes SET active_slots=...` гоняется с worker; может затереть счётчики | Перед миграцией: drain worker и `system_control.paused=true`; миграцию — с `PGOPTIONS='-c lock_timeout=5s'`. Проверить `active_slots` до/после. |
| P1-2: backfill task_metrics | В коде нет backfill-скрипта; `record_task_metrics` пишет только на терминальном переходе | Добавить идемпотентный `ON CONFLICT DO NOTHING` backfill по 12 085 терминальным задачам; команда должна быть в runbook, иначе «покрытие 37/37» недостижимо. |
| P1-2: false zeros | `task_metrics.py:231-236`: при `calls==0` пишет `tokens=0`, `cost=0`, `cost_known=True` | Заменить на `NULL/NULL/false`; тест `calls==0 → cost_known=false`. Сейчас smoke «без нулей» гарантированно покажет нули. |
| P1-2: partial/NULL | `task_metrics.py:41` считает `partial` успехом; `:292` считает `outcome IS NULL` решённым | `SUCCESS_OUTCOMES={"completed"}`, убрать ветку `outcome IS NULL`; тесты на `partial`/NULL. |
| P1-2: cost из ledger | `known_cost_in_scope` в `budget_guard.py:191-213` читает только `usage_settlements`; `task_metrics` ledger не читает | Добавить сверку `roy_usage_ledger`, вернуть `unknown_calls`, fail-closed `budget_unknown`. Без этого autostop слеп: за 24 ч 16 114 ledger-вызовов, `settle24=0`. |
| P0-3: бюджет | `budget_guard` default $200 (`:51`), live `budget_policies.paid_global=$100`, а `roy_economy_settings.daily_limit_usd=1 000 000` — это разные лимиты | Если цель — дневной лимит harness: `UPDATE roy_economy_settings SET daily_limit_usd=100, revision=revision+1, updated_at=now();`. Если цель — guard: `UPDATE budget_policies SET limit=100 ... WHERE scope='paid_global';` (уже 100). Один UPDATE не заменяет другой. |
| P0-3: BUDGET_AUTOSTOP | Нет точной команды включения; код читает env при старте | Drop-in `Environment=BUDGET_AUTOSTOP=1` в `swarmdeck.service`, затем restart. Перед включением проверить, что `known_cost_in_scope` не нулевой: иначе autostop «безопасен» ложно. |
| P0-3: apply_pricing | `roy_budget.py:251` возвращает запись без переоценки, если `cost_usd is not None`; `0` не переоценивается | Правка `apply_pricing`: если `cost_usd == 0 and tokens>0`, считать по цене и ставить `cost_basis='estimated'`; нужна колонка `cost_basis`/`price_estimated` в ledger (0101/0102) и backfill 80 935 строк. |
| Release 1: freeze | «Оба таймера» не названы; активных таймеров семь; `system_control.paused` не выставляется | `sudo systemctl stop swarmdeck-autopilot.timer swarmdeck-llm-watchdog.timer swarmdeck-roy-retention.timer swarmdeck-tmp-retention.timer swarmdeck-tmp-clean.timer`<br>`sudo systemctl stop swarmdeck-autopilot.service swarmdeck-llm-watchdog.service`<br>`sudo -u postgres psql -d swarmdeck -c "UPDATE system_control SET paused=true, pause_reason='release-1-freeze', dispatch_ready=false, revision=revision+1, updated_at=now();"` |
| Release 1: drain roy | Нет команды drain без restart; worker сейчас `MemoryMax=infinity` | `sudo -u postgres psql -d swarmdeck -c "UPDATE roy_nodes SET draining=true, revision=revision+1, updated_at=now() WHERE enabled;"`<br>Ждать `active_slots=0`: `watch -n5 "sudo -u postgres psql -d swarmdeck -At -c \"select name,active_slots from roy_nodes where enabled;\""` |
| Release 1: 2 зависших scope | В runbook нет имён и остановки | `sudo systemctl stop harness-agent-h-cli-interactive-20261127T191256Z-daf12599.scope harness-agent-l8-metrics-20261128T095232Z-6ff5168d.scope`<br>`systemctl list-units --type=scope --all --no-legend \| grep harness-agent \|\| true` |
| Release 1: snapshot R + dump | Нет команд; «Snapshot R» не определён | `ts=$(date -u +%Y%m%dT%H%M%SZ)`<br>`sudo cp -a /srv/swarmdeck/releases/panel-main-5fc07dd3 /srv/swarmdeck/releases/panel-main-5fc07dd3.rollback-$ts`<br>`sudo cp -a /etc/systemd/system/swarmdeck.service.d/97-release-direct.conf /etc/systemd/system/swarmdeck.service.d/97-release-direct.conf.bak-$ts`<br>`sudo sh -c "runuser -u postgres -- pg_dump -Fc --no-owner swarmdeck > /srv/swarmdeck/backups/pre-release-$ts.dump"`<br>`sudo chown swarmdeck:swarmdeck /srv/swarmdeck/backups/pre-release-$ts.dump`<br>`sudo -u postgres pg_restore --list /srv/swarmdeck/backups/pre-release-$ts.dump >/dev/null` |
| Release 1: venv/.pth/venvpaths | Нет команд сборки; `venv/bin/alembic` в текущем релизе отсутствует; `.pth` содержит абсолютные пути | `REL=/srv/swarmdeck/releases/panel-main-<sha>`<br>`cd "$REL/app/backend" && sudo -u swarmdeck env UV_PROJECT_ENVIRONMENT="$REL/venv" UV_PYTHON_INSTALL_DIR=/opt/uv-python uv sync --frozen --no-dev`<br>`sudo install -d "$REL/venvpaths"`<br>`sudo ln -sfn "$REL/app/dontdo" "$REL/venvpaths/dontdo"`<br>`PTH=$(ls -d "$REL"/venv/lib/python*/site-packages)/zz-swarmdeck-editable.pth`<br>`printf '%s\n%s\n%s\n' "$REL/venvpaths" "$REL/app/backend" "$REL/app/harness/src" \| sudo tee "$PTH"`<br>`sudo -u swarmdeck "$REL/venv/bin/python" -I -B -c 'import swarmdeck, dontdo; print(swarmdeck.__version__)'` |
| Release 1: drop-in/current | Нет атомарного переключения и проверки split-brain | `sudo tee /etc/systemd/system/swarmdeck.service.d/97-release-direct.conf <<EOF`<br>`[Service]`<br>`WorkingDirectory=$REL/app/backend`<br>`ExecStart=`<br>`ExecStart=$REL/venv/bin/python -I -B -m swarmdeck.serve`<br>`EOF`<br>`sudo systemctl daemon-reload`<br>`sudo ln -s "$REL" /srv/swarmdeck/current.new && sudo mv -Tf /srv/swarmdeck/current.new /srv/swarmdeck/current` |
| Release 1: первые 15 минут | Нет ни одного порога/команды | `for i in $(seq 1 15); do date -u; curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/healthz; systemctl show swarmdeck -p MemoryCurrent -p NRestarts; sleep 60; done`<br>`sudo journalctl -u swarmdeck --since '-15 min' -p warning --no-pager`<br>`psql -d swarmdeck -At -c "select pid, now()-xact_start from pg_stat_activity where datname='swarmdeck' and xact_start is not null order by 2 desc limit 5;"` |
| Release 1: smoke task/metrics/alert | Нет точной команды создания задачи и проверки; `dispatch_ready=false` блокирует scheduler | Нужен явный API/CLI smoke-задачи и SQL: `SELECT task_id,state,cost_known,usage_calls,tokens_in,tokens_out FROM task_metrics WHERE task_id='<smoke>';`<br>`SELECT count(*) FROM task_metrics WHERE usage_calls=0 AND cost_known;` = 0<br>`SELECT delivery_state,attempt_no,sent_at FROM swarm_alerts ORDER BY created_at DESC LIMIT 1;` |
| Release 1: MemoryMax worker | Нет команды; сейчас `MemoryMax=infinity`, `MemoryPeak=20.5 ГиБ` | `sudo systemctl set-property --runtime swarmdeck-roy-worker.service MemoryHigh=22G MemoryMax=26G`<br>`systemctl show swarmdeck-roy-worker.service -p MemoryHigh -p MemoryMax -p MemoryCurrent`<br>Значения — с запасом над 18.66 ГиБ current; не ставить ниже текущего. |
| Release 1: backup после релиза | Нет проверки, что первый архив 0101 валиден | `sudo /usr/local/bin/swarmdeck-ops backup`<br>`ARCH=$(ls -1t /srv/swarmdeck/backups/swarmdeck-backup-*.tar.gz \| head -1)`<br>`sudo /usr/local/bin/swarmdeck-ops verify "$ARCH"`<br>`sudo /usr/local/bin/swarmdeck-ops check-restore "$ARCH"` |

---

## 2. Опасные места (что может уронить живое)

1. **`update-server.sh` — одношаговый outage.** В live-скрипте:
   `ln -sfn /srv/swarmdeck /srv/swarmdeck/current`.
   После этого `current` указывает на `/srv/swarmdeck`, а не на релиз; `WorkingDirectory=/srv/swarmdeck/current/app/backend` и `ExecStart=.../current/venv/bin/python` ломаются. Скрипт также делает `swarmdeck-ops backup` до миграции; с текущим manifest-лимитом `set -e` оборвёт его **после** порчи symlink. Не запускать.
2. **`restore-server.sh` не останавливает `swarmdeck-roy-worker`.** `ALTER DATABASE swarmdeck RENAME` при живых соединениях worker'а упадёт; если rename прошёл, worker пишет в старую/новую БД непредсказуемо. Скрипт останавливает только `swarmdeck`, `swarmdeck-hostctl`, `swarmdeck-relay`.
3. **`restore-server.sh` использует `.venv/bin/alembic`, которого в релизе нет.** В `panel-main-5fc07dd3` есть только `venv/bin/python`, `venv/bin/alembic` отсутствует. После rename БД скрипт упадёт на `alembic current`, оставив сервис остановленным.
4. **`restore-server.sh` не делает `alembic upgrade head`.** Он только печатает `current`; restored-БД остаётся на ревизии архива. Если запустить новый код 0101, сервис упадёт на схеме.
5. **0100/0101 без `IF NOT EXISTS`.** На fresh DB 0100 увидит уже добавленные `0097_swarm_alert_delivery` колонки; на live 0101 увидит уже существующую `budget_reservations.price_estimated` из live-0097. Обычный `ADD COLUMN` упадёт, транзакция откатится, а если кто-то потом сделает `alembic stamp` — версия будет врать.
6. **0100 с `down_revision="0097"` вместо `"0099"`.** Появится вторая голова: `0099` и `0100`; `alembic upgrade head` упадёт с `Multiple head revisions`. Если 0100 применить вручную до 0099 и застампить 0099, `delegate_cancel_receipts` не будет создана, а Alembic будет считать 0099 применённой.
7. **`0097_dense` backfill гоняется с worker.** `UPDATE roy_nodes SET active_slots=...` может заблокироваться на claim/релизе и затереть счётчики; после миграции worker может перезаписать их снова. Нужен drain + `lock_timeout`.
8. **`0098`/`0099` не идемпотентны.** `CREATE TABLE` без `IF NOT EXISTS`, `CREATE FUNCTION` без `OR REPLACE`. Повторный запуск после ручного частичного применения или на тестовой БД падает.
9. **`0099` downgrade отказывает при непустой таблице** (`restore.py`/`0099`), а `0097_budget_price_estimated` downgrade вообще `raise RuntimeError`. Откат схемы «вниз» невозможен; только restore из дампа.
10. **Перезапуск `swarmdeck-roy-worker` для применения нового кода.** Это убьёт 18.66 ГиБ current и до 20.5 ГиБ peak агентов, 6 активных слотов, потеряет запуски. План правильно говорит «не рестартить», но не даёт способа применить новый код worker'а без restart; нужен отдельный compatibility-план.
11. **`MemoryMax` ниже текущего потребления.** `set-property MemoryMax=18G` при current 18.66G даст OOM-kill. Ставить только с запасом (`MemoryHigh=22G`, `MemoryMax=26G`) и через `--runtime`, затем наблюдать.
12. **Переключение `current` раньше restart потребителей.** `swarmdeck-hostctl` и `swarmdeck-browser` запускаются через `/srv/swarmdeck/current/venv/bin/python`; `swarmdeck-roy-worker` использует `ROY_SCRATCH_BIN=/srv/swarmdeck/current/app/deploy/swarm-scratch`. Если `current` уже новый, а сервисы старые (или наоборот), получаем split-brain: разные процессы из разных релизов.
13. **Freeze только таймеров без `system_control.paused`.** `swarmdeck-autopilot.timer` работает каждую минуту (`OnUnitActiveSec=1min`, не 5), создаёт задачи; за 24 ч создано 249 задач. Остановка таймера не останавливает уже запущенный `swarmdeck-autopilot.service`; нужны оба.
14. **Остановка двух scope без проверки задач.** `harness-agent-h-cli-interactive-...` живёт с 27.11 19:12, `harness-agent-l8-metrics-...` — с 28.11 09:52. Это вероятные виновники 2 `starting` задач, висящих с 27.11. Останавливать — только после сверки `agent_runs`/`tasks`, иначе потеряется работа.
15. **Backup на живом кластере без `flock`/`nice`/`ionice`.** `pg_dump` 848 МБ БД + 6.7 ГБ артефактов, архив 646 МБ; два параллельных backup могут забить диск/IO. `create_backup` требует `2*db + artifacts`, сейчас ~8.4 ГБ; свободно 195 ГБ, но параллельность и tmp не защищены.
16. **`TMPDIR` на tmpfs.** Комментарий в drop-in говорит, что `/tmp` — tmpfs 3.9G и переполнялся. Сейчас `/tmp` 16G, но `PrivateTmp=yes` у `swarmdeck.service` даёт приватный tmp; для in-process job путь `/var/tmp` не тот, что на хосте. Использовать `/srv/swarmdeck/data/tmp` на диске.
17. **`swarmdeck.service` `enabled=disabled`.** `WantedBy=swarmdeck-hostctl.service`, hostctl включён. После restart сервис активен, но `is-enabled` остаётся `disabled`; при сбое hostctl/reboot возможен нестарт. Проверить и, если это не намеренно, `systemctl enable swarmdeck`.
18. **`/api/task-metrics` сейчас 404, `/healthz` 200.** После Release 1 проверять именно `/api/task-metrics`; один `/healthz` не докажет, что `task_metrics` и роуты поднялись.

## 3. Проверки до/после

| Этап | Проверка | Команда | Ожидание/провал |
|---|---|---|---|
| До P0-0 | Почему backup падает | `sudo -u postgres psql -d swarmdeck -At -c "select status,due_at,detail from scheduler_runs r join scheduler_jobs j using(job_id) where j.name='backup' order by due_at desc limit 5;"` | Сейчас `failed/BackupError`; после фикса — `succeeded` |
| До P0-0 | Manifest последнего архива | `sudo tar -tzvf <archive> \| grep ' manifest.json$'` | 27.11 — 11 056 795 Б > 8 388 608; 22.11 — 8 375 262 Б (проходит) |
| До P0-0 | TMPDIR | `sudo test -d /var/tmp/swd-backup-verify; echo $?` | Сейчас `1`; после `install -d` — `0` |
| До P0-0 | Целостность архива | `sudo /usr/local/bin/swarmdeck-ops verify <archive>` | `архив исправен`, exit 0 |
| До P0-0 | Реальное восстановление | `sudo /usr/local/bin/swarmdeck-ops check-restore <archive>` | `восстановление проверено: таблиц 159`, exit 0 |
| До P0-0 | TMPDIR реально используется | `sudo systemctl show swarmdeck-backup-hourly.service -p Environment` | `TMPDIR=/var/tmp/swd-backup-verify` |
| До P1-2 | Граф миграций | `cd <repo>/backend && python -B -m alembic heads` | Сейчас `0099 (head)`; после 0100/0101 — одна голова |
| До P1-2 | Live-версия | `psql -d swarmdeck -At -c "select version_num from alembic_version;"` | Сейчас `0097`; ровно одна строка |
| До P1-2 | Схема live | `select to_regclass('task_metrics'), to_regclass('delegate_cancel_receipts');` | Сейчас `NULL, NULL`; `swarm_alerts` без delivery-колонок |
| До P1-2 | 0097_budget уже применена | `select count(*) from information_schema.columns where table_name='budget_reservations' and column_name='price_estimated';` | Сейчас `1`; значит 0101 обязана быть `IF NOT EXISTS` |
| До P1-2 | Budget-факты | `select count(*), count(*) filter (where cost_usd is null), count(*) filter (where tokens_in+tokens_out>0 and coalesce(cost_usd,0)=0) from roy_usage_ledger;` | Сейчас `97 364 / 75 623 / 80 935` — цена неизвестна у 77.7% |
| До P1-2 | Лимиты | `select scope,limit,enabled from budget_policies; select daily_limit_usd from roy_economy_settings;` | `paid_global=100`, `consumables=50`, `roy_economy_settings=1 000 000` — разные лимиты |
| До P1-4 | Сессии/блокировки | `select pid, state, now()-xact_start from pg_stat_activity where datname='swarmdeck' and xact_start is not null order by 3 desc limit 5;` | Нет долгих транзакций; перед DDL — 0 |
| До P1-4 | Freeze | `systemctl is-active swarmdeck-autopilot.timer swarmdeck-autopilot.service swarmdeck-llm-watchdog.timer` | Все `inactive` |
| До P1-4 | Drain | `select name,active_slots from roy_nodes where enabled;` | `chi1 active_slots=6`, `kokoleka 0`; после drain — 0 |
| До P1-4 | Scope | `systemctl list-units --type=scope --all --no-legend \| grep harness-agent` | 2 зависших; после stop — пусто |
| После P1-2 | 0098 | `select to_regclass('task_metrics');` | Таблица есть; `select count(*)` = 0 (до backfill) |
| После P1-2 | 0097_dense | `select column_name from information_schema.columns where table_name='roy_job_specs' and column_name='runtime';` | `runtime` есть; constraints валидны |
| После P1-4 | Версия | `select version_num from alembic_version;` | Ровно `0101`, одна строка |
| После P1-4 | 0100 | `select column_name from information_schema.columns where table_name='swarm_alerts' order by 1;` | 7 новых колонок + `ix_swarm_alerts_delivery` |
| После P1-4 | 0101 | `select count(*) from information_schema.columns where table_name='budget_reservations' and column_name='price_estimated';` | `1`, без ошибки duplicate |
| После P1-4 | Схема vs metadata | `cd <repo>/backend && python -B -m alembic check` | `No new upgrade operations detected` |
| После P1-4 | Индексы | `sudo -u postgres pg_amcheck -d swarmdeck --all --heapallindexed --parent-check` | Без ошибок |
| После P1-4 | Health/метрики | `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/healthz; curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/api/task-metrics` | `200` и `200` |
| После P1-4 | Ложные нули | `select count(*) from task_metrics where usage_calls=0 and cost_known;` | `0` |
| После P1-4 | Первый архив | `sudo /usr/local/bin/swarmdeck-ops backup; ... verify; ... check-restore` | `архив исправен`, `таблиц 159`, mismatches 0 |

## 4. Rollback по шагам

### 4.1. P0-0: backup-таймер включён, но backup падает

```bash
sudo systemctl disable --now swarmdeck-backup-hourly.timer
sudo systemctl reset-failed swarmdeck-backup-hourly.service
# вернуть прежнее состояние: оба таймера были disabled
systemctl is-enabled swarmdeck-backup-hourly.timer swarmdeck-backup.timer
```
Живая БД не страдает: `create_backup` пишет только staging в `/srv/swarmdeck/backups/.staging-*` и удаляет его в `finally`. Проверить: `sudo ls -la /srv/swarmdeck/backups/.staging-* 2>/dev/null` — не должно быть.

### 4.2. P0-0: restore-проверка упала

```bash
sudo -u postgres psql -d postgres -c 'DROP DATABASE IF EXISTS swd_upgrade_0097 WITH (FORCE);'
sudo rm -rf /srv/swarmdeck/data/artifacts.swd_upgrade_0097
```
Если падал `check_restore`, он сам удаляет `swd_check_*`; проверить:
`sudo -u postgres psql -At -c "select datname from pg_database where datname like 'swd_check_%' or datname like 'swd_restore_test_%';"` — пусто.

### 4.3. P1-2: 0097_dense / 0098 упала

Alembic выполняет миграцию в транзакции; при ошибке `alembic_version` остаётся прежней. Проверить:
```bash
psql -d swarmdeck -At -c "select version_num from alembic_version;"
```
Если `0097` — живая схема не изменилась, повторять после исправления. Если `0098` и таблица `task_metrics` создана частично (не должно быть), на копии проверить `to_regclass`; на live не делать `DROP TABLE` без дампа. При сомнении — restore из `pre-release-*.dump`.

### 4.4. P1-4: 0099 упала

`0099` создаёт таблицу, функцию и триггер в одной транзакции; при ошибке откат. Проверить:
```bash
psql -d swarmdeck -At -c "select version_num from alembic_version;"
psql -d swarmdeck -At -c "select to_regclass('delegate_cancel_receipts');"
```
Если версия `0098`, таблицы нет — повторить. Если таблица есть, а версия `0098` — не стампить; разобрать, что закоммитилось, на копии.

### 4.5. P1-4: 0100 упала

Если 0100 — `ADD COLUMN` без `IF NOT EXISTS`, на fresh DB она упадёт на существующих колонках. Транзакция откатится, версия останется `0099`. Исправить на `IF NOT EXISTS` и повторить. Не делать `alembic stamp 0100` вручную: это скроет отсутствие DDL.

### 4.6. P1-4: 0101 упала на duplicate column

Это ожидаемо на live-архиве 0097, где `price_estimated` уже есть. Откат автоматический; исправить на `ADD COLUMN IF NOT EXISTS`, повторить. Проверить, что 0100 не была застамплена.

### 4.7. Release 1: код не поднялся / healthz красный

```bash
sudo systemctl stop swarmdeck
sudo cp -a /etc/systemd/system/swarmdeck.service.d/97-release-direct.conf.bak-<ts> \
          /etc/systemd/system/swarmdeck.service.d/97-release-direct.conf
sudo systemctl daemon-reload
sudo systemctl start swarmdeck
sleep 5
systemctl is-active swarmdeck
curl -fsS http://127.0.0.1:8000/healthz
```
Если старая версия кода несовместима с новой схемой — переходить к 4.8 (restore dump), а не к downgrade.

### 4.8. Release 1: откат БД из pre-release дампа

Остановить **всех** писателей, иначе `ALTER DATABASE RENAME` не пройдёт:

```bash
sudo systemctl stop swarmdeck swarmdeck-hostctl swarmdeck-relay swarmdeck-browser swarmdeck-roy-worker
sudo -u postgres psql -d postgres -c "select count(*) from pg_stat_activity where datname='swarmdeck';"  # 0
sudo -u postgres psql -d postgres -c "ALTER DATABASE swarmdeck RENAME TO swarmdeck_failed_<ts>;"
sudo -u postgres psql -d postgres -c "CREATE DATABASE swarmdeck OWNER swarmdeck_migrator;"
sudo -u postgres pg_restore --exit-on-error --role=swarmdeck_migrator \
  -d swarmdeck /srv/swarmdeck/backups/pre-release-<ts>.dump
sudo -u postgres psql -d swarmdeck -At -c "select version_num from alembic_version;"
sudo systemctl start swarmdeck swarmdeck-hostctl swarmdeck-browser swarmdeck-roy-worker
```
Проверить, что dump снят **после** freeze: в нём `system_control.paused=true`. Если dump снят до freeze — сразу выставить:
```sql
UPDATE system_control SET paused=true, dispatch_ready=false, pause_reason='rollback', revision=revision+1, updated_at=now();
```
Старую БД `swarmdeck_failed_<ts>` не удалять до подтверждения владельцем.

### 4.9. Release 1: split-brain `current`

```bash
sudo ln -s /srv/swarmdeck/releases/panel-main-5fc07dd3 /srv/swarmdeck/current.new
sudo mv -Tf /srv/swarmdeck/current.new /srv/swarmdeck/current
readlink -f /srv/swarmdeck/current   # panel-main-5fc07dd3
sudo systemctl restart swarmdeck-hostctl swarmdeck-browser
```
`swarmdeck-roy-worker` не рестартить; его `SWARMDECK_REPO`/`ROY_WORKER_PYTHON` — абсолютные, они не меняются от `current`, но `ROY_SCRATCH_BIN` меняется. Если scratch-путь нового релиза несовместим, вернуть `current` на старый release и не переключать до окна worker.

### 4.10. Release 1: worker OOM / crash-loop

```bash
systemctl show swarmdeck-roy-worker.service -p NRestarts -p MemoryCurrent -p MemoryMax
# если NRestarts растёт и MemoryMax близок:
sudo systemctl set-property --runtime swarmdeck-roy-worker.service MemoryHigh=22G MemoryMax=26G
# если код новый и падает — вернуть drop-in на старый release, затем:
sudo systemctl restart swarmdeck-roy-worker
```
Перед restart — drain и остановка 6 активных слотов; иначе потеряются запуски.

### 4.11. P0-0: backup после релиза не прошёл

Ничего не откатывать в БД. Оставить hourly timer выключенным, вернуть старый архив как точку restore, исправить manifest/TMPDIR и повторить `verify`/`check-restore`. Не удалять старые архивы до успешного нового.

## 5. Обязательные добавки в единый файл

### 5.1. Что добавить в runbook

1. **Раздел «Почему backup падает сейчас»**: manifest 11 056 795 Б > `MAX_MANIFEST_BYTES` 8 388 608; `scheduler_runs.detail=BackupError`; TMPDIR отсутствует. Без этого исполнитель включит таймер и получит те же падения.
2. **Правка `backup.py` до P0-0**: `MAX_MANIFEST_BYTES=64 MiB` (или компактный manifest), полный redacted-текст ошибки в `verify_archive` и `scheduler.py:252`, регрессионный тест на manifest 9–63 МиБ.
3. **`install -d` для TMPDIR** и `ExecStartPre` в оба backup-юнита; для in-process — `Environment=TMPDIR=/srv/swarmdeck/data/tmp` в `swarmdeck.service`.
4. **Один backup, не два**: либо hourly timer + `scheduler_jobs.backup.enabled=false`, либо scheduler job + timer disabled. Добавить `flock`, `Nice`, `IOSchedulingClass=idle`, `TimeoutStartSec`.
5. **Двухфазный restore 0097 на 0099**: live-код 0097 восстанавливает, repo-код 0099 апгрейдит; `REASSIGN OWNED`; `alembic upgrade head`; `alembic check`; `pg_amcheck`; quarantine SQL; cleanup. Явно указать, что `restore_for_upgrade` пока не существует.
6. **Матрица миграций**: fresh DB 0001→head и live 0097→head должны дать одинаковую схему. 0100 и 0101 обязаны быть `IF NOT EXISTS`; 0100 `down_revision="0099"`; 0101 `down_revision="0100"`. 0102 — только P2.
7. **Freeze-блок**: имена всех таймеров, `systemctl stop` таймеров **и** сервисов, `system_control.paused=true`, drain `roy_nodes`, stop двух scope, проверка `active_slots=0`, `pg_stat_activity`.
8. **Snapshot-блок**: `cp -a` текущего релиза, `cp -a` обоих drop-in, `pg_dump -Fc --no-owner`, `sha256sum`, `pg_restore --list`; snapshot `state.json` autopilot и swarm.
9. **Venv-блок**: `uv sync`, `venvpaths`, `.pth`, preflight `import swarmdeck, dontdo`; запрет на `venv/bin/alembic`, только `python -m alembic`.
10. **Переключение `current`**: атомарный `ln -s` + `mv -Tf`; таблица «кто использует current» (`hostctl`, `browser`, `roy-worker` scratch); окно, в котором `current` старый, а `swarmdeck` новый, допустимо только с явной пометкой.
11. **Первые 15 минут**: healthz каждую минуту, `MemoryCurrent`/`NRestarts`, journal warning, `pg_stat_activity`, `alembic_version`, `task_metrics`, `swarm_alerts`, `roy_nodes`.
12. **Smoke-задача**: точная API/CLI-команда создания, ожидание terminal, SQL по `task_metrics`, проверка `usage_calls=0 AND cost_known` = 0, проверка алерта.
13. **Rollback-блок**: старый release snapshot, старый drop-in, raw dump, остановка worker/browser/hostctl/relay, `ALTER DATABASE RENAME`, `pg_restore --role`, `alembic_version`.
14. **MemoryMax worker**: `set-property --runtime` с запасом; запрет `restart` worker в release-окне; отдельный план применения нового кода worker'а.
15. **`systemctl enable swarmdeck`**: проверить, что `disabled` — намеренно; иначе после reboot сервис не поднимется.
16. **Проверка `swarmdeck.service` `MemoryMax=1G`**: перед restart измерить `MemoryPeak`; при необходимости `set-property --runtime MemoryMax=1536M`, после 24 ч — drop-in.

### 5.2. Расхождения документа и кода/живого состояния

| Документ | Место в коде/живом | Решение | Статус |
|---|---|---|---|
| P0-0: `restore_for_upgrade(archive, allow_revisions={"0097"})` | `ops/restore.py:111-112` — жёсткая проверка `manifest.schema_revision in schema_heads()`; функции нет | Runbook должен либо добавить параметр в H-код, либо использовать двухфазный restore live-кодом 0097 + upgrade repo-кодом 0099 | Не исправлено, read-only |
| P0-0: «снять свежий архив 0097 и check-restore=0» | `backup.py:130,227`; manifest 27.11 = 11 056 795 Б | Сначала поднять `MAX_MANIFEST_BYTES`/сжать manifest; свежий архив иначе не создаётся | Не исправлено |
| P0-0: `TMPDIR=/var/tmp/swd-backup-verify` | Drop-in есть, каталога нет (`test -d` rc=1); `swarmdeck-ops` не создаёт | Добавить `install -d`/`ExecStartPre`; для in-process — `Environment=TMPDIR` в `swarmdeck.service` | Не исправлено |
| P0-0: «weekly check-restore остаётся строгим» | `scheduler.py:229-231` gate; `dispatch_ready=false` с 27.11 | Указать, что weekly job не идёт при закрытом gate; проверять вручную | Не исправлено |
| P1-2/P1-4: 0100_runtime_reconcile, 0101_budget_price_estimated, 0102_ledger_cache_write | В `backend/alembic/versions` только до 0099 | Создать 0100/0101; 0102 — P2 | Не исправлено |
| P1-4: «0097_swarm_alert_delivery пропускается» | Live `alembic_version=0097` — это `0097_budget_price_estimated`; `swarm_alerts` columns: id,kind,key,text,created_at,sent_at | 0100 должна добавить 7 колонок idempotent; 0097_swarm на live не применится никогда | Документ неверен |
| P1-4: «0097_budget потерян» | Файл есть в live-релизе `panel-main-5fc07dd3/app/backend/alembic/versions/0097_budget_price_estimated.py` | Не «возвращать 0097», а учесть коллизию ID; 0101 — `IF NOT EXISTS` | Документ неверен |
| P1-2: `METRIC_SUCCESS_OUTCOMES={"completed"}` | `task_metrics.py:41` — `{"completed","partial"}`; `:292` — `outcome IS NULL` считается решённым | Правка кода + тесты; иначе partial/NULL завышают pass@1 | Не исправлено |
| P1-2: `calls==0 → tokens=NULL, cost=NULL, cost_known=false` | `task_metrics.py:231-236` — 0/0/0/true | Правка кода + тест; сейчас smoke «без нулей» невозможен | Не исправлено |
| P1-2: `known_cost_in_scope`: settlements + ledger | `budget_guard.py:191-213` — только `usage_settlements` | Добавить ledger и `unknown_calls`; иначе autostop слеп | Не исправлено |
| P0-3: daily_limit_usd $1 000 000 → $50–100 | `roy_economy_settings.daily_limit_usd=1 000 000`; `budget_policies.paid_global=100`; `budget_guard.py:51` default 200 | Разделить лимиты: `roy_economy_settings` и `budget_policies` — разные потребители | Документ смешивает |
| P0-3: health-check провайдера, «не захардкоженный 12081» | Live controller `/opt/harness-autopilot/autopilot.py:29` — `MODEL=os.environ.get('HARNESS_MODEL','own/hy4-flash')`; 12081 — в `small_model_sources.py:64` | Health-check в контроллере отсутствует; 12081 к контроллеру не относится | Документ неверен |
| P0-3: `MAX_ATTEMPTS=2` мёртв | Live `autopilot.py:31` — только определение; проверки `>= MAX_ATTEMPTS` нет | Добавить проверку в attempt-loop; без неё серии не ограничены | Не исправлено |
| P0-3: `apply_pricing` переоценивает `cost_usd=0` | `roy_budget.py:251` — early return при `cost_usd is not None`; ledger не имеет `cost_basis` | Правка + миграция 0101/0102 + backfill 80 935 строк | Не исправлено |
| P1-4: deploy/update-server.sh, restore-server.sh | Live-скрипты используют `/srv/swarmdeck/app`, `app/backend/.venv`; `update-server.sh` делает `ln -sfn /srv/swarmdeck /srv/swarmdeck/current` | Не запускать; release-раскладка — `releases/<id>/{app,venv}`; `deployer.py:61-73` тоже устарел | Не исправлено |
| P1-4: «старый drop-in + старый каталог» | `.bak-*` указывают на `panel-main-cf6a6b57`, `9ee47ba8`, `dd1eea7a`; этих каталогов нет; есть только `5fc07dd3` и `current.old-worker` | Перед релизом делать `cp -a` текущего релиза и drop-in; иначе rollback-кода нет | Не исправлено |
| P1-4: «restart только swarmdeck» | `hostctl`/`browser` ExecStart=`current/venv`; worker `ROY_SCRATCH_BIN=current/app/deploy/swarm-scratch` | Описать split-brain и окно; либо остановить потребителей, либо не переключать `current` до smoke | Не исправлено |
| P1-4: «4 running + 2 starting + 3 queued + 16 waiting» | Live: 4 running, 2 starting, **4** queued, 16 waiting; 2 starting висят с 27.11; 2 scope с 27/28.11 | Обновить числа и добавить drain/stop команды | Документ устарел |
| P1-4: «оба таймера» | Активны 7 таймеров; `swarmdeck-autopilot.timer` — каждую минуту, `OnUnitActiveSec=1min` | Перечислить имена и останавливать таймер + сервис | Документ неисполним |
| P1-4: `alembic_version = ожидаемый head` | Live `0097`; repo head `0099`; 0100/0101 нет | Ждать `0101`; проверять ровно одну строку | Не исправлено |
| P0-0: «0 падений backup/retention за 24 ч» | `scheduler_runs` backup failed 23–27.11; `retention` тоже под gate | После фикса — SQL-критерий; сейчас не выполнено | Не исправлено |

**Ничего из перечисленного не изменялось.** Это read-only аудит; все команды в разделах 1–4 — проект runbook, не выполненные действия.

COMPLETION: DONE 5/5
