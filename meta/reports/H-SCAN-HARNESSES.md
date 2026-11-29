# H-SCAN-HARNESSES — финал: скан других харнессов/оркестраций

AUTOPILOT_PACKAGE: H-SCAN-HARNESSES
AUTOPILOT_VERDICT: PASS
COMPLETION: DONE 7/7

Ветка `autopilot/H-SCAN-HARNESSES`, worktree `/srv/work/harness-h-scan-harnesses`.
Интерпретатор проверок: `/srv/harness-work/harness-base/.venv/bin/python` (Python 3.14.4, pytest 9.2.0).
Этот REPORT.md переписан с нуля фактическими проверками **этой** сессии; PASS не скопирован из
старого отчёта (там был отчёт другого пакета `L8-CODE-ACTION`). `--continue` не применялся,
других агентов не запускал, `main`/LIVE не трогал, сохранённую работу не откатывал, код не
коммитил. Во внешние API только чтение публичных docs; секретов не было.

## Что сделано (по пунктам задания)

| # | Требование | Статус | Факт этой сессии |
|---|---|---|---|
| 1 | Исследовать другие харнессы и оркестрации (Hermes/Claude Code/Codex/OpenCode/AutoGen/CrewAI/LangGraph и др.) | DONE | Прочитаны официальные источники 11 систем: Hermes Agent, Claude Code, Codex CLI, OpenCode, AutoGen, CrewAI, LangGraph, Deep Agents, smolagents, OpenHands, aider. Ссылки и лицензии — в `docs/H-SCAN-HARNESSES-ОБЗОР-2026-11-28.md` §1. Дополнительно использована локальная проверенная инвентаризация Hermes (`rooms/researcher/source/PROVENANCE.md`, `COPY-CANDIDATES.md`) и `harness/docs/ИСТОЧНИКИ-ИДЕЙ.md`. |
| 2 | Выписать крутые паттерны и фичи к внедрению, оценить применимость к нашему харнессу | DONE | Обзор §2 (матрица по 11 системам × 8 измерений) и §3 (15 паттернов с приоритетами P0/P1/P2, доказательствами из docs и конкретными точками входа в наш код). Для каждого указано «что есть сейчас» vs «что предложить». |
| 3 | Сравнительный обзор + список фич с приоритетами как артефакт | DONE | `docs/H-SCAN-HARNESSES-ОБЗОР-2026-11-28.md`, 153 строки; разделы «Метод и источники», «Матрица сравнения», «Паттерны с приоритетами», «Чего сознательно не берём». |
| 4 | Предложить задачи на внедрение через plan-ingest | DONE | План-док `harness/docs/ПЛАНЫ/H-SCAN-HARNESSES-ВНЕДРЕНИЕ.md` (15 задач, 3 этапа). Реальный прогон `harness plan ingest` создал `evidence/H-SCAN-HARNESSES-backlog.json`: `items=18`, `tasks=15`, `stages=3`, `auto=13`, `owner_gate=5`, `duplicates=0`, digest `a03c2f1f…6480026`. Повторный прогон не изменил ни байты, ни mtime. |
| 5 | Не копировать код без проверки license | DONE | Код не переносился вообще. Лицензии проверены: Hermes MIT (GitHub API), Codex CLI Apache-2.0, AutoGen MIT + CC-BY-4.0 docs, CrewAI MIT, LangGraph MIT, smolagents Apache-2.0, OpenHands MIT (LICENSE), aider Apache-2.0 (LICENSE.txt), Claude Code проприетарный — только идеи. OpenCode: точная лицензия не подтвердилась (404), поэтому перенос кода не предлагается (§4 обзора). |
| 6 | Тесты зелёные: `pytest` с `PYTHONPATH=src`, тесты в `tests/` | DONE | `env PYTHONPATH=src …python -m pytest tests/ -q` → `25 passed in 1.24s` (итог после создания артефактов); до изменений тот же набор → `25 passed in 1.75s`. Тесты не ослаблялись, файлы `tests/` не правились. |
| 7 | REPORT.md с маркером пакета и вердиктом | DONE | Этот файл: `AUTOPILOT_PACKAGE: H-SCAN-HARNESSES`, `AUTOPILOT_VERDICT: PASS`, все обязательные разделы и дословные итоги команд ниже. |

Итог: **COMPLETION: DONE 7/7**. `SCOPE-CUT` нет, `BLOCKED` нет.

## Полный список созданных и изменённых файлов

