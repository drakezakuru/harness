# lib/mail — чтение писем catch-all ящика через apimail (drakezakuru.com)

Импортировано 2026-10-15 из `autoreg/deepseek-register/core/mail.py`
(справочная копия; боевая версия — в исходном реггере).

## Что это

Catch-all почтовый домен: **любой** адрес `@drakezakuru.com` принимается без
регистрации ящика, пароль не нужен. Чтение — через admin API. Используется
реггерами для приёма кодов подтверждения (deepseek и др.).

## Эндпоинт и заголовки

```
GET {MAIL_BASE}/admin/mails?address=<addr>&limit=N&offset=0
```

- `MAIL_BASE` по умолчанию `https://apimail.drakezakuru.com`
- Заголовки **обязательны оба**:
  - `x-admin-auth: <MAIL_ADMIN_KEY>` — admin-ключ (живой ключ лежит в
    `autoreg/deepseek-register/core/config.py` и в config.json реггеров;
    сюда НЕ копировался);
  - `User-Agent: curl/8.5.0` — сервер **403-ит любой другой UA** (жёстко
    прошито в коде как `MAIL_UA`).
- Ответ: `{"results": [{"id", "raw" (MIME-письмо целиком), ...}]}`.

## Использование

```python
from lib.mail.mail import MailClient

mc = MailClient(base=..., admin_key=..., domain=...)   # или из config реггера
addr = mc.new_address()                                 # ds<rand10>@drakezakuru.com
code, subj, mail_id = mc.wait_code(addr, sender_hint="deepseek",
                                   timeout=180, poll=5, since_ts=started_at)
```

`mail.py` импортирует `from . import config` (deepseek-register) — при встройке
в swarmdeck либо передать `base/admin_key/domain` явно в конструктор, либо
завести свой модуль конфига с `MAIL_BASE` / `MAIL_ADMIN_KEY` / `MAIL_DOMAIN`.

## Разбор письма и грабля quoted-printable

`parse_code_from_raw(raw, sender_hint, since_ts)`:

- Письмо приходит как **сырой MIME**; код ищется регэкспом `(?<!\d)\d{6}(?!\d)`
  только в `text/plain` / `text/html` частях.
- **Обязательно `part.get_payload(decode=True)`** — тела часто идут в
  `Content-Transfer-Encoding: quoted-printable`: не-ASCII байты идут как `=3D`
  и т.п., а длинные строки режутся мягкими переносами `=\r\n`. Если грепать код
  по сырому телу без декодирования, шестизначный код может оказаться разорван
  переносом (`12345=\r\n6`) и регэксп его не найдёт. `decode=True` снимает и
  `=XX`- escapes, и мягкие переносы.
- `sender_hint` фильтрует по From+Subject (иначе чужая рассылка с «кодом»
  даст ложное срабатывание — проверено selfcheck-ом deepseek-register).
- `since_ts` отсекает письма старее старта регистрации (Date − 60s), чтобы не
  подхватить вчерашний код от прошлого прогона на тот же адрес.
- `wait_code` ходит поллингом (`poll` сек, дефолт 5; таймаут 180 с), каждое
  письмо разбирается один раз (seen по `id`).

Зависимости: только `requests`.
