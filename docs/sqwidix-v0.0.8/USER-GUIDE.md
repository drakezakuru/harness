# Sqwidix 0.0.8 — установка, обновление и новые возможности (черновик)

## Установка

Используйте установщик своей архитектуры (`x64` или `arm64`). Пакет `.deb` устанавливается и на Ubuntu 24.04+ (с профилем AppArmor `/etc/apparmor.d/sqwidix-tauri`), и на Ubuntu 22.04 / Debian 12 (без ошибки AppArmor 3.x в `postinst`/`prerm`).

Перед запуском проверьте `SHA256SUMS` и Sigstore bundle:

```bash
sha256sum --check SHA256SUMS
cosign verify-blob --bundle SHA256SUMS.sigstore.json \
  --certificate-identity "https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/tags/v0.0.8" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com SHA256SUMS
```

## Обновление с 0.0.5 / 0.0.7

1. Закройте Sqwidix.
2. Установите `.deb` `0.0.8` поверх установленного пакета (`sudo apt-get install -y ./Sqwidix-0.0.8-linux-<arch>.deb`).
3. Откройте приложение: проект, настройки модели, ключи `0600` и статус проверки сохраняются.

## Что нового в 0.0.8 (план)

- **Отказоустойчивость и диагностика в Desktop (`V8-P3`):** настройка `[model.fallback]` и окна ожидания `wait_window_s` прямо из интерфейса Settings, отображение ретраев провайдера (`waiting_model`), работы дочерних субагентов, итогового `summary`/`limitations` в карточке статуса и точных сообщений об ошибках (`401`/`403` vs `503` строгий бюджет).
- **Бенчмарк `[model.mini]` (`V8-P2`):** сравнительные замеры профилей на `free/deepseek/deepseek-v4.1-flash-1017:free` (см. [PLAN.md](./PLAN.md)).
- Базовые инструкции по CLI, `0600`-ключам, `--auto-mode`, rewind и экспорту см. в [USER-GUIDE v0.0.7](../sqwidix-v0.0.7/USER-GUIDE.md).
