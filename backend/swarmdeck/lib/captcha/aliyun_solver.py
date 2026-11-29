"""Авто-солвер Aliyun Captcha 2.0 для z.ai — минт `captcha_verify_param` без человека.

Перенос лабораторного модуля `labs/captcha-lab/repos/aliyun_zai/` в реггер
(Playwright вместо cloakbrowser, без зависимостей лаборатории):

1. поднимаем свою минимальную страницу и монтируем на ней виджет сцены z.ai
   (`scene_id`/`prefix`/`region` — в `zai/config.py`);
2. SDK сам строит параметр и отдаёт его в `success(...)` — это и есть проводной
   `captcha_verify_param`: base64 от JSON `{certifyId, sceneId, isSign, securityToken}`
   (тот же формат, что минтит мост Zcode2Api и проверяет `ReadyCaptchaHeader`);
3. `VerifyCaptchaV3` явно настроенным runtime AccessKey подтверждает токен серверным
   вердиктом `T001` — по нему модуль решает, что минт удался, и ретраит иначе;
4. если сцена отдаёт PUZZLE/INPAINTING (на «рисковой» странице логина Aliyun
   эскалирует) — выемка ищется YOLO-ONNX (`aliyun_best.onnx`, ~1.8px) с
   cv2-фолбэком, а ползунок тянется «квадратичным overshoot» драгом (Aliyun
   смотрит на кинематику, а не только на позицию: монотонный протаск — F001).

Типы сцены: TRACELESS (тихий, без ползунка), SLIDE, PUZZLE, INPAINTING,
ONE_CLICK — обработчик выбирается по `CaptchaType` из ответа `InitCaptchaV3`.

Модуль вызывается ТОЛЬКО отдельным процессом (`python -m zai.aliyun_solver …`):
драг чувствителен к тому, что `asyncio.run` крутится на главном потоке с чистым
event loop (в лаборатории: main-thread 3/3 T001, вызов из чужого loop — 0/12).

CLI (печатает одну строку `__ALIYUN_RESULT__{json}` в stdout, логи — в stderr):
  python -m zai.aliyun_solver --scene <id> --prefix <pfx> --region cn [--timeout 90]
                              [--proxy http://user:pass@host:port] [--no-biz-callback]
                              [--require-t001] [--verbose]
"""
import argparse
import asyncio
import base64
import datetime
import hashlib
import hmac
import json
import logging
import os
import random
import re
import shlex
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid

log = logging.getLogger("zai.aliyun")

# ── параметры сцены (дефолты z.ai; боевые значения — в zai/config.py) ────────
DEFAULT_SCENE_ID = "11xygtvd"
DEFAULT_PREFIX = "no8xfe"
DEFAULT_REGION = "cn"
DEFAULT_REFERER = "https://zcode.z.ai/"
DEFAULT_ORIGIN = "https://zcode.z.ai/__solver"

# Credentials must be explicitly configured; private *_FILE settings take precedence.
# Legacy environment values remain supported, without embedded defaults.
class AliyunCredentialError(ValueError):
    """Credential configuration failure; messages never include values or paths."""


def _credential(name: str) -> str:
    file_name = name + "_FILE"
    if file_name in os.environ:
        path = os.environ[file_name].strip()
        if not path:
            raise AliyunCredentialError(f"{file_name}: not configured")
        try:
            from swarmdeck.config import read_secret_file

            value = read_secret_file(file_name, path).decode("utf-8")
        except Exception:
            raise AliyunCredentialError(f"{file_name}: cannot read private credential file") from None
    else:
        value = os.environ.get(name, "")
    if not value.strip():
        raise AliyunCredentialError(f"{name}: explicit runtime credential required")
    return value


def _require_credentials() -> tuple[str, str]:
    return (_credential("ALIYUN_CAPTCHA_AK_ID"),
            _credential("ALIYUN_CAPTCHA_AK_SECRET"))

# Эмпирическая квадратичная связь «ползунок → кусок»: piece = A·hx² + B·hx + C
# (невязка ≈0). Обратную функцию используем для точного драга. Стабильна, пока
# виджет рисует фон фиксированной ширины (300px).
_COEF = (0.00355, 0.0769, -0.004)

TYPE_TRACELESS = "TRACELESS"     # тихий: без попапа и ползунка, сразу callback
TYPE_SLIDE = "SLIDE"             # ползунок до конца трека, без выемки
TYPE_PUZZLE = "PUZZLE"           # пазл: YOLO/cv2 выемка + квадратичный драг
TYPE_INPAINTING = "INPAINTING"   # как PUZZLE, картинки в base64 data-url
TYPE_ONE_CLICK = "ONE_CLICK"     # один клик по чекбоксу