Создано (3):
- `docs/H-SCAN-HARNESSES-ОБЗОР-2026-11-28.md` — сравнительный обзор, паттерны с приоритетами и лицензиями.
- `harness/docs/ПЛАНЫ/H-SCAN-HARNESSES-ВНЕДРЕНИЕ.md` — план-док для `harness plan ingest`.
- `evidence/H-SCAN-HARNESSES-backlog.json` — машинный бэклог (1 строка canonical JSON, 8847 байт, digest `a03c2f1fed366f00349735cc8854eb1994dcd46818786d1445809e05e6480026`).

Переписан (1): `REPORT.md` — текущий отчёт (прежний текст был отчётом пакета `L8-CODE-ACTION`, не является результатом этой сессии).

Не изменялись: `tests/`, `src/`, `backend/`, `harness/src/`, `dontdo/`, `AGENTS.md`. Прикладной код не правился — задача исследовательская, внедрение оформлено задачами в бэклоге.

## Точки подключения (файл, функция)

Это места, куда предложенные паттерны ложатся (указаны по факту прочтения кода в этой сессии; коммит в них не делался):

| Паттерн из обзора | Файл, символ | Примечание |
|---|---|---|
| Async subagent handles launch/check/update/cancel | `src/hermesrooms/tools.py:12 DaemonPool`, `:36 submit`, `:58 shutdown` | Сейчас только `submit`/`shutdown`; ручек и отмены нет |
| `stream.subagents` — типизированные события по детям | `src/hermesrooms/stream.py:14 NEW_SEGMENT`, `:17 FINAL_TEXT`, `:19 APPROVAL_BOUNDARY`, `:52 StreamConsumer` | Три границы уже есть; добавить проекцию по `subagent_id` |
| allow/ask/deny + last-match-wins | `src/hermesrooms/policy.py:41 RoomExecutionPolicy`, `:91 build_policy`, `:113 bind_policy` | Подпись/digest политики сохранить |
| Профили прав read-only/workspace/danger-full-access | `src/hermesrooms/policy.py:41` и `src/hermesrooms/authz.py:77 Authorization` | Расширить, не ломая AC-13/AC-15 |
| Бюджет шагов → финальное саммари | `backend/swarmdeck/agents/loop.py` (dispatch/цикл) | В обзоре §3 п. 4 |
| Дробный resume / step-ledger | `src/hermesrooms/session.py:399 shutdown` и `harness/src/harness/session.py` | Чекпоинт каждые 10 шагов → предложен per-step |
| `write_todos` в состоянии сессии | `backend/swarmdeck/agents/actions.py` (protocol), `src/hermesrooms/session.py` | Опциональный middleware по образцу Deep Agents |
| Progressive disclosure skills | `src/hermesrooms/skills.py:99 SkillBundleStore` | Индекс frontmatter + ленивая загрузка тела |
| Delivery/Идемпотентность cron | `src/hermesrooms/delivery.py:116 DeliveryLedger`, `:271 sweep_recoverable` | Уже есть obligation/flood/retry; связать с automations |
| Механизм приёма задач | `harness/src/harness/plan_ingest.py:322 ingest`, `:434 write_backlog_if_changed`; `harness/src/harness/cli.py:395` (парсер `plan ingest`) | Реально запускался в этой сессии |

## Команды проверки и их итог (дословно, с числами)

1. Базовый прогон до создания файлов:
   `env PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest tests/ -q`
   → (предупреждение pytest_asyncio про `asyncio_default_fixture_loop_scope`) `25 passed in 1.75s`.
2. Итоговый прогон после создания всех артефактов:
   `env PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest tests/ -q`
   → то же предупреждение, `......................... [100%]`, `25 passed in 1.24s`.
3. Первый прогон план-инжеста:
   `env PYTHONPATH=harness/src …python -m harness.cli plan ingest --root harness/docs/ПЛАНЫ/H-SCAN-HARNESSES-ВНЕДРЕНИЕ.md --out evidence/H-SCAN-HARNESSES-backlog.json --json`
   → `"digest":"a03c2f1fed366f00349735cc8854eb1994dcd46818786d1445809e05e6480026"`,
   `sources[0].sha256="dcfc6746aa43995a777f38d5ad4810175e8c663be43f7696cc17df3de2fa9582"`,
   `"tasks":15,"stages":3`, `"summary":{"sources":1,"items":18,"duplicates":0,"stages":3,"tasks":15,"auto":13,"owner_gate":5}`, `"duplicates":[]`.
4. Повторный прогон (идемпотентность):
   `BEFORE sha256: 9b73dd57cb1c89ab0c35b1ec898e9b589bba88c0359ac72e6397816e6e251f48  evidence/H-SCAN-HARNESSES-backlog.json`
   `BEFORE mtime=1795910448 size=8847`, `RC=0`,
   `AFTER sha256: 9b73dd57cb1c89ab0c35b1ec898e9b589bba88c0359ac72e6397816e6e251f48`,
   `AFTER mtime=1795910448 size=8847` → байты и mtime не изменились.
