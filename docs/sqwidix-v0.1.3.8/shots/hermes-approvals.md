<!-- Источник: hermes-reverse/TOOLS.md (строки 183,222). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- Approvals: floors до bypass, manual/smart/off, human wait, silence is not consent -->

## 6. Approvals

### Порядок

Канонический combined guard (`tools/approval.py`):

1. container fast-path;
2. floors;
3. prepared approval reuse;
4. YOLO / `mode=off`;
5. permanent allowlist;
6. dangerous-pattern detection;
7. human decision.

Floors идут **до** любых bypass: hardline catastrophic commands, удаление running interpreter/venv, `sudo -S` password piping, user-defined `approvals.deny` globs. Hardline: `rm -rf /`, recursive system/home deletion, `mkfs`, raw-device `dd`/redirect, fork bomb, `kill -1`, shutdown/reboot, parser-limit/malformed payloads.

### Modes

- `manual` — человек;
- `smart` — guardian LLM: `APPROVE` (только эта операция), `DENY` (circuit breaker, default 3), `ESCALATE`/failure/empty → человек;
- `off` — без prompts, но floors остаются.

YOLO — отдельно: `HERMES_YOLO_MODE`, `/yolo`, launch flag; проверяется после floors.

### Human wait

Decision path: plugin transport → gateway round-trip → pending `/approve`/`/deny` → CLI prompt. Gateway wait:

- unique entry, coalescing identical concurrent requests;
- blocks ~1 s slices до `approvals.timeout` (default 300 s);
- fail closed on timeout/interrupt/withdrawn prompt;
- «silence is not consent»; explicit deny — hard halt.

`once/session/always` персистятся; `always` пишет `command_allowlist` и сверяется с on-disk edits (operator removal wins). Unattended contexts (`cron_mode`, `single_query_mode`, `unattended_mode`) не паркуют неотвечаемый prompt.

### Bypass/gates

- Docker без bind-mounted host paths и Modal/Daytona/Vercel skip command guards; Docker с host access — нет;
- MCP write-capable tools на `trust: untrusted` используют тот же human gate;
- `execute_code` получает whole-script approval в gateway/ask, но interactive local CLI полагается на per-call terminal guards; non-interactive local sessions auto-approve arbitrary Python.
