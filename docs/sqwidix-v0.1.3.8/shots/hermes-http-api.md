<!-- Источник: hermes-reverse/GATEWAY.md (строки 236,286). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- HTTP API: OpenAI Chat Completions/Responses, /v1/runs, auth >=16 chars -->

## 9. HTTP API server

`APIServerAdapter` — aiohttp adapter. `connect()` отказывается стартовать без strong API key:

- `_api_key_passes_startup_guard`: ≥16 chars, fail-closed;
- middleware: config/profile/CORS/body-limit/security;
- routes, plugin handlers, site start, orphan-run sweeps.

### Routes

- health/readiness, `/v1/models`, capabilities, skills/toolsets;
- `/api/sessions*`: list/create/get/patch/delete/messages/fork/chat/chat-stream/model;
- `/v1/chat/completions`;
- `/v1/responses` (+ GET/DELETE by id);
- `/api/platforms/{platform}/events`;
- cron jobs, room grants;
- `/v1/runs`: POST run, GET status, GET events, approval, clarify, steer, resolve-unknown, stop.

### Auth

`_check_auth`: `Authorization: Bearer`, `hmac.compare_digest`. No-key разрешён только на default listener для тестов; named profiles fail closed. `_require_auth` и `_admit_api_agent_request` резервируют drain-visible work slot до первого await. Platform callbacks **не** API-key-authenticated: они вызывают adapter's own `verify_http_event_request` и fail closed.

### OpenAI Chat Completions

- parse messages; system + prior turns → history, last user → prompt;
- `X-Hermes-Session-Key` scopes memory;
- `X-Hermes-Session-Id` continues session и **403 без API key**;
- иначе fingerprint-derived session id;
- stream — SSE `chat.completion.chunk`, `hermes.tool.progress`, `hermes.status`, `approval.request`, `reasoning_content`, usage, `[DONE]`;
- non-stream — `chat.completion`, `X-Hermes-Session-Id`, `X-Hermes-Completed/Partial/Error`, 502 OpenAI error envelope on hard failure.

### Responses API

- `input`, `instructions`, `previous_response_id` xor `conversation`, `store`, `stream`;
- history — из `ResponseStore`, output items — только current turn;
- durable idempotency по principal+key, bound to session admission;
- SSE canonical `response.*` events с monotonic `sequence_number`, 50 ms text batching, reasoning/tool/commentary items.

`ResponseStore` — SQLite: bodies, chained history, conversation pointers, request keys/fingerprints, admission bindings, output order. Bodies LRU-bounded, idempotency identities outlive; file 0600. Loop-side reads/writes через `off_loop`, чтобы history fsync не stall'ил loop.

### `/v1/runs`

Async control plane:

- POST returns `run_id` immediately;
- admission может идти через session authority;
- events SSE with `Last-Event-ID`/`last_seq`, replay ring, truncation marker, keepalives, terminal frame;
- approvals/clarify/steer/stop mapped;
- concurrency cap → 429.

WebSocket в этом adapter'е **нет**: `send()` intentionally unusable; session WebSocket обслуживает gateway/TUI listener.
