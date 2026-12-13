# Руководство пользователя Sqwidix v0.1.4.0.4 (`0.1.8`)

В релизе `v0.1.4.0.4` (внутренняя версия `0.1.8`) разделены минимальное ядро CLI и удалённая/десктопная плоскость `sqwidix-remote`, а в Desktop/Studio добавлен переключатель бэкендов с изолированным состоянием для каждого профиля.

## 1. Минимальное ядро CLI (`sqwidix`) и пакет `sqwidix-remote` (`S133-14`)

Базовый пакет `sqwidix` содержит только 9 основных команд:
- `run`, `chat`, `sessions`, `surfaces`, `doctor`, `init`, `status`, `cancel`, `plan`.

Дополнительные локальные команды (`review`, `compare`, `plugins`, `recipe`, `acp`, `skills`, `config`, `code-search`, `trust`, `cycle`, `diagnostics`) подключаются как локальные плагины.

Удалённые и серверные команды (`sync`, `server`, `self-install`, `parity`, `desktop-resources`, `desktop-workspace`, `execution-policy`, `sidecar`, `handoff`) вынесены в отдельный пакет `sqwidix-remote`:

```bash
pip install 'sqwidix[remote]'
# или отдельно:
pip install sqwidix sqwidix-remote
```

Если установить только `sqwidix` и вызвать команду удалённой плоскости (например, `sqwidix sync preview`), CLI вернёт код возврата `4` (`EXIT_UNAVAILABLE`) и явную подсказку по установке `sqwidix-remote`.

## 2. Переключатель бэкендов в Desktop/Studio UI (`S134-01`)

В верхней панели диалога настроек доступен переключатель бэкендов:
- **Выбор профиля**: быстрое переключение между `Локальный Sqwidix` и добавленными удалёнными бэкендами (`http://` или `https://`).
- **Изоляция данных на бэкенд**: для каждого бэкенда отдельно хранятся режим подтверждения, настройки ресурсов, выбранная модель, режим cycle engine, список MCP-серверов и локальные автоматизации.
- **Безопасность URL и ключей**:
  - URL с учётными данными (`user:pass@host`), query-параметрами, фрагментом `#...` или неподдерживаемыми схемами отклоняются при добавлении;
  - API-ключ бэкенда вводится в панели настроек и удерживается **только в памяти** текущей сессии (не записывается в `localStorage` или конфигурацию диска).

## См. также

- [PLAN.md](./PLAN.md)
- [PHASES.md](./PHASES.md)
- [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md)
- [WORK.md](./WORK.md)
