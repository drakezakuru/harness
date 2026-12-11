<!-- Источник: hermes-reverse/AGENT_LOOP.md (строки 109,127). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- Retry/fallback/rate limit: 3 ретрая, классификатор, circuit breakers -->

## 7. Retry, fallback, rate limit

- `_api_max_retries` по умолчанию 3; на каждой итерации `retry_count` сбрасывается.
- Ошибки классифицируются в `ClassifiedError`/`FailoverReason` (`agent/error_classifier.py`) с hints: `retryable`, `should_compress`, `should_rotate_credential`, `should_fallback`.
- `handle_api_error` (`agent/turn_api_error.py`) делает pre-classification recovery, credential-pool rotation, route classified error, overflow recovery, затем terminal/backoff.
- Terminal: non-retryable 4xx, local validation bug, billing 402, exhausted retries.
- Backoff — jittered exponential.
- Fallback chain `try_activate_fallback` (`agent/chat_completion_helpers.py`) перебиндит client/model/provider, переписывает prompt identity, arms primary cooldown, сбрасывает stale streak. Все callers выставляют `restart_with_rebuilt_messages` и выходят из retry loop, чтобы preflight пересобрал окно под fallback.
- Eager fallback — для rate-limit/billing и transport failures после 2 retry.
- Circuit breakers: primary cooldown по `reset_at` или 60s→4h; credential pool rotation на 401/403/429/402/entitlement; stale-stream breaker — 5 подряд stale attempts → abort.

## 8. Interrupt / steer / redirect

`InterruptControlMixin` (`agent/interrupt_control.py`): `interrupt`, `clear_interrupt`, `steer`, `redirect`.

- Mid-call interrupt → `InterruptedError`; `handle_api_interrupt` либо рестартит с corrected messages (pending redirect), либо сохраняет partial streamed text как финальный ответ, либо возвращает synthetic «Operation interrupted…».
- Tool executor проверяет interrupt перед каждым call и синтезирует skipped-result rows.
- `hard_interrupt` также отменяет compression через commit fence.
- Steering вставляется после новейшего tool row; redirect переписывает turn.
