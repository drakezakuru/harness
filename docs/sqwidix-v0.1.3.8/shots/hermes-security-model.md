<!-- Источник: hermes-reverse/SECURITY.md (строки 5,23). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- Модель доверия: локальный агент с полномочиями пользователя, не sandbox -->

## 1. Главное

Hermes — **локальный агент с полномочиями пользователя**, а не sandbox. Approvals, path guards, allowlists и redaction — defense-in-depth. Если модель или prompt injection получает доступ к `terminal`, `execute_code` или `browser_exec`, она действует от того же OS-пользователя, с теми же credentials и доступом к сети, что и процесс Hermes.

Это не баг конкретной реализации: так задумано. Но при оценке рисков нельзя считать «tool approval» границей изоляции.

## 2. Границы доверия

| Граница | Что защищает | Чем не является |
| --- | --- | --- |
| Tool approval | опасные команды, writes, MCP writes | sandbox; floors можно обойти только специально, но recoverable prompts отключаемы |
| File path guards | чтение/запись вне workspace, credential stores | защита от `terminal`/`execute_code`, которые могут читать те же файлы |
| Workspace root | случайные path escape | chroot/namespace |
| Docker backend | изоляция command execution | полноценная изоляция при host mounts/privileged/socket |
| Subagent | отдельный conversation/toolset | отдельный OS-процесс/пользователь |
| Plugin capability | доступ к override/config | sandbox для кода плагина |
| Gateway authz/pairing | кто может говорить с ботом | защита от prompt injection внутри разрешённого чата |
| API key | доступ к HTTP API | защита от RCE, если API смотрит в сеть и включён terminal |
| Secret redaction | egress в external memory | защита от чтения секретов локальными tools |
