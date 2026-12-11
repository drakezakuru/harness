# REMAINING — слот 0.1.3.4

## Блокеры

1. **OpenHands разделён на два репозитория.** HEAD `All-Hands-AI/OpenHands`
   (`73d5cea…`) — это Agent Canvas (React/TS). Python-агент, LiteLLM-каталог,
   event stream `Action/Observation`, microagents/skills и sandbox-бэкенды теперь в
   `OpenHands/software-agent-sdk` (`openhands-agent-server`). Задание разрешало клонировать
   только два репозитория, поэтому серверная часть разобрана по официальной документации
   `docs.openhands.dev`, а не по коду. Для код-уровневого аудита SDK нужен отдельный слот
   или разрешение на третий клон.

2. **Посылка «E2B/Daytona/Modal» не подтвердилась.** В текущем индексе документации
   OpenHands E2B и Daytona отсутствуют; подтверждены Docker, Modal, DigitalOcean Managed
   Agents, Kubernetes, Apptainer, SAIL, API sandbox, cloud/enterprise. Решение владельца:
   считать это поправкой к постановке или искать E2B/Daytona в исторических версиях.

3. **«85+ провайдеров» — это goose, не OpenHands.** `README.md` goose: «over 85
   providers»; таблица документации — 52 именованных, модулей — 62. У OpenHands каталог
   LiteLLM без фиксированного числа. Поправка внесена в AUDIT.md.

## Вопросы владельцу

1. **`distributed/` (~3400 строк).** Держим как серверный режим (текущий гейт
   `harness.distributed`) или сокращаем? Конкуренты обходятся без lease/admission/
   placer/autoscaler. Рекомендация слота: не расширять, в 0.1.4.0 не тащить в ядро.

2. **Служебные CLI-команды.** `desktop-workspace`, `desktop-resources`, `sidecar`,
   `parity`, `execution-policy`, `cycle`, `diagnostics` — треть поверхности из 23 команд.
   Держим (есть контракты с панелью/десктопом) или выносим из primary-списка? В
   `surfaces.py` они уже не primary; менять состав — решение владельца.

3. **`rust_supervisor.rs` + Python-ядро.** Дублирование рантаймов (у goose всё Rust, у
   OpenHands Python/TS). Вне слота; стоит отдельного решения о направлении.

4. **ACP-сервер (S134-07).** Взять в 0.1.4.0 или оставить исследованием? Это самый
   крупный из принятых по слоту: новый протокол-поверхность, нужен контракт поведения
   (permissions, cancel, resume) до кода.

5. **S134-08 (streamable HTTP MCP).** Взять только с явным B38-гейтом
   (`network_gate`, allowlist, redaction). Если владелец считает риск высоким — статус
   меняется на skip.

## Ограничения работы

- Живых прогонов моделей не было; код/CLI конкурентов не исполнялся.
- Скриншотов UI конкурентов нет: браузер не использовался. `shots/` — текстовые
  capture нашего CLI и официальные доки/выжимки из клонов; при необходимости картинок
  нужен отдельный запуск браузера.
- Полный тестовый сьют не запускался (правило серии).
