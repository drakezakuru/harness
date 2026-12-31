# P002 · Установка без сервера · 0.1.5.4 (кандидат)

[Глава 01](../unified-harness/releases/01.md#p002) · [Векторы](../unified-harness/VECTORS.csv) · [Тест установки](../../harness/tests/test_installed_package.py)

**A01, 2026-12-31.** База `63e262295989a719c9563d4e5c3af475687597ea` с verified P001. Linux x86_64, Python 3.14.6, pytest 9.2.0 в отдельном venv. Код продукта и упаковка не менялись. Реальный маршрут: `sqwidix.cli:main → _resolve_cli_config → choose_config → config.load` (TOML). `init` создаёт проект без исходного профиля, а отсутствие запрошенного плагина обрабатывается в `cli.py:2600` до обращения к серверу.

**Проверка.** Существующая проверка до дополнения — 1 passed за 20.87 с; проверяла два имени установленного CLI, но не паритет с исходниками. Вне checkout в пустом каталоге с отдельным HOME собраны копии `harness/{pyproject.toml,src,LICENSE,NOTICE}` как в [P001](../sqwidix-v0.1.5.3/WORK.md). `sqwidix-0.1.52-py3-none-any.whl`, SHA-256 `4328488ec2a082363745b65eb84853336ff938e693dc4be2f2b7072c14a21afb`. `python3 -I harness/packaging_checks/minimal_cli_wheel.py <wheel>` — OK. `python3 -I -m venv --without-pip "$V"`, `uv --offline --no-cache pip install --no-index --no-deps --python "$V/bin/python" <wheel>`: только sqwidix. Проверены происхождение импорта и non-editable установка.

```sh
SQWIDIX_INSTALLED_PYTHON="$V/bin/python" PYTHONPATH="$PWD/harness/src" "$TEST/bin/python" -m pytest -q -p no:cacheprovider harness/tests/test_installed_package.py::test_installed_core_cli_and_modules harness/tests/test_minimal_cli_wheel.py
python3 -I -B checks/direct_start.py "$V/bin/sqwidix"
```

- 6 passed за 36.43 с. Дочерний wheel без PYTHONPATH; checkout на том же интерпретаторе с `-I -S` и только `harness/src`. Совпала справка `run chat sessions surfaces doctor init status cancel plan`. В отдельных пустых HOME `init` создал конфиг и `work`; `server status --json` вернул `remote_plugin_unavailable`, код 4, подсказку `sqwidix[remote]`. Затем локальные `run --help` и `status --json` работают, сессий нет, путь проекта верен. Нет PostgreSQL, Electron, remote и живых провайдеров в этом сценарии.
- S на новом wheel: `90 != 179` → 4 unittest + 3 скрытых, 5 POST к loopback без ограничителей токенов; пустой stdin → 2. Без наблюдателя CLI 1027.13 мс, до независимой проверки включительно 1168.098 мс. С наблюдателем первый read 1746.434 мс, PSS процесса на чтении 43712 КиБ. Не сравнение производительности.
- Дополнительно 4 passed за 3.20 с: `test_cli_non_interactive.py::test_unattended_stops_on_approval_and_leaves_resumable_checkpoint`, `test_config_cli.py::test_bad_config_and_missing_session_exit_2`, `test_cli_project.py::test_relative_init_and_implicit_project_config` из `harness/tests`. Ошибка пробы `status --last`: это не флаг status, для текущего проекта используется `status --json`.
- [Матрица](../unified-harness/MATRIX.md): сверены строки 395–402 и 548–562 двух локальных описаний поведения. У TV-CLI-02 и TV-CLI-15 проверены только принятые локальные аналоги помощи и явного отказа, не паритет с River. Остальные 21 чужих контракта отмечены `different`/`na` с индивидуальным основанием, не засчитаны как успех. Код извне не переносился.
- Откат в копии: 263 члена архивов с P001 совпали по именам и содержимому, возврат к предыдущему venv дал ту же справку `run`. Полный CI, backend-часть `scripts/test-installed-wheel.sh`, серверы и релиз не запускались.