# Минимальная страница, которая монтирует виджет (свой origin, целевой сайт не
# посещаем). Плейсхолдеры подставляются str.replace — JS-скобки остаются как есть.
_PAGE_TMPL = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><title>Aliyun Captcha</title></head>
<body>
<div id="cap"></div>
<button id="btn" style="width:200px;height:44px">v</button>
<script src="https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js"></script>
<script>
window.__ready = false;
window.__verify = null;        // captchaVerifyCallback: объект {sceneId,certifyId,deviceToken,data}
window.__verifyParam = null;   // проводной base64-param (success(...) или сборка из config)
window.__fail = null;
window.__zaiCfg = function () {   // то, из чего SDK собирает param (config экземпляра)
  try {
    var c = (window.__inst && window.__inst.config) || {};
    return {securityToken: c.securityToken || '', sceneId: c.SceneId || ''};
  } catch (e) { return {}; }
};
function boot() {
  if (typeof initAliyunCaptcha !== 'function') { setTimeout(boot, 200); return; }
  initAliyunCaptcha({
    SceneId: '__SCENE__',
    prefix: '__PREFIX__',
    mode: 'popup',
    region: '__REGION__',
    language: 'en',
    element: '#cap',
    button: '#btn',
    showErrorTip: false,
    getInstance: function (i) { window.__inst = i; window.__ready = true; },
    success: function (p) { window.__verifyParam = p; },
    fail: function (e) { window.__fail = e; },
    __BIZ__
  });
}
boot();
</script>
</body></html>
"""

_BIZ_CALLBACK = """captchaVerifyCallback: function (p) {
      window.__verify = p;
      try {
        // SDK сам собирает проводной param так же — берём certifyId из callback,
        // securityToken из config экземпляра (его кладёт туда ответ InitCaptchaV3)
        var c = (window.__inst && window.__inst.config) || {};
        var o = (typeof p === 'string') ? JSON.parse(p) : (p || {});
        if (o.certifyId && c.securityToken && !window.__verifyParam) {
          window.__verifyParam = window.btoa(JSON.stringify({
            certifyId: o.certifyId, sceneId: c.SceneId || o.sceneId,
            isSign: true, securityToken: c.securityToken }));
        }
      } catch (e) { window.__bizErr = String(e); }
      return { captchaResult: true, bizResult: true };
    },"""

_CFG_JS = ("() => ({param: window.__verifyParam || null, token: window.__verify || null,"
           " cfg: (typeof window.__zaiCfg === 'function') ? window.__zaiCfg() : {}})")
_CLEAR_JS = "() => { window.__verify = null; window.__verifyParam = null; }"


# ── чистые помощники (офлайн-тесты бьют именно по ним) ───────────────────────
def _sign(params: dict) -> str:
    """Подпись запроса к Aliyun (HMAC-SHA1, как у их SDK)."""
    _, secret = _require_credentials()
    s = "&".join(f"{urllib.parse.quote(k, safe='')}={urllib.parse.quote(str(params[k]), safe='')}"
                 for k in sorted(params))
    sts = f"POST&{urllib.parse.quote('/', safe='')}&{urllib.parse.quote(s, safe='')}"
    return base64.b64encode(
        hmac.new((secret + "&").encode(), sts.encode(), hashlib.sha1).digest()).decode()


def piece_rel(hx: float) -> float:
    """Прямая калибровка: на сколько сдвинется кусок при сдвиге ползунка hx."""
    a, b, c = _COEF
    return a * hx * hx + b * hx + c


def quadratic_dist(target: float) -> float:
    """Обратная калибровка: драг ползунка под нужный сдвиг куска target."""
    a, b, c = _COEF
    return (-b + (max(b * b - 4 * a * (c - target), 0.0)) ** 0.5) / (2 * a)


def region_verify_host(prefix: str, region: str, override: str = "") -> str:
    """Хост VerifyCaptchaV3 для региона (cn — без суффикса, sgp — -southeast)."""
    if override:
        return override
    suffix = {"sgp": "-southeast", "cn": "", "intl": "-intl"}.get(region, "-southeast")
    return f"{prefix}.captcha-open{suffix}.aliyuncs.com"


def b64_param_payload(param: str) -> dict | None:
    """Разобрать проводной param (base64-JSON) в словарь; None — если это не он."""
    if not isinstance(param, str) or len(param) < 20:
        return None
    try:
        raw = base64.b64decode(param + "=" * (-len(param) % 4))
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def param_is_strong(param: str, min_token: int = 50) -> bool:
    """Мост (ReadyCaptchaHeader) принимает только полный param: base64-JSON
    с `securityToken` (≥50 симв. — короче это деградированный результат без
    device-VM, апстрим отвечает на него 3007) и `certifyId`."""
    data = b64_param_payload(param)
    if not data:
        return False
    token = data.get("securityToken") or data.get("SecurityToken") or ""
    return len(str(token)) >= min_token and bool(data.get("certifyId"))


def build_wire_param(certify_id: str, scene_id: str, security_token: str) -> str:
    """Собрать проводной param ровно как SDK: btoa(JSON.stringify({certifyId, sceneId,
    isSign, securityToken})) — компактный JSON, без пробелов."""
    payload = {"certifyId": certify_id, "sceneId": scene_id,
               "isSign": True, "securityToken": security_token}
    return base64.b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()


def build_override_js() -> str:
    """Init-script: подставить наш param в запросы логина/регистрации.

    Патчим `fetch` и `XMLHttpRequest.send` (SPA ходит и так, и так). Значение
    берётся из `window.__zaiCaptchaParam` в момент запроса — ставим его позже,
    когда минт уже готов; хук при этом живёт с самого начала страницы.
    Целимся только в `/auths/signin` и `/auths/signup`.

    Подменяем **только пустой** `captcha_verify_param`: если страница свой param
    уже получила (человек прошёл виджет/тихий TRACELESS), её param привязан к этому
    device и сессии, а наш минт — к чужому; подмена валидного на наш ломает логин
    («капча» возвращается снова — живой прогон 08.10, 5 отказов подряд).
    """
    return """(function () {
  if (window.__zaiParamHook) return;
  window.__zaiParamHook = true;
  function isTarget(u) { return /\\/auths\\/sign(in|up)/.test(String(u || '')); }
  function inject(body) {
    var p = window.__zaiCaptchaParam;
    if (!p || typeof body !== 'string') return body;
    try {
      var j = JSON.parse(body);
      if (j && typeof j === 'object' && 'captcha_verify_param' in j) {
        if (j.captcha_verify_param) return body;   // свой param страницы не трогаем
        j.captcha_verify_param = p;
        window.__zaiParamInjected = (window.__zaiParamInjected || 0) + 1;
        return JSON.stringify(j);
      }
    } catch (e) {}
    return body;
  }
  var of = window.fetch;
  if (of) {
    window.fetch = function (input, init) {
      try {
        var url = (typeof input === 'string') ? input : (input && input.url);
        if (init && typeof init.body === 'string' && isTarget(url)) {
          init = Object.assign({}, init, { body: inject(init.body) });
          return of.call(this, input, init);
        }
      } catch (e) {}
      return of.apply(this, arguments);
    };
  }
  var oo = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (m, u) {
    try { this.__zaiUrl = u; } catch (e) {}
    return oo.apply(this, arguments);
  };
  var os = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.send = function (body) {
    try { if (isTarget(this.__zaiUrl)) body = inject(body); } catch (e) {}
    return os.call(this, body);
  };
})();"""


# ── детектор выемки: YOLOv8n ONNX (потоки ограничены) + cv2 Sobel-x ──────────
# Препроцессинг — 1:1 с обучением/референсом (waguriagentic/captcha-solver,
# `aliyun/gap_yolo.py`): letterbox до 320×320 (паддинг 114, INTER_LINEAR) →
# BGR→RGB → NCHW → /255, ответ снимается обратным преобразованием
# `x_left = (cx - bw/2 - dx) / r`. Модель статична ([1,3,320,320]) и считается в
# НАТИВНЫХ пикселях ассета: вход любого размера (296x200, 450x300, 900x903 …)
# леттербоксится без искажения геометрии, x ответа — в пикселях входа.
#
# ВАЖНО про источник: `back` — ассет фона (`#aliyunCaptcha-img`, data:URL),
# `shadow` — ассет куска (`#aliyunCaptcha-puzzle`, RGBA-полоса). Скриншоты не
# годятся: в клип композитится кусок, и детект садится на него (корень «0/6/46/139»).
_MODEL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "aliyun_best.onnx")
_IMGSZ = 320
_ort_session = None
_ort_failed = False

# Пороги и окна детектора (значения — из разбора waguri + замеров на наших ассетах)
_YOLO_CONF_MIN = 0.25        # ниже — модель промолчала (как в waguri), идём в cv2
_YOLO_TRUST_CONF = 0.40      # выше — refine не двигает ответ YOLO (только диагностика)
_CV_CONF_MIN = 0.30          # порог cv2-фолбэка: ниже — честный cv2-fail (refresh)
_REFINE_RADIUS = 15          # ±px локального уточнения (порт waguri refine_gap_x)
_PIECE_ALPHA_THR = 16        # порог alpha для bbox непрозрачной части куска


def _get_session():
    """Ленивая ONNX-сессия с двумя потоками (иначе ORT забирает все ядра)."""
    global _ort_session, _ort_failed
    if _ort_session is not None:
        return _ort_session
    if _ort_failed or not os.path.exists(_MODEL_PATH):
        return None
    try:
        import cv2
        import onnxruntime as ort
        cv2.setNumThreads(2)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        _ort_session = ort.InferenceSession(str(_MODEL_PATH), opts,
                                            providers=["CPUExecutionProvider"])
        return _ort_session
    except Exception as exc:  # noqa: BLE001
        log.info("YOLO недоступен (%s) — выемка пойдёт через cv2", exc)
        _ort_failed = True
        return None


def _letterbox(img, new=_IMGSZ):
    import cv2
    import numpy as np
    h, w = img.shape[:2]
    r = min(new / h, new / w)
    nh, nw = int(round(h * r)), int(round(w * r))
    resized = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
    canvas = np.full((new, new, 3), 114, dtype=np.uint8)
    dx, dy = (new - nw) // 2, (new - nh) // 2
    canvas[dy:dy + nh, dx:dx + nw] = resized
    return canvas, r, dx, dy


def _detect_gap_yolo(back_bytes: bytes):
    """Box выемки моделью → её левый край (x). None — если модели/ORT нет."""
    import cv2
    import numpy as np
    sess = _get_session()
    if sess is None or not back_bytes:
        return None
    back = cv2.imdecode(np.frombuffer(back_bytes, np.uint8), cv2.IMREAD_COLOR)
    if back is None:
        return None
    H, W = back.shape[:2]
    lb, r, dx, dy = _letterbox(back)
    blob = lb[:, :, ::-1].transpose(2, 0, 1)[None].astype(np.float32) / 255.0
    out = sess.run(None, {sess.get_inputs()[0].name: blob})[0]
    pred = np.squeeze(out)
    if pred.ndim != 2:
        return None
    if pred.shape[0] in (5, 6) and pred.shape[1] not in (5, 6):
        pred = pred.T
    if pred.shape[1] < 5:
        return None
    conf = pred[:, 4]
    i = int(np.argmax(conf))
    if conf[i] < 0.25:
        return None
    cx, cy, bw, bh = pred[i, :4]
    x_left = (cx - bw / 2 - dx) / r
    gap_x = int(round(max(0, min(x_left, W - 1))))
    return {"gap_x": gap_x, "piece_w": int(round(bw / r)), "back_w": W,
            "confidence": round(float(conf[i]), 3), "method": "yolo-onnx"}


def _piece_geometry(shadow_bytes: bytes):
    """Bbox куска по alpha-каналу shadow-картинки."""
    import cv2
    import numpy as np
    if not shadow_bytes:
        return None
    sh = cv2.imdecode(np.frombuffer(shadow_bytes, np.uint8), cv2.IMREAD_UNCHANGED)
    if sh is None:
        return None
    if sh.ndim == 3 and sh.shape[2] == 4:
        alpha = sh[:, :, 3]
    else:
        alpha = (cv2.cvtColor(sh, cv2.COLOR_BGR2GRAY) > 10).astype(np.uint8) * 255
    ys, xs = np.where(alpha > 30)
    if len(xs) == 0:
        return None
    y0, y1, x0, x1 = int(ys.min()), int(ys.max()), int(xs.min()), int(xs.max())
    return {"y0": y0, "y1": y1, "x0": x0, "x1": x1, "pw": x1 - x0, "alpha": alpha}


def piece_geometry(shadow_bytes: bytes, thr: int | None = None) -> dict | None:
    """Геометрия куска из ассета: alpha-bbox (α > thr) в native-пикселях ассета.

    Замороженный интерфейс (его читает slider_solver): {'x0','y0','w','h'} —
    левый/верхний край, ширина и высота непрозрачной части куска. Порог по
    умолчанию `_PIECE_ALPHA_THR` (16): ловит и полупрозрачную кромку маски.
    """
    import cv2
    import numpy as np
    if not shadow_bytes:
        return None
    sh = cv2.imdecode(np.frombuffer(shadow_bytes, np.uint8), cv2.IMREAD_UNCHANGED)
    if sh is None:
        return None
    if sh.ndim == 3 and sh.shape[2] == 4:
        alpha = sh[:, :, 3]
    else:
        alpha = (cv2.cvtColor(sh, cv2.COLOR_BGR2GRAY) > 10).astype(np.uint8) * 255
    t = _PIECE_ALPHA_THR if thr is None else int(thr)
    ys, xs = np.where(alpha > t)
    if len(xs) == 0:
        return None
    x0, x1 = int(xs.min()), int(xs.max())
    y0, y1 = int(ys.min()), int(ys.max())
    return {"x0": x0, "y0": y0, "w": x1 - x0, "h": y1 - y0}


def _piece_alpha(shadow_bytes: bytes):
    """Alpha-карта куска (или бинаризация серого, если канала нет) | None."""
    import cv2
    import numpy as np
    if not shadow_bytes:
        return None
    sh = cv2.imdecode(np.frombuffer(shadow_bytes, np.uint8), cv2.IMREAD_UNCHANGED)
    if sh is None:
        return None
    if sh.ndim == 3 and sh.shape[2] == 4:
        return sh[:, :, 3]
    return (cv2.cvtColor(sh, cv2.COLOR_BGR2GRAY) > 10).astype(np.uint8) * 255


def refine_gap_x(back_bytes: bytes, shadow_bytes: bytes, rough_x: int,
                 search_radius: int = _REFINE_RADIUS) -> dict:
    """Уточнить грубый gap_x в окне ±search_radius (порт waguri refine_gap_x).

    Sobel-x силуэта куска матчится против Sobel-x полосы фона в узком окне вокруг
    грубой оценки: глобальный поиск на AIGC-фонах часто садится на ложный максимум,
    локальный — нет. Возвращает {'gap_x','confidence','method','piece'};
    method='refine-noop' — уточнять нечем/некуда (ответ остаётся грубым).
    """
    import cv2
    import numpy as np
    piece = piece_geometry(shadow_bytes)
    noop = {"gap_x": int(rough_x), "confidence": 0.0, "method": "refine-noop",
            "piece": piece}
    if piece is None or not back_bytes:
        return noop
    back = cv2.imdecode(np.frombuffer(back_bytes, np.uint8), cv2.IMREAD_COLOR)
    alpha = _piece_alpha(shadow_bytes)
    if back is None or alpha is None:
        return noop
    x0, y0 = piece["x0"], piece["y0"]
    x1, y1 = x0 + piece["w"], y0 + piece["h"]
    gray = cv2.cvtColor(back, cv2.COLOR_BGR2GRAY)
    gx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))
    band_alpha = alpha[y0:y1 + 1, x0:x1 + 1]
    tgx = np.abs(cv2.Sobel((band_alpha > 30).astype(np.float32) * 255,
                           cv2.CV_32F, 1, 0, ksize=3))
    band = gx[y0:y1 + 1, :].astype(np.float32)
    if tgx.shape[1] >= band.shape[1]:
        return noop
    lo = max(0, int(rough_x) - int(search_radius))
    hi = min(band.shape[1] - tgx.shape[1], int(rough_x) + int(search_radius))
    if lo >= hi:
        return noop
    sub = band[:, lo:hi + tgx.shape[1]]
    res = cv2.matchTemplate(sub, tgx, cv2.TM_CCOEFF_NORMED)
    if res.size == 0:
        return noop
    _, maxv, _, maxloc = cv2.minMaxLoc(res)
    return {"gap_x": lo + int(maxloc[0]), "confidence": round(float(maxv), 3),
            "method": "refine", "piece": piece}


def _apply_piece_sanity(det: dict, piece: dict | None) -> dict:
    """Санити-инвариант: выемка правее стартовой позиции куска (в native px).

    Выемка под куском или левее — почти наверняка ложный детект (самосовпадение
    либо модель поймала сам кусок, «корень 0/46/139»). Не выдумываем другой gap:
    помечаем `sanity='under-piece'` и режем confidence вдвое, чтобы вызывающий
    отбраковал детект порогом и сделал refresh.
    """
    if not det or not piece:
        return det
    gap = det.get("gap_x")
    if gap is None:
        return det
    x0, w = int(piece.get("x0") or 0), int(piece.get("w") or 0)
    if (x0 + w) > 0 and int(gap) < x0 + w:
        det = dict(det)
        det["sanity"] = "under-piece"
        det["confidence"] = round(float(det.get("confidence") or 0.0) * 0.5, 3)
    return det


def _detect_gap_cv(back_bytes: bytes, shadow_bytes: bytes) -> dict:
    """cv2-фолбэк: Sobel-x силуэта куска против Sobel-x фона (только в y-band куска)."""
    import cv2
    import numpy as np
    geo = _piece_geometry(shadow_bytes)
    if geo is None or not back_bytes:
        return {"gap_x": 0, "piece_w": 0, "method": "cv2-fail"}
    back = cv2.imdecode(np.frombuffer(back_bytes, np.uint8), cv2.IMREAD_COLOR)
    if back is None:
        return {"gap_x": 0, "piece_w": 0, "method": "cv2-fail"}
    y0, y1, x0, pw = geo["y0"], geo["y1"], geo["x0"], geo["pw"]
    gray = cv2.cvtColor(back, cv2.COLOR_BGR2GRAY)
    gx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))
    band_alpha = geo["alpha"][y0:y1 + 1, x0:x0 + pw + 1]
    tgx = np.abs(cv2.Sobel((band_alpha > 30).astype(np.float32) * 255,
                           cv2.CV_32F, 1, 0, ksize=3))
    band = gx[y0:y1 + 1, :].astype(np.float32)
    res = cv2.matchTemplate(band, tgx, cv2.TM_CCOEFF_NORMED)
    res[:, :x0 + pw] = -1                     # выемка правее куска
    _, maxv, _, maxloc = cv2.minMaxLoc(res)
    return {"gap_x": int(maxloc[0]), "piece_x0": x0, "piece_w": pw,
            "back_w": int(back.shape[1]), "slide_dist": int(maxloc[0]) - x0,
            "confidence": round(float(maxv), 3), "method": "cv2-sobel"}


def detect_gap_x(back_bytes: bytes, shadow_bytes: bytes = b"") -> dict:
    """Порядок: YOLO-ONNX → refine (±15px, если conf < trust) → cv2 → cv2-fail.

    Контракт (заморожен, его читает slider_solver):
      {'gap_x': int|None, 'confidence': float, 'method': 'yolo-onnx'|'refine'|
       'cv2-sobel'|'cv2-fail', 'piece': {'x0','y0','w','h'}|None}
    gap_x и piece — в NATIVE-пикселях `back_bytes` (ассета фона). Совместимость:
    legacy-ключи piece_x0/piece_w/slide_dist остаются. 'cv2-fail' (conf ниже
    _CV_CONF_MIN) — честное «не нашёл»: вызывающий обязан refresh, а не тянуть.
    """
    piece = piece_geometry(shadow_bytes)
    yolo = None
    try:
        yolo = _detect_gap_yolo(back_bytes)
    except Exception as exc:  # noqa: BLE001
        log.info("YOLO-инференс упал: %s", exc)
    if yolo is not None:
        det = dict(yolo)
        if piece:
            det["piece"] = piece
            det["piece_x0"] = piece["x0"]
            det["piece_w"] = piece["w"]
            det["slide_dist"] = int(det["gap_x"]) - piece["x0"]
        # conf ниже trust — грубый ответ уточняем в узком окне (waguri refine);
        # выше trust — YOLO считаем точным и не двигаем (только диагностика)
        if shadow_bytes and float(det.get("confidence") or 0.0) < _YOLO_TRUST_CONF:
            ref = refine_gap_x(back_bytes, shadow_bytes, int(det["gap_x"]))
            if ref.get("method") == "refine":
                ref["yolo_raw"] = int(det["gap_x"])
                if piece:
                    ref["piece_x0"] = piece["x0"]
                    ref["piece_w"] = piece["w"]
                    ref["slide_dist"] = int(ref["gap_x"]) - piece["x0"]
                det = ref
        return _apply_piece_sanity(det, piece)
    cv = _detect_gap_cv(back_bytes, shadow_bytes)
    if str(cv.get("method")) == "cv2-sobel" and \
            float(cv.get("confidence") or 0.0) < _CV_CONF_MIN:
        cv = dict(cv)
        cv["method"] = "cv2-fail"     # честное «не нашёл» — вызывающий сделает refresh
    if piece:
        cv["piece"] = piece
    return _apply_piece_sanity(cv, piece)


# ── VerifyCaptchaV3 из страницы (иначе не тот origin/IP) ─────────────────────
async def _verify_param_in_page(page, captcha_param: str, scene_id: str, prefix: str,
                                region: str, certify_id: str, verify_host: str = "") -> str:
    access_key_id, _ = _require_credentials()
    host = "https://" + region_verify_host(prefix, region, verify_host) + "/"
    p = {
        "AccessKeyId": access_key_id, "SignatureMethod": "HMAC-SHA1", "SignatureVersion": "1.0",
        "Format": "JSON", "Timestamp": datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "Version": "2023-03-05", "Action": "VerifyCaptchaV3", "SceneId": scene_id,
        "SignatureNonce": str(uuid.uuid4()), "CertifyId": certify_id,
        "CaptchaVerifyParam": captcha_param,
    }
    p["Signature"] = _sign(p)
    body = urllib.parse.urlencode(p)
    r = await page.evaluate(
        """async ({host, body}) => {
            const res = await fetch(host, {method: 'POST',
                headers: {'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8'},
                body});
            return await res.json();
        }""", {"host": host, "body": body})
    return ((r or {}).get("Result") or {}).get("VerifyCode", "")


async def _verify_any(page, param: str, token, scene_id: str, prefix: str, region: str,
                      verify_host: str = "") -> str:
    """Серверный вердикт: сначала пробуем проводной base64-param (как это делает
    бэкенд z.ai — это и есть то, что мы отдаём в логин), затем объектную форму."""
    seen = ""
    candidates = []
    if param:
        payload = b64_param_payload(param) or {}
        candidates.append((param, str(payload.get("certifyId") or ""), "param-b64"))
    if token:
        candidates.append((json.dumps(token, separators=(",", ":")),
                           str(token.get("certifyId") or ""), "token-object"))
    for value, certify, how in candidates:
        try:
            code = await _verify_param_in_page(page, value, scene_id, prefix, region,
                                               certify, verify_host)
        except Exception as exc:  # noqa: BLE001
            log.info("VerifyCaptchaV3 (%s) не ответил: %s", how, exc)
            continue
        log.info("VerifyCaptchaV3 (%s) → %s", how, code or "(пусто)")
        if code:
            seen = code
        if code == "T001":
            return code
    return seen


# ── основной цикл ───────────────────────────────────────────────────────────
async def solve_aliyun(scene_id: str, prefix: str, region: str = DEFAULT_REGION,
                       timeout_s: int = 90, max_attempts: int = 12,
                       proxy: str = None, headless: bool = True,
                       biz_callback: bool = True, require_t001: bool = False,
                       referer: str = None, origin: str = None,
                       verify_host: str = "") -> dict:
    """Поднять своё окно, пройти капчу, вернуть param (+объектный token).

    `solved=True` — есть проводной param; `verified` — Aliyun подтвердил его
    вердиктом T001. Без T001 модуль честно помечает результат как непроверенный
    (ретраит, если вердикт был отрицательный).

    `biz_callback=True` (по умолчанию) — как в лаборатории: страница отдаёт
    `captchaVerifyCallback` и забирает объектную форму + собирает проводной param
    из `certifyId` и `securityToken` экземпляра. `False` — тихий режим моста:
    только `success(...)`.
    """
    _require_credentials()
    if not scene_id or not prefix:
        return {"solved": False, "error": "scene_id и prefix обязательны"}

    from playwright.async_api import async_playwright

    t_start = time.monotonic()
    origin_url = origin or DEFAULT_ORIGIN
    page_html = (_PAGE_TMPL
                 .replace("__SCENE__", scene_id)
                 .replace("__PREFIX__", prefix)
                 .replace("__REGION__", region)
                 .replace("__BIZ__", _BIZ_CALLBACK if biz_callback else ""))
    referer = referer or DEFAULT_REFERER
    verify_host = verify_host or os.environ.get("ALIYUN_VERIFY_HOST", "")

    async with async_playwright() as pw:
        kw = {"headless": headless,
              "args": ["--disable-blink-features=AutomationControlled",
                       "--no-sandbox", "--disable-dev-shm-usage"]}
        if proxy:
            parsed = urllib.parse.urlparse(proxy)
            kw["proxy"] = {"server": f"{parsed.scheme}://{parsed.hostname}"
                                     + (f":{parsed.port}" if parsed.port else "")}
            if parsed.username:
                kw["proxy"]["username"] = urllib.parse.unquote(parsed.username)
                kw["proxy"]["password"] = urllib.parse.unquote(parsed.password or "")
        browser = await pw.chromium.launch(**kw)
        try:
            ctx = await browser.new_context(viewport={"width": 640, "height": 480})
            page = await ctx.new_page()
            cdp = await ctx.new_cdp_session(page)
            latest = {"back": None, "shadow": None, "captcha_type": None}

            async def on_response(resp):
                u = resp.url
                if "captcha-open" in u or "aliyuncs" in u:
                    try:
                        txt = await resp.text()
                        j = json.loads(txt) if txt.strip().startswith("{") else None
                        if j and "CaptchaType" in j:
                            latest["captcha_type"] = str(j["CaptchaType"])
                            log.info("InitCaptchaV3 CaptchaType=%s", latest["captcha_type"])
                    except Exception:
                        pass
                    return
                if u.endswith(".png") and "PUZZLE" in u:
                    try:
                        bd = await resp.body()
                        if "back" in u:
                            latest["back"] = bd
                        elif "shadow" in u:
                            latest["shadow"] = bd
                    except Exception:
                        pass

            page.on("response", lambda r: asyncio.create_task(on_response(r)))

            # свой referer (сцена отдаёт челлендж именно по нему) + своя страница
            await page.route("**/*", lambda route: route.continue_(
                headers={**route.request.headers, "referer": referer}))
            await page.route(origin_url, lambda route: route.fulfill(
                status=200, content_type="text/html", body=page_html))

            async def load_once():
                await page.goto(origin_url, wait_until="domcontentloaded", timeout=45000)
                for _ in range(24):
                    if await page.evaluate("() => window.__ready === true"):
                        return True
                    await page.wait_for_timeout(500)
                return False

            async def click_button():
                bx = await page.evaluate(
                    "() => { const b = document.getElementById('btn');"
                    "const r = b.getBoundingClientRect();"
                    "return {x: r.x, y: r.y, w: r.width, h: r.height}; }")
                for t in ("mousePressed", "mouseReleased"):
                    await cdp.send("Input.dispatchMouseEvent", {
                        "type": t, "x": bx["x"] + bx["w"] / 2,
                        "y": bx["y"] + bx["h"] / 2, "button": "left", "clickCount": 1})

            async def wait_challenge():
                async def grab_dom_images():
                    dom = await page.evaluate(
                        "() => { const out = {back: null, shadow: null};"
                        "const back = document.getElementById('aliyunCaptcha-img');"
                        "const piece = document.getElementById('aliyunCaptcha-puzzle');"
                        "const all = document.querySelectorAll('img');"
                        "const mk = (img) => { if (!img || !img.naturalWidth) return null;"
                        "const c = document.createElement('canvas');"
                        "c.width = img.naturalWidth; c.height = img.naturalHeight;"
                        "c.getContext('2d').drawImage(img, 0, 0);"
                        "return c.toDataURL('image/png'); };"
                        "if (back) out.back = mk(back);"
                        "if (piece) out.shadow = mk(piece);"
                        "if (!out.back || !out.shadow) {"
                        "for (const img of all) {"
                        "if (!img.naturalWidth) continue;"
                        "const src = (img.src || '') + img.id + img.className;"
                        "const url = mk(img); if (!url) continue;"
                        "if (src.includes('back') || (!out.back && (src.includes('puzzle') || src.includes('captcha')))) out.back = url;"
                        "else if (src.includes('shadow') || src.includes('piece') || (!out.shadow && (src.includes('puzzle') || src.includes('captcha')))) out.shadow = url; } }"
                        "return out; }")
                    if dom and dom.get("back"):
                        def decode(d):
                            return base64.b64decode(re.sub(r"^data:image/\w+;base64,", "", d))

                        latest["back"] = decode(dom["back"])
                        if dom.get("shadow"):
                            latest["shadow"] = decode(dom["shadow"])
                        return True
                    return False

                handle = None
                for _ in range(18):
                    handle = await page.evaluate(
                        "() => { const s = document.getElementById('aliyunCaptcha-sliding-slider');"
                        "if (!s) return null; const r = s.getBoundingClientRect();"
                        "return r.width > 0 ? {x: r.x, y: r.y, w: r.width, h: r.height} : null; }")
                    if handle and latest["back"] and latest["shadow"]:
                        return handle
                    if handle:
                        await grab_dom_images()
                        if latest["back"] and latest["shadow"]:
                            return handle
                    await page.wait_for_timeout(500)
                return handle

            async def human_drag(handle, dist):
                """Ballistic overshoot + коррекция: Aliyun смотрит на кинематику
                (монотонный smoothstep — 0/3 T001, overshoot — 3/3)."""
                import numpy as np
                sx = handle["x"] + handle["w"] / 2
                sy = handle["y"] + handle["h"] / 2
                await cdp.send("Input.dispatchMouseEvent", {
                    "type": "mousePressed", "x": sx, "y": sy, "button": "left", "clickCount": 1})
                over = dist + random.uniform(6, 11)
                n = 42
                for i in range(1, n + 1):
                    t = i / n
                    ease = 1 - (1 - t) ** 3
                    await cdp.send("Input.dispatchMouseEvent", {
                        "type": "mouseMoved", "x": sx + over * ease,
                        "y": sy + float(np.sin(t * 5)) * 1.2, "button": "left"})
                    await asyncio.sleep(0.011 + (i % 4) * 0.004)
                cn = 10
                for j in range(1, cn + 1):
                    cur = over + (dist - over) * (j / cn)
                    await cdp.send("Input.dispatchMouseEvent", {
                        "type": "mouseMoved", "x": sx + cur,
                        "y": sy + random.uniform(-0.6, 0.6), "button": "left"})
                    await asyncio.sleep(0.02 + random.uniform(0, 0.015))
                await cdp.send("Input.dispatchMouseEvent", {
                    "type": "mouseMoved", "x": sx + dist, "y": sy, "button": "left"})
                await asyncio.sleep(0.16 + random.uniform(0, 0.1))
                await cdp.send("Input.dispatchMouseEvent", {
                    "type": "mouseReleased", "x": sx + dist, "y": sy, "button": "left"})

            async def harvest():
                """Дождаться артефактов SDK: проводной param и/или объектную форму.

                Если SDK не отдал param сам (тихий путь), собираем его из
                certifyId + securityToken экземпляра — ровно той же формулой."""
                param = tok = None
                cfg = {}
                for _ in range(12):
                    reply = await page.evaluate(_CFG_JS)
                    param = reply.get("param") or param
                    tok = reply.get("token") or tok
                    cfg = reply.get("cfg") or cfg
                    if param or tok:
                        break
                    await page.wait_for_timeout(250)
                if isinstance(tok, str):
                    try:
                        tok = json.loads(tok)
                    except Exception:
                        tok = None
                if not param and isinstance(tok, dict) and tok.get("certifyId") \
                        and cfg.get("securityToken"):
                    param = build_wire_param(str(tok["certifyId"]),
                                             str(cfg.get("sceneId") or scene_id),
                                             str(cfg["securityToken"]))
                    log.info("param собран из config экземпляра (certifyId+securityToken)")
                return param, tok

            async def attempt_puzzle(attempt, type_name):
                await click_button()
                handle = await wait_challenge()
                if not handle:
                    log.info("попытка %d [%s]: ползунок не появился", attempt, type_name)
                    return None
                g = detect_gap_x(latest["back"], latest["shadow"])
                geo = await page.evaluate(
                    "() => { const bg = document.querySelector('#cap img,[class*=puzzle] img');"
                    "return bg ? {bg_w: bg.getBoundingClientRect().width, nat: bg.naturalWidth}"
                    ": {bg_w: 300, nat: 296}; }")
                scale = geo["bg_w"] / geo["nat"]
                dist = quadratic_dist(float(g["gap_x"]) * scale)
                await page.evaluate(_CLEAR_JS)
                await human_drag(handle, dist)
                await page.wait_for_timeout(2200)
                param, tok = await harvest()
                if not param and not tok:
                    log.info("попытка %d [%s]: метода %s gap_x=%s dist=%.1f → нет callback",
                             attempt, type_name, g.get("method", "cv2"), g["gap_x"], dist)
                    return None
                code = await _verify_any(page, param, tok, scene_id, prefix, region, verify_host)
                log.info("попытка %d [%s]: gap_x=%s dist=%.1f → %s",
                         attempt, type_name, g["gap_x"], dist, code or "(нет вердикта)")
                return {"param": param, "token": tok, "verify_code": code,
                        "method": "quadratic-slide", "gap_x": g["gap_x"]}

            async def attempt_slide(attempt, type_name):
                await click_button()
                handle = None
                for _ in range(18):
                    handle = await page.evaluate(
                        "() => { const s = document.getElementById('aliyunCaptcha-sliding-slider');"
                        "if (!s) return null; const r = s.getBoundingClientRect();"
                        "return r.width > 0 ? {x: r.x, y: r.y, w: r.width, h: r.height} : null; }")
                    if handle:
                        break
                    await page.wait_for_timeout(500)
                if not handle:
                    log.info("попытка %d [%s]: ползунок не появился", attempt, type_name)
                    return None
                track = await page.evaluate(
                    "() => { const t = document.querySelector('#aliyunCaptcha-sliding-track,[class*=slider-track],[class*=track]');"
                    "if (!t) return null; const r = t.getBoundingClientRect();"
                    "return r.width > 0 ? {w: r.width} : null; }")
                dist = (track or {}).get("w", handle["w"] * 4) - handle["w"]
                await page.evaluate(_CLEAR_JS)
                await human_drag(handle, dist)
                await page.wait_for_timeout(2200)
                param, tok = await harvest()
                if not param and not tok:
                    log.info("попытка %d [%s]: dist=%.1f → нет callback", attempt, type_name, dist)
                    return None
                code = await _verify_any(page, param, tok, scene_id, prefix, region, verify_host)
                log.info("попытка %d [%s]: dist=%.1f → %s", attempt, type_name, dist, code or "(нет вердикта)")
                return {"param": param, "token": tok, "verify_code": code,
                        "method": "full-slide"}

            async def attempt_traceless(attempt, type_name):
                await page.evaluate(_CLEAR_JS)
                started = await page.evaluate(
                    "() => { if (window.__inst && typeof window.__inst.startTracelessVerification === 'function')"
                    "{ window.__inst.startTracelessVerification(); return true; } return false; }")
                if not started:
                    await click_button()
                param, tok = await harvest()
                if not param and not tok:
                    log.info("попытка %d [%s]: нет callback", attempt, type_name)
                    return None
                code = await _verify_any(page, param, tok, scene_id, prefix, region, verify_host)
                log.info("попытка %d [%s] → %s", attempt, type_name, code or "(нет вердикта)")
                return {"param": param, "token": tok, "verify_code": code, "method": "traceless"}

            async def attempt_oneclick(attempt, type_name):
                await page.evaluate(_CLEAR_JS)
                box = await page.evaluate(
                    "() => { const sel = ['#aliyunCaptcha-btn', '#aliyunCaptcha-button',"
                    "'.nc_iconfont', '[class*=captcha-btn]', '[class*=checkbox]', 'button#btn'];"
                    "for (const s of sel) { const el = document.querySelector(s);"
                    "if (el) { const r = el.getBoundingClientRect();"
                    "if (r.width > 0) return {x: r.x, y: r.y, w: r.width, h: r.height}; } } return null; }")
                if not box:
                    await click_button()
                else:
                    for t in ("mousePressed", "mouseReleased"):
                        await cdp.send("Input.dispatchMouseEvent", {
                            "type": t, "x": box["x"] + box["w"] / 2,
                            "y": box["y"] + box["h"] / 2, "button": "left", "clickCount": 1})
                param, tok = await harvest()
                if not param and not tok:
                    log.info("попытка %d [%s]: нет callback", attempt, type_name)
                    return None
                code = await _verify_any(page, param, tok, scene_id, prefix, region, verify_host)
                log.info("попытка %d [%s] → %s", attempt, type_name, code or "(нет вердикта)")
                return {"param": param, "token": tok, "verify_code": code, "method": "one-click"}

            if not await load_once():
                return {"solved": False, "error": "SDK не загрузился (window.__ready не поднялся)"}

            ct = latest.get("captcha_type") or ""
            type_name = ct or "PUZZLE"
            handlers = {TYPE_TRACELESS: attempt_traceless, TYPE_SLIDE: attempt_slide,
                        TYPE_ONE_CLICK: attempt_oneclick}
            attempt_fn = handlers.get(ct, attempt_puzzle)
            log.info("обработчик: %s (CaptchaType=%s)", type_name, ct or "?")

            last_code = None
            for attempt in range(max_attempts):
                if time.monotonic() - t_start > timeout_s:
                    break
                latest["back"] = latest["shadow"] = None
                if attempt > 0 and not await load_once():
                    continue
                res = await attempt_fn(attempt, type_name)
                if not res:
                    continue
                last_code = res["verify_code"] or last_code
                strong = bool(res.get("param")) and param_is_strong(res["param"])
                verified = res["verify_code"] == "T001"
                # T001 — принимаем. Сильный param без вердикта вообще (Aliyun не
                # ответил / не принял форму) — тоже отдаём, но с verified=False:
                # живая страница сама скажет, годится ли param, и человек-фолбэк цел.
                if verified or (strong and not require_t001 and not last_code):
                    return {"solved": True, "param": res.get("param"), "token": res.get("token"),
                            "verify_code": res["verify_code"], "verified": verified,
                            "param_strong": strong, "method": res["method"],
                            "captcha_type": type_name, "attempts": attempt + 1,
                            "elapsed": round(time.monotonic() - t_start, 1)}

            return {"solved": False, "error": f"нет T001 за {max_attempts} попыток",
                    "last_verify_code": last_code, "captcha_type": type_name,
                    "elapsed": round(time.monotonic() - t_start, 1)}
        finally:
            try:
                await browser.close()
            except Exception:
                pass


# ── запуск отдельным процессом (главный поток, чистый event loop) ───────────
RESULT_MARKER = "__ALIYUN_RESULT__"


def parse_cli(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="python -m zai.aliyun_solver",
        description="Aliyun Captcha 2.0: минт captcha_verify_param для z.ai (headless, без человека)")
    ap.add_argument("--scene", default=DEFAULT_SCENE_ID, help=f"SceneId сцены (по умолчанию {DEFAULT_SCENE_ID})")
    ap.add_argument("--prefix", default=DEFAULT_PREFIX, help=f"prefix captcha-open (по умолчанию {DEFAULT_PREFIX})")
    ap.add_argument("--region", default=DEFAULT_REGION, choices=("cn", "sgp", "intl"),
                    help="регион сцены (по умолчанию cn)")
    ap.add_argument("--timeout", type=int, default=90, help="общий бюджет секунд (по умолчанию 90)")
    ap.add_argument("--attempts", type=int, default=12, help="максимум попыток (по умолчанию 12)")
    ap.add_argument("--proxy", default=None, help="необязательный прокси для окна солвера (по умолчанию напрямую)")
    ap.add_argument("--referer", default=DEFAULT_REFERER, help="referer, под которым сцена отдаёт челлендж")
    ap.add_argument("--origin", default=DEFAULT_ORIGIN, help="URL своей страницы-обёртки")
    ap.add_argument("--verify-host", default="",
                    help="явный хост VerifyCaptchaV3 (по умолчанию выводится из prefix+region)")
    ap.add_argument("--no-biz-callback", dest="biz_callback", action="store_false",
                    help="тихий режим как у моста: только success(...), без captchaVerifyCallback")
    ap.set_defaults(biz_callback=True)
    ap.add_argument("--require-t001", action="store_true",
                    help="принимать только серверный вердикт T001 (без него param не отдаётся)")
    ap.add_argument("--headed", action="store_true", help="окно с интерфейсом (по умолчанию headless)")
    ap.add_argument("--verbose", action="store_true", help="подробные логи в stderr")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    args = parse_cli(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    try:
        _require_credentials()
        res = asyncio.run(solve_aliyun(
            scene_id=args.scene, prefix=args.prefix, region=args.region,
            timeout_s=args.timeout, max_attempts=args.attempts, proxy=args.proxy,
            headless=not args.headed, biz_callback=args.biz_callback,
            require_t001=args.require_t001, referer=args.referer, origin=args.origin,
            verify_host=args.verify_host))
    except Exception as exc:  # noqa: BLE001
        res = {"solved": False, "error": f"runner: {type(exc).__name__}: {exc}"}
    print(RESULT_MARKER + json.dumps(res, ensure_ascii=False), flush=True)
    return 0 if res.get("solved") else 1


# ── живая сцена (client/configs z.ai, как берёт мост Zcode2Api) ─────────────
# scene/prefix/region живут на сервере и меняются без предупреждения
# (08.10.2026: region cn → sgp; минт со старым регионом отвечает F001).
# Жёсткие значения в zai/config.py остаются фолбэком и явным переопределением.
LIVE_CFG_URL = "https://zcode.z.ai/api/v1/client/configs?app_version=3.15.1"
LIVE_CFG_TTL = 300          # 5 минут, как кэш моста
_live_cache = {"at": 0.0, "cfg": {}}


def _fetch_live_cfg(timeout_s: int = 10) -> str:
    """client/configs напрямую (эндпоинт публичный, прокси окружения не нужен)."""
    _require_credentials()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(LIVE_CFG_URL, headers={"User-Agent": "zcode/3.15.1"})
    with opener.open(req, timeout=timeout_s) as resp:
        return resp.read().decode("utf-8", "ignore")


def parse_live_cfg(body: str) -> dict:
    """captcha-секция client/configs → {'scene','prefix','region'} (без пустых)."""
    try:
        data = json.loads(body)
    except Exception:  # noqa: BLE001
        return {}
    cap = ((data.get("data") or {}).get("configs") or {}).get("captcha") or {}
    out = {"scene": str(cap.get("sceneId") or ""),
           "prefix": str(cap.get("prefix") or ""),
           "region": str(cap.get("region") or "")}
    return {k: v for k, v in out.items() if v}


def live_captcha_cfg(fetch=None, ttl_s=None) -> dict:
    """Живые scene/prefix/region сцены z.ai (кэш 5 мин).

    Любая сетевая ошибка → {} — вызывающий остаётся на значениях config.py.
    `fetch` — тестовый хук: функция без аргументов, возвращает тело ответа.
    """
    _require_credentials()
    if fetch is not None:
        try:
            return parse_live_cfg(fetch())
        except Exception:  # noqa: BLE001
            return {}
    ttl = LIVE_CFG_TTL if ttl_s is None else ttl_s
    now = time.time()
    if _live_cache["at"] and now - _live_cache["at"] < ttl:
        return dict(_live_cache["cfg"])
    try:
        cfg = parse_live_cfg(_fetch_live_cfg())
    except Exception:  # noqa: BLE001 — сеть/парсинг любые: молча остаёмся на конфиге
        cfg = {}
    if cfg:
        _live_cache.update({"at": now, "cfg": cfg})
    return cfg


# ── минт node-солвером моста (solver.js) ────────────────────────────────────
# Основной бэкенд на живой сцене. У своего headless-окна (solve_aliyun) серверный
# вердикт `T001` не приходит: param выходит деградированным (без `securityToken`
# device-VM) и VerifyCaptchaV3 отвечает `F001` — проверено живьём 08.10, 12/12.
# solver.js моста доводит device-VM Aliyun (FeiLin/pe.*) до конца в окне
# happy-dom на РЕАЛЬНОМ origin zcode.z.ai и берёт param из `success(...)` самого
# SDK — тот же проводной base64-JSON, которым мост минтит на горячем пути.
# Отдельный VerifyCaptchaV3 этому param не нужен: его проверяет сам эдж.
NODE_SOLVER_CMD_ENV = "ZAI_ALIYUN_NODE_SOLVER_CMD"   # тестовый хук: полная подмена команды
NODE_SOLVER_REL_DIR = os.path.join("Zcode2Api", "data", "captcha_node")
_NODE_DROP_VARS = ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY",
                   "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
                   "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "NODE_TLS_REJECT_UNAUTHORIZED")


def node_solver_dir(override: str = "") -> str:
    """Папка node-солвера: аргумент → env ZAI_ALIYUN_NODE_DIR → Zcode2Api моста."""
    if override:
        return override
    env = os.environ.get("ZAI_ALIYUN_NODE_DIR", "").strip()
    if env:
        return env
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(root, NODE_SOLVER_REL_DIR)


def _node_child_env() -> dict:
    """Окружение без mitm/proxy/CA-переменных — минт идёт напрямую с этого хоста."""
    env = dict(os.environ)
    for var in _NODE_DROP_VARS:
        env.pop(var, None)
    return env


def mint_via_node(scene_id: str = DEFAULT_SCENE_ID, prefix: str = DEFAULT_PREFIX,
                  region: str = DEFAULT_REGION, timeout_s: int = 90, attempts: int = 2,
                  log_line=print, solver_dir: str = "", node_bin: str = "node") -> dict:
    """Минт param процессом `node solver.js <scene> <region> <prefix>`.

    Возвращает словарь того же вида, что `solve_aliyun` (`solved`/`param`/…),
    плюс `source: "node"`. Коды solver.js: 0 — success (печатает `VERIFY_PARAM=`),
    2 — pe-stall (штатный старт; лечится немедленным ретраем), 3…6 — ошибки.
    Как и мост, деградированный param (без `securityToken`) не принимаем.
    """
    _require_credentials()
    override = os.environ.get(NODE_SOLVER_CMD_ENV, "").strip()
    cwd = ""
    if override:
        cmd = shlex.split(override)       # хук: полная подмена команды, cwd вызывающего
    else:
        cwd = node_solver_dir(solver_dir)
        solver = os.path.join(cwd, "solver.js")
        if not os.path.isfile(solver):
            return {"solved": False, "param": None, "source": "node",
                    "error": f"node-солвер не найден: {solver}"}
        cmd = [node_bin, "solver.js", str(scene_id), str(region), str(prefix)]
    t0 = time.monotonic()
    last = ""
    tries = max(1, int(attempts))
    for i in range(1, tries + 1):
        try:
            proc = subprocess.run(cmd, cwd=cwd or None, env=_node_child_env(),
                                  capture_output=True, text=True,
                                  timeout=max(30, int(timeout_s)))
        except subprocess.TimeoutExpired:
            last = f"таймаут node-солвера ({timeout_s} с)"
            log_line(f"    [aliyun-node] попытка {i}/{tries}: {last}")
            continue
        except OSError as exc:
            return {"solved": False, "param": None, "source": "node",
                    "error": f"node не запускается: {exc}"}
        for line in (proc.stdout or "").splitlines():
            if line.startswith("VERIFY_PARAM="):
                param = line[len("VERIFY_PARAM="):].strip()
                if not param_is_strong(param):
                    return {"solved": False, "param": None, "source": "node",
                            "error": "node-солвер отдал деградированный param (нет securityToken)"}
                return {"solved": True, "param": param, "captcha_type": None,
                        "verify_code": "node", "verified": False, "source": "node",
                        "attempts": i, "elapsed": round(time.monotonic() - t0, 1)}
        tail = (proc.stderr or "").strip().splitlines()
        last = (f"rc={proc.returncode} {tail[-1][:160]}" if tail
                else f"rc={proc.returncode} без VERIFY_PARAM").strip()
        log_line(f"    [aliyun-node] попытка {i}/{tries}: {last}")
    return {"solved": False, "param": None, "source": "node",
            "error": last or "нет VERIFY_PARAM", "attempts": tries,
            "elapsed": round(time.monotonic() - t0, 1)}


def mint_param(scene_id: str = DEFAULT_SCENE_ID, prefix: str = DEFAULT_PREFIX,
               region: str = DEFAULT_REGION, timeout_s: int = 90,
               log_line=print, verify_host: str = "", extra_args=()) -> dict:
    """Минт отдельным процессом; результат — словарь `solve_aliyun`.

    Отдельный процесс обязателен: `asyncio.run` должен крутиться на главном
    потоке чистого процесса (в лаборатории вызов из чужого event loop давал 0/12).
    """
    _require_credentials()
    cmd = [sys.executable, "-m", "zai.aliyun_solver",
           "--scene", str(scene_id), "--prefix", str(prefix), "--region", str(region),
           "--timeout", str(int(timeout_s))] + [str(a) for a in extra_args]
    if verify_host:
        cmd += ["--verify-host", str(verify_host)]
    env = dict(os.environ)
    for var in ("PYTHONHOME", "PYTHONPATH", "LD_LIBRARY_PATH"):
        env.pop(var, None)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    t0 = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=root, env=env, capture_output=True, text=True,
                              timeout=max(30, int(timeout_s) + 60))
    except subprocess.TimeoutExpired:
        return {"solved": False, "error": f"таймаут процесса минта ({timeout_s} с)"}
    for line in (proc.stderr or "").splitlines():
        if line.strip():
            log_line("    [aliyun] " + line.strip())
    for line in reversed((proc.stdout or "").splitlines()):
        if line.startswith(RESULT_MARKER):
            try:
                res = json.loads(line[len(RESULT_MARKER):])
                res["wall_s"] = round(time.monotonic() - t0, 1)
                return res
            except Exception as exc:  # noqa: BLE001
                return {"solved": False, "error": f"не разобрал результат: {exc}"}
    return {"solved": False, "error": f"процесс минта не отдал результат (rc={proc.returncode})"}


if __name__ == "__main__":
    sys.exit(main())