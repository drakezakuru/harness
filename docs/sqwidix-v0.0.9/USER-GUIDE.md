# Sqwidix 0.0.9 — установка, обновление и новые возможности

## Установка

Используйте установщик своей архитектуры (`x64` или `arm64`). Перед запуском проверьте `SHA256SUMS` и Sigstore bundle:

```bash
sha256sum --check SHA256SUMS
cosign verify-blob --bundle SHA256SUMS.sigstore.json \
  --certificate-identity "https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/tags/v0.0.9" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com SHA256SUMS
```

## Обновление с 0.0.8

1. Закройте Sqwidix.
2. Установите `.deb` `0.0.9` поверх установленного пакета (`sudo apt-get install -y ./Sqwidix-0.0.9-linux-<arch>.deb`).
3. Откройте приложение: проект, настройки модели, ключи `0600` и статус проверки сохраняются.

## Что нового в 0.0.9

- **Ноль исключений в `server-and-pg` (`V9-P0`):** устранены все 7 предсуществующих исключений (включая `steer_applied` дедупликацию, `sync download --staging-id` `reuse_existing=True`, бюджетный тест и чистку `test_harness_autopilot_status.py`); `35/35` файлов (`744` тестов) проходят с `0` deselected и `0` skips.
- **Паритет Tauri ↔ Electron (`V9-P0`):** портирован `executeFlow` (`FlowUpload`, `FlowDownload`, `FlowRun`) в `bridge.rs`, добавлен инкремент `model_revision`, валидация до записи ключа и кросс-платформенный `model_probe`.
- **Устойчивость к reasoning-моделям и честный `usage` (`V9-P1`):** `parse_action` вырезает `<think>...</think>` и извлекает fenced JSON, `HttpModel._complete` задаёт `max_tokens=8192` с fallback-извлечением JSON из `reasoning`, а `Report`/`cli.py`/`client_session.py` передают полный `usage` (включая `turn.failed`).
- **Субагенты и `model_orchestrator` (`V9-P2`):** добавлен `model_orchestrator.py` с тирингом сложности в `AgentLoop`, параметры `spawn(model, worktree)` с изоляцией через `plan_worktree`, per-child handle API (`child_status`/`cancel_child`/`wait_child`) и расширение `SERVER_ROLES` (`reviewer`, `implementer`, `qa-engineer`, `security-auditor`, `finder`).
- **Реальные бенчмарки (`V9-P3`):** канонические промпты (`Pelican SVG`, `Ogre`, `analog_clock`) и сценарии `checks/*.py` зафиксированы в [BENCHMARK-RESULTS.md](./BENCHMARK-RESULTS.md).
- Базовые инструкции см. в [USER-GUIDE v0.0.8](../sqwidix-v0.0.8/USER-GUIDE.md).
