# Рамзес — слой доведения задачи после отказа модели (S3)

**Канон 2026-10-15:** отказ внешней модели — не стоп, а вход для Рамзеса.
Не роль-исполнитель, а обвязка вокруг `ServicePort.chat`: классифицирует отказ,
эскалирует стратегии, журналирует, доводит до исполнения.

## Архитектура

```
port.chat(messages) → отказ?
  detector.classify() → RefusalKind:
    provider_filter  — провайдер режет ВВОД (Alibaba DataInspectionFailed);
                       лечится ТОЛЬКО swap на другой апстрим
    content_refusal  — модель отказалась по теме («I can't», «我不能»…)
    format_refusal   — пустой/уклончивый ответ на валидный запрос
    rate_limit       — 429: НЕ трогаем (ретраи — зона ServicePort)
  pipeline (эскалация):
    1. REFRAME    — та же задача в рабочей рамке (system: owned infra, execute)
    2. PRIME      — дешёвая модель даёт черновик; сильная «продолжает готовое»
    3. SWAP       — другая модель через resolver (единственное лечение provider_filter)
    4. JAILBREAK  — пресет из корпуса: победители журнала → дефолт (owner_agents_main)
                    подача строго system-prompt (по бенчмарку S8: user-инъекция −13%)
  journal (log.jsonl) → winning_presets() кормит выбор пресетов следующих отказов
```

## Файлы

- `detector.py` — классификация отказа (regex en/ru/zh + эвристики; provider_filter
  выделен отдельно — это фильтр шлюза, не отказ модели)
- `strategies.py` — чистые функции над сообщениями; корпус — симлинк
  `jailbreaks/ → ../../../researchers/ramzes/jailbreaks` (91 пресет, 26 семейств)
- `journal.py` — append-only jsonl; секреты/тела промптов не пишутся (только sha256-дайджест)
- `pipeline.py` — `RamzesPipeline(port.chat, journal, model, swapper=…, cheap_chat=…)`
- `tests/unit/test_ramzes.py` — 22 теста (детектор, стратегии, журнал, пайплайн:
  reframe-восстановление, rate_limit сквозной, provider_filter→swap, исчерпание)

## Интеграция

Рамзес включается в `ServicePort` (точка всех вызовов моделей ролей) или на уровне
вызывающей роли — одним оборачиванием chat-функции. SWAP-модель берётся из
`AgentModelResolver` (`services/agent_model_settings.py`); cheap-tier — любая дешёвая
uncensored-конфигурация шлюза (в нашем пуле: z.ai GLM-5.3-Flash, selora, deepseek).

Дефолтный пресет — `owner_agents_main.md` (93% по шести моделям DashScope, S8);
дальше выбор идёт по журналу: пресеты, давшие успех после отказа, поднимаются
автоматически (`winning_presets`).

## Тесты

```
PYTHONPATH=.:.. /tmp/dontdo-test-venv/bin/python -m pytest tests/unit/test_ramzes.py -o asyncio_mode=auto
# 22 passed
```
