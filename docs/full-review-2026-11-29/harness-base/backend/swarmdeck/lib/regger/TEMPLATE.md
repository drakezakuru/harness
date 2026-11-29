# lib/regger — TEMPLATE: устройство типового автореггера

Шаблон по образцу `autoreg/github-register` (его код целиком сюда не копируется —
это эталон, смотреть в исходнике). Канон панелей и раскладки папок —
`docs/гайды/PANEL-SPEC.md`; прокси-зоны/ротация/sticky — `docs/гайды/ГАЙД-ПРОКСИ.md`.
Переиспользуемые библиотеки: `lib/mail/` (почта), `lib/captcha/` (Aliyun).

## Раскладка папок (канон PANEL-SPEC)

```
<service>-register/
  main.py              — тонкий CLI (аргументы: count, флаги капчи/прокси)
  core/
    config.py          — config.json + env-переопределения, DATA_DIR
    register.py        — сам флоу регистрации (форма → почта → код → submit)
    mail.py            — см. lib/mail (apimail catch-all)
    proxy.py           — разбор строк, ротация, ban-threshold (см. ниже)
    browser.py         — playwright-окно (канал, locale, геометрия)
    results.py         — запись accounts.jsonl/txt
    stats.py / usage.py — счётчики и дневной расход
    creds.py           — генерация логинов/паролей (prefix + rand)
  panel/
    server.py          — HTTP на python stdlib, БЕЗ новых зависимостей
    static/index.html  — вся панель одним файлом, vanilla JS, без CDN
  data/                — accounts.jsonl, cookies/, proxy_state.json, job.json
  docs/                — README.md, PROTOCOL.md (как регится), CAPTCHA.md
  tests/selfcheck.py   — офлайн-проверки (цель: 100+/0)
  config.example.json  — шаблон; боевой config.json рядом, в git не идёт
```

## Прокси-конфиг (секция config.json)

```json
{
  "proxies": ["http://user:pass@host:port"],
  "proxies_file": null,

  "brd_account": "hl_xxxxxxxx",
  "brd_gateway": "brd.superproxy.io:44445",
  "brd_proxy_type": "datacenter",
  "brd_session_len": 10,
  "brd_zones": [{"zone": "<зона>", "password": "<пароль зоны>"}],

  "mail_base": "https://apimail.drakezakuru.com",
  "mail_admin_key": "<admin-ключ apimail>",
  "mail_domain": "drakezakuru.com"
}
```

Креды Bright Data **не хардкодить** — единый источник
`autoreg/proxy/ПРОКСИ.json` (`providers.brightdata`); зоны подтягиваются из него
(панель прокси: `autoreg/proxy/start.sh` → 127.0.0.1:9916). Пароли зон — только
из источника, в примерах — плейсхолдеры.

## Ротация (образец — github-register/core/proxy.py)

Два источника по приоритету:

1. **BRD session-ротация** (`brd_zones`): фабрика свежих exit-IP через суффикс
   `-session-<rand10>` в логине — на каждый аккаунт своя сессия = свой IP.
   Работает для datacenter/residential зон; **ISP-зоны по сессиям НЕ ротируют**
   (1 зона = 1 статик IP). Порядок полей в логине важен: zone → country → session.
   В `-session-<метке>` дефис ломает авторизацию — только `a-z0-9`.
2. **Статический список** (`proxies` + `data/proxies.txt`, по строке
   `scheme://[user:pass@]host:port`).

Правила:

- **Один IP на всю цепочку аккаунта**: регистрация, подтверждение почты, первый
  логин и клейм ключа — через одну sticky-сессию. Три разных IP за 10 минут =
  профиль «обмен аккаунтами».
- **ban-threshold**: после 3 подряд банов (DataDome и т.п.) прокси временно
  выключается из ротации (`data/proxy_state.json`).
- **Маскирование в логах/UI**: `http://user:***@host:port` — сырая строка с
  паролем никуда не печатается (была утечка в старой панели github-register).
- Playwright хочет словарь `{server, username, password}`, requests — строку.

## Панель

По PANEL-SPEC: порт из реестра `autoreg/docs/PANEL-PORTS.md`, слушать **только
127.0.0.1**, единый набор API (`/api/summary`, `/api/accounts`, `/api/register`,
`/api/job`, `/api/job/stop`, `/api/captcha`, `/api/models`, `/api/logs`),
тёмная тема, вкладки Аккаунты · Ключи · Прокси · Модели · Капча · Использование ·
Логи, карточка «Ход прогона». Прокси-вкладка показывает masked-строки и
статистику банов.

## Почта

`lib/mail/`: `new_address()` → адрес на catch-all домене, `wait_code(addr,
sender_hint="<service>", since_ts=start)` → 6-значный код. `sender_hint`
обязателен (чужие письма с цифрами отсекаются), `since_ts` — чтобы не подхватить
вчерашний код.

## Минимальный чек-лист нового реггера

1. config.example.json по секции выше (без реальных секретов).
2. proxy.py: ротация + ban-threshold + mask().
3. mail.py из lib/mail (base/admin_key/domain — из config).
4. Флоу register.py: sticky-сессия на весь прогон одного аккаунта.
5. Панель по PANEL-SPEC (без новых зависимостей).
6. tests/selfcheck.py офлайн, запуск
   `env -u PYTHONHOME -u PYTHONPATH -u LD_LIBRARY_PATH python3 tests/selfcheck.py`.
