<!-- Источник: hermes-reverse/SECURITY.md (строки 139,168). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- Реестр рисков и рекомендации «если строить похожее» -->

## 11. Реестр рисков

| Риск | Уровень | Почему |
| --- | --- | --- |
| Prompt injection → terminal | критический | модель может выполнить команду от вашего UID; approvals не sandbox |
| API server в сеть + terminal | критический | RCE через агента; ключ = root |
| `approvals.mode=off`/`/yolo` на недоверенных входах | высокий | снимает recoverable prompts |
| Docker с host mounts/privileged/socket | высокий | изоляция деградирует до host |
| MCP `trust=full` + malicious server | высокий | tool может писать/читать; annotation spoof |
| `browser_exec` на недоверенном prompt'е | высокий | arbitrary host Python без terminal approval |
| Subagent с terminal | высокий | same credentials/workspace |
| `trusted_inbound` на chat platform | высокий | admits every sender |
| Broad `command_allowlist` glob | средний | over-approve |
| Pairing/allowlist union revocation | средний | revoke одной записи неполный |
| Restart dedupe gap | средний | replayed inbound can re-execute |
| Memory/skill poisoning | средний | threat scan + quarantine снижают, не устраняют |
| External memory redaction bypass via `data:` | низкий/средний | намеренный проход data URL |

## 12. Если строить похожее

1. **Sandbox — отдельно от approvals.** Terminal/exec должны жить в контейнере/VM без host mounts, docker socket, лишних capabilities и с egress allowlist. Approvals — UX, не граница.
2. **Один агент — один UID/профиль.** Не давайте разным пользователям/тенантам общий процесс с общими credentials.
3. **Fail closed на authority.** Default deny для gateway, API, MCP, plugins. Любой bypass — явный, логируемый, per-scope.
4. **Не auto-approve в non-interactive.** Cron/oneshot должны иметь `deny` по умолчанию для dangerous tools, а не наследовать interactive-политику.
5. **Capability-модель для плагинов.** Consent на установку, отдельный gate на каждый override, provenance и lock-файл.
6. **Egress-контроль.** Redaction — не замена network policy. Внешняя память/LLM не должны получать секреты, даже если prompt injection просит.
7. **Аудит.** Логируйте tool calls, approvals, admissions, delivery ledger, process registry. Без этого incident response невозможен.
8. **Не считайте subagent изоляцией.** Если нужна изоляция — отдельный процесс/контейнер с отдельными credentials.
9. **Пиновать зависимости.** Hermes делает это осознанно; supply chain — реальный вектор.
10. **Читать MIT-код — не то же самое, что доверять ему.** Любая копия/форк наследует и острые края.
