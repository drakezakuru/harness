# lib/captcha — минт `captcha_verify_param` для Aliyun Captcha 2.0 (сцена z.ai)

Импортировано 2026-10-15 из autoreg (источники: `autoreg/zai-register/zai/`,
`autoreg/Zcode2Api/data/captcha_node/`). Это **справочная копия** для встройки
в swarmdeck; боевые версии живут в исходных папках. Грабли собраны из
`autoreg/zai-register/docs/ПРОДОЛЖИТЬ-ALIYUN.md`.

## Что лежит

| Файл | Откуда | Что делает |
|---|---|---|
| `solver.js` + `package.json` | `Zcode2Api/data/captcha_node/` | **Основной бэкенд минта.** Node + happy-dom: доводит device-VM Aliyun (FeiLin/pe.*) до конца на реальном origin и забирает param из `success(...)` самого SDK. Печатает `VERIFY_PARAM=<param>` и выходит. |
| `aliyun_solver.py` | `zai-register/zai/` | Python-обвязка: `mint_via_node()` (запуск solver.js, разбор `VERIFY_PARAM=`, отбраковка деградированного param), `live_captcha_cfg()` (живые scene/prefix/region из `client/configs`, кэш 5 мин), свой headless-солвер `solve_aliyun()` (фолбэк), `param_is_strong()`, `build_override_js()`. |
| `slider_solver.py` | `zai-register/zai/` | Ин-пейдж автосолвер слайдера на живой странице: детект выемки по АССЕТАМ виджета (`#aliyunCaptcha-img` фон, `#aliyunCaptcha-puzzle` кусок — НЕ скриншоты), ballistic overshoot-драг, калибровка по человеческому драгу. Зависит от `aliyun_solver` (`from . import aliyun_solver`) — при встройке оба модуля должны лежать в одном пакете. |

## Как минтится param

```bash
node solver.js <scene> <region> <prefix>   # → stdout: VERIFY_PARAM=<base64>
```

Из Python — `aliyun_solver.mint_via_node(scene_id, prefix, region, ...)`:
запускает solver.js субпроцессом с **вычищенным окружением** (выкидывает
`http_proxy`/`https_proxy`/`SSL_CERT_FILE`/`NODE_TLS_REJECT_UNAUTHORIZED` и пр. —
минт идёт напрямую с этого хоста), читает строку `VERIFY_PARAM=`, валидирует
`param_is_strong()` (base64-JSON с `securityToken ≥ 50 симв.` и `certifyId`;
деградированный param без securityToken апстрим отвечает 3007 — не принимаем).

Формат param (проверен по SDK и мосту): `btoa(JSON.stringify({certifyId,
sceneId, isSign: true, securityToken}))` — компактный JSON без пробелов.

scene/prefix/region живут на сервере и **меняются без предупреждения**
(08.10: region cn → sgp, минт со старым регионом → F001). Брать живые через
`live_captcha_cfg()` из `https://zcode.z.ai/api/v1/client/configs?app_version=3.15.1`
(кэш 5 мин); жёсткие значения — только фолбэк.

## Зависимости

```bash
cd <папка с solver.js>   # в оригинале: autoreg/Zcode2Api/data/captcha_node
npm install              # happy-dom ^20.14.0, undici ^8.10.2
```

`node_modules` сюда НЕ копировался — ставится локально. `solver.js` обязан
лежать рядом с установленными зависимостями (require happy-dom по относительному
резолву). Node: проверен на 26-ой линейке; важно использовать `Window` (не
`GlobalWindow`) — иначе `<script>` в госте молча не исполняется.

Python-часть: `playwright` (chromium), `cv2` (opencv), `numpy`; опционально
`onnxruntime` + модель `aliyun_best.onnx` (лежит в `autoreg/zai-register/zai/`,
сюда не копировалась — без неё детектор выемки честно уходит в cv2-фолбэк).

## Грабли (набито живыми прогонами 08–10.10)

1. **Хук подмены — только ПУСТОГО param.** `build_override_js()` патчит
   `fetch`/`XMLHttpRequest.send` и подставляет наш минт в `/auths/signin|signup`
   **только если `captcha_verify_param` у страницы пустой**. Свой валидный param
   страницы подменять нельзя: он привязан к её device/сессии, наш — к чужому;
   подмена валидного ломает логин (живьём: 5 отказов подряд, капча возвращается).
2. **pe-stall → немедленный ретрай.** solver.js exit code 2 = pe-VM встала на
   старте (штатно). Внутри: два сталла подряд на одном URL выкидывают его из
   кэша (`~/.zcode-captcha-cdn-cache`), следующий процесс тянет свежий bytecode.
   Снаружи: `mint_via_node(attempts=2+)` — ретрай сразу, это норма, не ошибка.
3. **На странице логина подстановка param капчу не обходит.** z.ai не отправляет
   `signin`, пока её собственный виджет не пройден («Please complete the
   verification first»), `param_injected = 0`. Подстановка работает там, где
   страница запрос сама шлёт (регистрация/клейм), либо виджет уходит в тихий
   TRACELESS. Для логина — ин-пейдж автосолвер (`slider_solver`), руки — фолбэк.
4. **Свой headless-минт (`solve_aliyun`) даёт деградированный param** — без
   `securityToken` device-VM, VerifyCaptchaV3 отвечает F001 12/12. Оставлен
   фолбэком; основной путь — node-солвер (param 280 симв. за ~12 с).
5. **Драг смотрит кинематику, не позицию.** Монотонный smoothstep-протаск →
   0/3 T001; ballistic overshoot (перелёт 6–11 px + доводка) → 3/3.
6. **Скриншоты для детекта выемки не годятся** — в клип композитится сам кусок,
   детектор садится на него (корень «0/6/46/139»). Только ассеты виджета.
7. **Один солвер за раз.** Общий CDN-кэш `~/.zcode-captcha-cdn-cache`; мост
   сериализует свои минты, чужой процесс он не видит — не запускать два
   солвера параллельно.
8. **Капча смотрит на IP.** На домашнем IP после серии 429 виджет эскалирует
   в слайдер; с чистого residential может уйти в TRACELESS и пройти сама.
