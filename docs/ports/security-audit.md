# Security Audit Report (`docs/ports/security-audit.md`)

Объект аудита: `harness-app/src-tauri/src/{bridge.rs,guard.rs,runner.rs}` и `harness/src/harness/memory_runtime.py`.

## 1. Результаты аудита Rust-моста (`harness-app/src-tauri/src/`)

| Компонент | Проверка | Статус | Детали |
|---|---|---|---|
| `bridge.rs` + `runner.rs` | Передача секретов (`HARNESS_OWNER_PASSWORD`) | OK | Пароль передаётся через `env` (`cmd.envs(env)`), никогда не попадает в `argv`. |
| `guard.rs` | Валидация папок и исключение секретов | OK | `assert_bound_folder` отклоняет относительные пути, отсутствующие каталоги и symlink'и; `is_excluded` блокирует `.env`, `.session`, `id_rsa`, `id_ed25519`, `known_hosts`, `credentials.json`, `.git`, `node_modules`. |
| `guard.rs` | Проверка SSH-цели | OK | `assert_pinned_target` требует валидный hostname и `SHA256:...` fingerprint. |
| `runner.rs` | Утечка секретов в `stderr_tail` и ошибках | **Исправлено** | Добавлен `redact_secrets` / `redact_with_env` для `gh[opsu]_`, `sk-`, `Bearer `, `HARNESS_OWNER_PASSWORD=...` и точного значения `HARNESS_OWNER_PASSWORD` из `env` в `stderr_tail` и `BridgeError.message`. |

## 2. Quote-Verified Memory (`harness/src/harness/memory_runtime.py`)
- Добавлен метод `MemoryRuntime.save_verified_fact(text, quote=..., source_ref=..., sources=...)`:
  - Отклоняет факты без `source_ref` или с цитатой короче 8 символов.
  - Отклоняет факты/цитаты, содержащие секреты (`redact(text) != text`).
  - При передаче `sources` требует точного вхождения `quote` в один из реальных источников разговора.

## 3. Проверка
- `cargo test` (`runner::tests::redacts_tokens_and_owner_password_from_stderr_and_errors`, `guard::tests::*`, `bridge::tests::*`).
- `pytest` (`harness/tests/test_hooks_and_skills.py` / quote-verified memory tests).
