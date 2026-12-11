<!-- Источник: hermes-reverse/AGENT_LOOP.md (строки 11,42). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- Условие цикла, max_iterations, iteration_budget, grace-call, tool round -->

## 2. Условие цикла

```python
while _prelude_action != "break" and (
    (s.api_call_count < agent.max_iterations and agent.iteration_budget.remaining > 0)
    or agent._budget_grace_call
):
```

`max_iterations` — жёсткий предел числа API-вызовов; `iteration_budget` — отдельный budget (может быть израсходован tool'ами); `_budget_grace_call` даёт один дополнительный вызов для корректной финализации. Внутри каждой итерации:

1. `begin_iteration` — pending redirect, interrupt check, review-input budget, `api_call_count += 1`, consume iteration budget.
2. `prepare_iteration` — `agent:step` callback, drain `/steer`, budget warnings, ремонт tool-аргументов, нейтрализация «interrupt ghost», восстановление role alternation.
3. `assemble_api_request` — сборка сообщений, tool schemas, prompt-cache markers.
4. `run_preflight_gate` — compression и проверки, которые могут перезапустить итерацию.
5. `announce_api_call`.
6. `_run_api_retry_loop` — guard → build → call → check, с обработкой interrupt/error.
7. `normalize_model_response`.
8. Ветка: tool calls → `run_tool_round`; иначе → `finish_text_response`.

## 3. Tool round

`run_tool_round` (`agent/turn_tool_round.py:49`):

- `validate_tool_calls` ремонтирует имена, делает ID уникальными, расширяет локальные батчи, дедуплицирует и ограничивает количество;
- assistant row с `tool_calls` **сначала персистится**, затем выполняется;
- `agent._execute_tool_calls` делит батч на parallel-safe сегменты и sequential barriers;
- каждый вызов идёт через `invoke_tool`/`handle_function_call`;
- результаты добавляются как `role:"tool"` с `tool_call_id`;
- после результатов: guardrail halt, проверка persistence failure, `compress_after_tool_results`, `continue`.

Если каноническая запись assistant row не удалась, turn завершается — side effects не выполняются. Если запись tool result не удалась после выполнения, side effect уже произошёл; это осознанный компромисс.