5. Чтение бэклога:
   `python -c 'import json; d=json.load(open("evidence/H-SCAN-HARNESSES-backlog.json")); print(d["digest"], d["summary"])`
   → `a03c2f1fed366f00349735cc8854eb1994dcd46818786d1445809e05e6480026 {'auto': 13, 'duplicates': 0, 'items': 18, 'owner_gate': 5, 'sources': 1, 'stages': 3, 'tasks': 15}`.
6. Проверка на заглушки:
   `grep -rnE '\b(TODO|FIXME|NotImplementedError)\b|except: *pass|return None *# *later' <оба новых .md>` → `NO_STUBS`.
7. `git status --short` после создания файлов → три `??` строки: `docs/H-SCAN-HARNESSES-ОБЗОР-2026-11-28.md`, `evidence/H-SCAN-HARNESSES-backlog.json`, `harness/docs/ПЛАНЫ/H-SCAN-HARNESSES-ВНЕДРЕНИЕ.md` (REPORT.md записан после этого вывода).
8. Размеры артефактов: `wc -l` → `153` (обзор), `26` (план-док), `1` (canonical JSON бэклога), `180` итого.
9. Финальный контрольный прогон после правок отчёта: та же команда `pytest tests/ -q` →
   `......................... [100%]`, `25 passed in 1.31s`, RC=0; `grep -nE '^(AUTOPILOT_PACKAGE|AUTOPILOT_VERDICT|COMPLETION):' REPORT.md` →
   строки 3–5 с искомыми значениями; проверка на CJK-артефакты → `NO_CJK`.
10. Источники (URL → результат): `code.claude.com/docs/en/overview` и `/sub-agents.md` — получено; `raw.githubusercontent.com/openai/codex/main/README.md` — получено, `Apache-2.0 License`; `api.github.com/search/repositories?q=hermes+user:NousResearch` — `total_count: 35`, первый `hermes-agent`, `license MIT`; `docs.langchain.com/oss/python/deepagents/overview` — получено; `opencode.ai/docs/` и `/docs/agents/` — получено; `raw.../microsoft/autogen/main/README.md` — `status-archived`, `MIT`/`CC BY 4.0`; `raw.../crewAIInc/crewAI/main/README.md` — `License: MIT`; `raw.../langchain-ai/langgraph/main/README.md` — `MIT`; `raw.../huggingface/smolagents/main/README.md` — `Apache License 2.0`; `raw.../OpenHands/OpenHands/main/README.md` + `LICENSE` — `MIT © 2025 OpenHands contributors`; `raw.../Aider-AI/aider/main/README.md` + `LICENSE.txt` — `Apache License 2.0`; `raw.../NousResearch/hermes-agent/main/README.md` — получено (MIT).

## Что не вышло и почему

- **[Честное ограничение — лицензия OpenCode]:** `raw.githubusercontent.com/sst/opencode/main/README.md` и `packages/opencode/LICENSE` отдали 404. Факты по OpenCode взяты с официального `opencode.ai/docs/` и `/docs/agents/`; точную лицензию не подтвердил, поэтому в обзор записано « OSS, точная лицензия не подтверждена, код не копируется», а перенос кода не предлагается. На итог задания не влияет: задачи сформулированы как идеи/интерфейсы, не как копирование.
- **[Не дефект — нет живых вызовов моделей]:** задача исследовательская; платные/живые вызовы не нужны и не делались. Все числа выше — локальные команды этой сессии.
- **[Не отложенная работа — внедрение фич]:** в объём входило *предложить* задачи через plan-ingest, а не внедрять их; 15 задач зафиксированы в бэклоге с digest и готовы к приёму контроллером после gate. Ни один пункт не выкинут и не перенесён «на потом».
- **[Ревизия задания перед финалом]:** п. 1 DONE (§1 обзора, 11 источников), п. 2 DONE (§2–3 обзора, 15 паттернов с точками входа), п. 3 DONE (артефакт 153 строки), п. 4 DONE (реальный `plan ingest`, 18 пунктов, идемпотентность), п. 5 DONE (код не копировался, лицензии перечислены), п. 6 DONE (`25 passed` дважды), п. 7 DONE (этот отчёт с маркерами). `COMPLETION: DONE 7/7`.
- **[Границы]:** коммитов, слияний, деплоя, откатов не делалось. Ветка `main`/LIVE не изменялась; чужая работа в `REPORT.master-*`, `dontdo/`, `rooms/` не переписывалась.
