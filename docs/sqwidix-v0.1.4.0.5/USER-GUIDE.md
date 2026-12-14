# Руководство пользователя Sqwidix v0.1.4.0.5 (`0.1.9`)

В релизе `v0.1.4.0.5` (внутренняя версия `0.1.9`) добавлены тонкая web-поверхность наблюдения с безопасной аутентификацией (`sqwidix-remote`) и вкладки осмотра разговора с настраиваемым разделением панелей в Desktop/Studio UI.

## 1. Тонкий web-шлюз наблюдения (`S138-05`, `S138-06`)

При установленном `sqwidix-remote` доступна команда запуска тонкого web-шлюза наблюдения (только `status`, `review` и лёгкий `steer` — без чата и без операций записи файлов/выполнения команд):

```bash
sqwidix web --host 127.0.0.1 --port 0 --once-info
```

### Основные гарантии безопасности и потока
- **Отказ от wildcard-bind**: адреса `0.0.0.0`, `::`, `*` отклоняются немедленно до открытия сокета.
- **Токен → подписанная cookie и pairing**:
  - стартовый одноразовый токен `?token=...` обменивается на HMAC-подписанную `HttpOnly; SameSite=Lax` cookie (`Secure` добавляется автоматически на HTTPS / доверенном прокси) с зачисткой URL;
  - для подключения второго браузера используется одноразовый короткий pairing-код (`/api/pair/create` → `/api/pair/redeem`) с ограничением попыток (`429`);
  - строгий `Host`/`Origin` fence отклоняет `Origin: null`, чужие источники и подмену `Host`.
- **SSE и WebSocket с курсором `(epoch, seq)`**:
  - `GET /api/stream` (SSE с `Last-Event-ID` / `?after=`) и `GET /api/ws` (RFC 6455 WebSocket) отдают replay из ограниченного кольца событий;
  - при смене эпохи или выходе курсора за `truncation_watermark` клиент получает явное событие `resync_required` / `truncated`.

## 2. Вкладки осмотра разговора и split-разделитель (`S134-15`)

В инспекторе Desktop/Studio появилась вкладка **«Материалы»** (`Materials`):
- 8 строго read-only вкладок с навигацией клавиатурой (`ArrowLeft`/`ArrowRight`/`Home`/`End`): `Files`, `Commits`, `Planner`, `Terminal`, `Browser`, `Usage`, `Project`, `Tasklist`.
- Разделитель панелей поддерживает перетаскивание указателем и клавиатуру (`ArrowLeft`/`ArrowRight`, `Shift+Arrow`, `Home`/`End`, `Enter` для сброса) с ограничением ширины (`30%`–`65%`) и компактным overlay-режимом на узких экранах.

## См. также

- [PLAN.md](./PLAN.md)
- [PHASES.md](./PHASES.md)
- [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md)
- [WORK.md](./WORK.md)
