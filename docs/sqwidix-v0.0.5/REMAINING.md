# Sqwidix v0.0.5 — что осталось доделать

**Состояние на 2026-12-05 17:50 UTC.** Артефакты 0.0.5 собраны и проверены; релиз **не выпущен** и заблокирован пунктами ниже. Ветка `v0.0.5-work`, HEAD `4557bdb`, worktree `/home/deck/.cache/sqwidix-v005/work`. Полные факты — [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md).

## Готово (не переделывать)

- Fast-path влит и измерен: native export 0.230→0.104 с, rewind 0.221→0.097 с; QEMU TCG 3.220→1.519 и 3.194→1.490 с; N=10+10 в каждой среде.
- Один источник `harness/src/harness/live_provider.py`; drift-тест 9/9.
- Совместимость 0.0.2–0.0.4: 16 тестов; upgrade 0.0.4→0.0.5 с реальным rewind на чистой Ubuntu; удаление сохраняет данные.
- x64 и arm64: DEB, Electron-DEB, AppImage, run.sh, по 3 SPDX; 14-строчный `SHA256SUMS` — `14/14 OK`; подпись key-based — `Verified OK`, Rekor logIndex `4273548173`.
- Регрессии: offline Python 2393 passed, wheel 5/5, Vitest 411, Rust 27, 4 guard зелёные.
- Live прошёл: `1 passed`, 80.34 с, `status=0`, 15:41:33 UTC.

## P0 — блокирует релиз

### 1. Человеческий проход WS6 (named-оператор, не агент)

Агентский прогон его не заменяет. Гость подготовлен: 0.0.5 установлен, проект `/home/tester/Documents/Sqwidix-demo`, ключ только read-only 9p `/mnt/provider/zakapi.key` (`0600`), скриншот стартового экрана — `proof/ws6-guest-gui-0.0.5.png`.

Пройти глазами и записать UTC + ID цикла + SHA файлов:

1. install (уже стоит) → выбрать папку `Documents/Sqwidix-demo`;
2. выбрать ключ `/mnt/provider/zakapi.key`, нажать Test, затем Save;
3. отправить задачу, дождаться плана и подтвердить его;
4. пройти три подтверждения инструментов;
5. rewind на запись #2 и убедиться в содержимом файла;
6. экспорт JSON и Markdown;
7. диагностика;
8. удаление через GUI (если диалог не выходит — `dpkg -r` как запасной путь, отметить фактический).

### 2. Сбои провайдера глазами пользователя — **автоматизированно в GUI (19:30 UTC)**

Проверено в установленном GUI на `amazon-kokoleka` (`~/sqwidix-v005/logs/gui-gates-005.txt`): 429, 502, 401 (отозванный ключ), timeout и отсутствующий ключ показывают понятный текст и действие, SHA-256 `message.txt` (`f2fd5b40…`) не меняется, ложного «успеха» нет.

### 3. Стресс экспорта и rewind на реальном железе — **пройдено (19:30 UTC)**

На `amazon-kokoleka` (извлечённый `Sqwidix-0.0.5-linux-x64.deb`): 10× JSON (p50 619 мс, max 704 мс), 10× Markdown (p50 639 мс, max 665 мс), 10× `rewind-points` (p50 500 мс, max 687 мс); ошибок `CLI exceeded its deadline` — **0**.

### 4. Холодный старт — **пройдено (19:27–19:30 UTC)**

На `amazon-kokoleka` (`0.0.5` DEB): 352 мс до готовности моста, `sidecar unavailable` нет, полный цикл + закрытие + resume из чекпоинта прошли (`scripts/test-e2e-tauri.mjs`). Для медленного железа/TCG остаётся ручная проверка в WS6.

## P1 — нужно решение владельца

### 5. Push ветки `v0.0.5-work`

Без push невозможны:

- **keyless Sigstore**: нужна OIDC-идентичность GitHub Actions. Сейчас подпись key-based; keyless в workflow `release-desktop.yml` готов, но не запускался.
- **nightly dispatch на ветке 0.0.5**: workflow уже переключён на `v0.0.5-work` (коммит `97a53b0`), запуск требует push.
- **сборка/подпись через CI**: локальные артефакты собраны на `amazon-kokoleka`; релизный workflow не выполнялся.

### 6. Тег и релиз

Только по отдельному разрешению. До этого: прогнать `release-desktop.yml` на финальном SHA, сверить 14 строк манифеста с CI-артефактами, приложить ACCEPTANCE-EVIDENCE и USER-GUIDE 0.0.5 к release notes.

### 7. arm64: установка на реальном arm-хосте

Сейчас только сборка/упаковка/имена/SPDX. Установка и запуск на arm64 не выполнялись; в release notes писать «собран, не установлен».

## P2 — гигиена

- `0.0.5-dev` как отдельная сборка **не нужна**: WS1/WS3 проверены на финальном коде `0.0.5`.
- Копирование `~/sqwidix-v005/out` и `~/sqwidix-v005/proof` с VPS в долговременное локальное хранилище (`/home/deck/.local/share/sqwidix-v005-archive/`) — запущено/выполняется.
- `USER-GUIDE.md` 0.0.5 существует в docs, но не опубликован на релизной странице (публикация = после push).
- Гостевой QEMU-контейнер `sqwidix-p3-manual-wdYUSYq1` проверен (`Up`, `sqwidix 0.0.5` установлен, `/mnt/provider/zakapi.key` `0600`).

## Быстрые команды

```bash
# VPS
ssh amazon-kokoleka
ls ~/sqwidix-v005/out ~/sqwidix-v005/proof
cd ~/sqwidix-v005/out && sha256sum -c SHA256SUMS
COSIGN_PASSWORD="" /tmp/cosign verify-blob --key /tmp/cosign.pub \
  --bundle SHA256SUMS.sigstore.json SHA256SUMS

# гость (через VPS)
ssh -i ~/sqwidix-v004.K8CshT/p3-manual-desktop.wdYUSYq1/guest-proof \
  -p 16081 proof@127.0.0.1
# в госте: /usr/bin/sqwidix-desktop, ключ /mnt/provider/zakapi.key
```

## Инварианты, которые нельзя нарушать

- Секреты только `0600`, значения не печатать.
- Sandbox не ослаблять; `--no-sandbox` и опасные WebKit-env → отказ запуска.
- Полные прогоны — только на `amazon-kokoleka`.
- Push/tag/release — только по отдельному разрешению владельца.
- После правок — 4 guard зелёные (`check-docs`, `secret_scan`, `rename_guard`, `gen_secret_paths --check`).
