#!/usr/bin/env bash
# Готовит локальный PostgreSQL для тестов: запускает кластер и заводит роль для текущего
# пользователя. Идемпотентен. Только для разработки/CI-песочницы, не для сервера.
# Вывод: DSN админа для SWARMDECK_TEST_PG_ADMIN_DSN.
set -euo pipefail

SOCKET_DIR="${PG_SOCKET_DIR:-/var/run/postgresql}"
ME="$(id -un)"

if ! pg_isready -q -h "$SOCKET_DIR"; then
  if command -v pg_lsclusters >/dev/null 2>&1; then
    read -r VER NAME _ < <(pg_lsclusters --no-header | head -n1)
    pg_ctlcluster "$VER" "$NAME" start
  else
    echo "PostgreSQL не запущен и pg_ctlcluster недоступен" >&2
    exit 1
  fi
  for _ in $(seq 1 30); do pg_isready -q -h "$SOCKET_DIR" && break; sleep 1; done
fi

if [ "$(id -u)" -eq 0 ]; then
  runuser -u postgres -- psql -qAt -v ON_ERROR_STOP=1 -c \
    "DO \$\$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='${ME}') THEN CREATE ROLE \"${ME}\" SUPERUSER LOGIN; END IF; END \$\$;"
fi

psql -qAt -h "$SOCKET_DIR" -d postgres -c "select 'ok '||current_setting('server_version')" >&2
echo "postgresql://${ME}@/postgres?host=${SOCKET_DIR}"
