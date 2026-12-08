# Sqwidix 0.1.0

## Установка и обновление

Скачайте `SHA256SUMS`, `SHA256SUMS.sigstore.json` и файлы, перечисленные в `SHA256SUMS`, в один каталог. Проверьте их перед установкой.

```bash
sha256sum --check SHA256SUMS
cosign verify-blob --bundle SHA256SUMS.sigstore.json \
  --certificate-identity 'https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/tags/v0.1.0' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com SHA256SUMS
```

Для обновления закройте Sqwidix и установите `.deb` для своей архитектуры (`x64` или `arm64`) поверх предыдущей версии. Например, для `x64` выполните `sudo apt-get install ./Sqwidix-0.1.0-linux-x64.deb`. Пакеты с `Electron` в имени содержат клиент Electron. Для AppImage используйте прилагаемый `-run.sh` той же архитектуры.

## Подключение модели

В настройках Desktop выберите пресет, укажите Model ID и нажмите «Проверить модель». Параметры ожидания, резервной модели и отдельного ключа находятся в разделе «Дополнительно / Надёжность».

В CLI запустите команды из каталога проекта. Подставьте адрес своего OpenAI-совместимого API и Model ID из его каталога.

```bash
sqwidix init --model-url 'http://127.0.0.1:12040/v1' --model 'local'
sqwidix doctor --offline
sqwidix run --offline 'Покажи структуру проекта'
```

Если провайдер требует ключ, передайте в `sqwidix init` параметр `--model-key-file` с путём к файлу вне проекта. У файла должны быть права `0600` и строка `SQWIDIX_API_KEY=` со значением ключа. Локальный `run` по умолчанию использует режим `careful` и 15-секундное окно ожидания при временном отказе модели. Прежние команды `sqwidix local` заменены командами `sqwidix init`, `sqwidix doctor --offline` и `sqwidix run --offline`.

Обозреватель Desktop показывает записи из `.harness/hooks.json`. Для выполнения пользовательского хука нужна явная регистрация через `HookEngine`.
