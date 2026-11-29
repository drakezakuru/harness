"""Автосолвер Aliyun-слайдера для z.ai — захват АССЕТОВ + ballistic-драг.

Источник пикселей — ассеты виджета, не скриншоты (живой дамп 09.10: клип-скриншот
`#aliyunCaptcha-img-box` композитит САМ КУСОК, и детектор ловит его вместо выемки —
2 vs 220 при conf 0.895):

  IMG#aliyunCaptcha-img     — фон, data:URL; выемка = заинпейнченная область в нём,
                              есть сразу, до любого нажатия (mousedown её не меняет);
  IMG#aliyunCaptcha-puzzle  — кусок, отдельный RGBA-ассет-полоса; absolute left/top 0
                              внутри img-box, двигается через inline style.left;
                              непрозрачный bbox (α>16) = сам кусок.

Связь «ход ручки → ход куска» квадратичная (waguri + живой замер на нашем виджете:
+30px ручки → +6..9px куска):
    piece_rel(h) = 0.00355·h² + 0.0769·h − 0.004
Цель — от ФАКТИЧЕСКОЙ стартовой позиции куска:
    scale          = css_w / naturalWidth
    target_left_css = (gap_x − piece_x0) · scale
    p              = target_left_css − piece_left_css
    h              = invert_piece_rel(p), зажать h ≤ track_w − handle_w

Профиль драга — ballistic overshoot (A/B waguri: монотонный smoothstep 0/3 T001,
перелёт 6–11px + доводка 3/3 T001): захват 0→30px с DOM-проверкой движения куска →
монотонный ease-out до (h + перелёт) за ~63% времени → hold 0.16–0.26 с → доводка
2–4 мелкими шагами ТОЧНО в h → mouseup. Синтетических пауз нет, y-джиттер ≤1px,
суммарная длительность 0.75–1.5 с (план; человек 0.6–1.6 с по видео-GT).

VLM из первичного пути убран: вызывается только если YOLO И cv2 ничего не дали,
под env-гейтом ZAI_SLIDER_VLM=1 (функция vlm_find_gap сохранена для офлайн-разбора).

Ручной путь сохранён: install_mouse_tracker / mouse_trace / save_human_calibration /
calibration_ratio (калибровка 1.106 — кросс-чек, не источник дистанции) /
read_widget_gap (внутри читает выемку из ассета, скриншот — только фолбэк).
"""
import base64
import json
import math
import os
import random
import time
import urllib.request
from datetime import datetime

import cv2
import numpy as np

# ── калибровка по человеческому драгу ───────────────────────────────────────
# Ползунок, который оператор протащил руками до победы, — источник ЧЕСТНОЙ связки
# «ход ползунка → ход куска» на живой геометрии виджета: пишем старт/финиш курсора
# (пока кнопка нажата) и детект выемки до драга. Из этого выходит ratio
# (ползунок, px на 1 px куска) — теперь это только КРОСС-ЧЕК квадратики:
# quad-эквивалент записи ratio=1.106 (gap 199 → 226px ручки) = 1.137, Δ≈3%.
# Запись 1.683 в data/drag_calibration.json — мусор (ложный gap_x=139 из скриншота).
CALIBRATION_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "drag_calibration.json")

_MOUSE_TRACK_JS = """() => {
  if (!window.__zaiMouseTrack) {
    const t = {x0: null, x: null, down: false, done: false};
    window.__zaiMouseTrack = t;
    document.addEventListener('mousedown', (e) => {
      if (t.x0 === null) { t.x0 = e.clientX; }
      t.x = e.clientX; t.down = true;
    }, true);
    document.addEventListener('mousemove', (e) => { if (t.down) t.x = e.clientX; }, true);
    document.addEventListener('mouseup', () => { t.down = false; t.done = true; }, true);
  }
  return true;
}"""

_WIDGET_IMG_JS = """() => {
  const el = document.querySelector('#aliyunCaptcha-img, [class*=aliyunCaptcha-img]');
  if (!el) return '';
  if (el.tagName === 'IMG' && el.src) return el.src;
  const bg = getComputedStyle(el).backgroundImage || '';
  const m = bg.match(/url\\(["']?(data:image\\/[^"')]+)/);
  return m ? m[1] : '';
}"""

# Снимок виджета: на сцене z.ai селектор картинки не всегда попадает (фон может
# быть canvas/background-image/другой разметкой). Пиксели элемента надёжнее —
# но только в СТАРОМ фолбэке ручного пути: для детекта выемки скриншот негоден.
_WIDGET_SHOT_SELECTORS = (
    "#aliyunCaptcha-img-box", "#aliyunCaptcha-img-box img",
    "#aliyunCaptcha-img", "[class*=aliyunCaptcha-img]",
    "[class*=aliyunCaptcha] img", "#aliyunCaptcha-puzzle",
    "#captcha-element img", "[id*=captcha] img", "[class*=captcha] img",
    "iframe[src*=captcha]", "iframe[id*=captcha]", "iframe[class*=captcha]",
)

# Диагностика: карта картинок/канвасов страницы (печатаем, когда детект не снялся)
_WIDGET_DOM_JS = """() => {
  const out = [];
  const pick = (root, shadow) => {
    let els;
    try { els = root.querySelectorAll('img,canvas,iframe,[class*=aptcha],[id*=aptcha]'); }
    catch (e) { return; }
    for (const el of els) {
      if (out.length >= 20) return;
      if (el.shadowRoot) pick(el.shadowRoot, true);
      const r = el.getBoundingClientRect();
      if (!r.width && !r.height) continue;
      const src = el.tagName === 'IMG' ? String(el.src || '')
                : el.tagName === 'IFRAME' ? String(el.src || 'iframe!')
                : (getComputedStyle(el).backgroundImage || '');
      const how = src.startsWith('data:') ? 'data:' + (src.slice(5, 12))
                : (src ? src.slice(0, 40) : 'нет');
      out.push((shadow ? 'shadow>' : '') + [el.tagName, el.id || '-',
              String(el.className || '').slice(0, 30),
              Math.round(r.width) + 'x' + Math.round(r.height), how].join('|'));
    }
  };
  pick(document, false);
  if (!out.length) out.push('НИЧЕГО: в документе нет img/canvas/iframe/captcha-*');
  return out;
}"""

# Крупные картинки/канвасы/iframe страницы (в т.ч. shadow root) — старый фолбэк
# ручного пути read_widget_gap.
_WIDGET_BG_JS = """() => {
  const out = [];
  const seen = new Set();
  const visit = (root) => {
    let els;
    try { els = root.querySelectorAll('img,canvas,iframe,[class*=aptcha],[id*=aptcha]'); }
    catch (e) { return; }
    for (const el of els) {
      if (out.length >= 8) return;
      if (el.shadowRoot) visit(el.shadowRoot);
      if (seen.has(el)) continue;
      seen.add(el);
      const r = el.getBoundingClientRect();
      if (r.width < 100 || r.height < 80) continue;
      const tag = el.tagName;
      let src = '';
      if (tag === 'IMG') src = String(el.src || '');
      else if (tag === 'CANVAS') { try { src = el.toDataURL(); } catch (e) { src = ''; } }
      else if (tag === 'IFRAME') src = 'IFRAME';
      else {
        const bg = getComputedStyle(el).backgroundImage || '';
        const m = bg.match(/url\\(["']?([^"')]+)/);
        src = m ? m[1] : '';
      }
      out.push({tag: tag, id: el.id || '', w: Math.round(r.width),
                h: Math.round(r.height), src: src.slice(0, 4 << 20)});
    }
  };
  visit(document);
  return out;
}"""

# Геометрия + src обоих ассетов виджета (light DOM и shadow roots). Возвращает
# только ЧИСЛА и src — байты декодирует Python (canvas/fetch тоже он).
_ASSETS_JS = """() => {
  const imgs = [];
  const walk = (root) => {
    let els;
    try { els = root.querySelectorAll('img'); } catch (e) { return; }
    for (const el of els) { imgs.push(el); }
    let all;
    try { all = root.querySelectorAll('*'); } catch (e) { return; }
    if (all.length > 4000) return;
    for (const el of all) { if (el.shadowRoot) walk(el.shadowRoot); }
  };
  walk(document);
  const rect = (el) => { const r = el.getBoundingClientRect();
    return {x: r.x, y: r.y, w: r.width, h: r.height}; };
  const pieceLeft = (el) => {
    if (!el) return null;
    const l = parseFloat(el.style.left);
    if (!isNaN(l)) return l;
    const tr = getComputedStyle(el).transform;
    if (tr && tr !== 'none') {
      const m = tr.match(/matrix[^)]*\\(([^)]+)\\)/);
      if (m) { const v = m[1].split(',').map(Number);
        return v.length >= 16 ? v[12] : v[4]; }
    }
    return 0;
  };
  let bg = null, pz = null;
  for (const i of imgs) { if (i.id === 'aliyunCaptcha-img') { bg = i; break; } }
  for (const i of imgs) { if (i.id === 'aliyunCaptcha-puzzle') { pz = i; break; } }
  if (!bg) {
    for (const i of imgs) {
      const s = String(i.src || '') + ' ' + String(i.id || '') + ' ' + String(i.className || '');
      if (i.naturalWidth > 0 && (s.includes('Captcha-img') || s.includes('inpainted'))) { bg = i; break; }
    }
  }
  if (!pz) {
    for (const i of imgs) {
      const s = String(i.src || '') + ' ' + String(i.id || '') + ' ' + String(i.className || '');
      if (i.naturalWidth > 0 && (s.includes('Captcha-puzzle') || s.includes('bitwise_and'))) { pz = i; break; }
    }
  }
  const box = document.querySelector('#aliyunCaptcha-img-box');
  const handle = document.querySelector('#aliyunCaptcha-sliding-slider');
  const track = handle ? handle.parentElement : null;
  return {
    ok: !!(bg && bg.naturalWidth),
    why: bg ? '' : 'нет IMG#aliyunCaptcha-img с naturalWidth>0',
    bg: bg ? {src: String(bg.src || ''), nat_w: bg.naturalWidth, nat_h: bg.naturalHeight,
              rect: rect(bg)} : null,
    pz: pz ? {src: String(pz.src || ''), nat_w: pz.naturalWidth, nat_h: pz.naturalHeight,
              rect: rect(pz), left: pieceLeft(pz)} : null,
    img_box: box ? rect(box) : null,
    handle: handle ? rect(handle) : null,
    track_w: track ? track.getBoundingClientRect().width : null,
    piece_left: pieceLeft(pz),
    has_overlay: !!document.querySelector('#aliyunCaptcha-overlay'),
  };
}"""

# Смена челленджа: идентификатор фона + certifyId (refresh = новый челлендж целиком).
_WIDGET_SIG_JS = """() => {
  const i = document.querySelector('#aliyunCaptcha-img');
  const c = document.querySelector('#aliyunCaptcha-certifyId');
  return (i ? String(i.src || '').slice(-96) : '') + '|' + (c ? String(c.textContent || '').trim() : '');
}"""

# Позиция куска в CSS px: style.left (так двигает виджет), затем transform.
_PIECE_LEFT_JS = """() => {
  const p = document.querySelector('#aliyunCaptcha-puzzle, [id*=Captcha-puzzle]');
  if (!p) return null;
  const l = parseFloat(p.style.left);
  if (!isNaN(l)) return l;
  const tr = getComputedStyle(p).transform;
  if (tr && tr !== 'none') {
    const m = tr.match(/matrix[^)]*\\(([^)]+)\\)/);
    if (m) { const v = m[1].split(',').map(Number);
      return v.length >= 16 ? v[12] : v[4]; }
  }
  return 0;
}"""

_MIN_WIDGET_W = 200      # уже — это иконка/логотип, не фон капчи
_MIN_GAP = 120           # для ручного пути/снимков: выемка ближе 120px не встречалась
_MIN_GAP_NO_PIECE = 20   # без piece-инфы берём только явно ненулевой gap (анти self-match x=0)

# ── квадратичная связка ручки и куска ───────────────────────────────────────
# Empirical quadratic fit waguri: piece_rel(hx) = A*hx² + B*hx + C (residual ~0),
# подтверждён живым замером на нашем виджете (+30px ручки → +6..9px куска) и
# человеческой калибровкой (invert(199) = 226px ручки против человеческих 220).
_PIECE_COEF = (0.00355, 0.0769, -0.004)

# ── профиль драга (ballistic overshoot) ─────────────────────────────────────
_OVERSHOOT_MIN, _OVERSHOOT_MAX = 6.0, 11.0   # перелёт, px
_HOLD_MIN, _HOLD_MAX = 0.16, 0.26            # удержание перед доводкой, с
_GRAB_PX = 30.0                              # «захват»: медленные 0→30px
_GRAB_SEC = 0.12                             # длительность захвата, с
_GRAB_MIN_MOVE = 2.0                         # кусок не сдвинулся — не зацепили
_MAIN_FRACTION = 0.63                        # доля суммарного времени на основной ход
_DUR_BASE, _DUR_PER_PX = 0.66, 0.0038        # T = base + per_px*h, с
_DUR_MIN, _DUR_MAX = 0.75, 1.50              # T зажать (факт с CDP-оверхедом ≈ 1.6)
_CORR_MIN, _CORR_FLOOR = 0.08, 0.04          # время доводки: цель / пол
_MIN_HANDLE_DIST = 10.0                      # меньше не тянем (и не считаем осмысленным)
_CONF_MIN = 0.35                             # порог уверенности детекта (контракт B1)
_VLM_ENV = "ZAI_SLIDER_VLM"                  # =1 — разрешить VLM как последний фолбэк


# ── чистая математика (тесты: tests/test_slider_drag.py) ────────────────────
def piece_rel(h: float) -> float:
    """Сдвиг куска (CSS px) при ходе ручки h (CSS px) — квадратичный фит."""
    a, b, c = _PIECE_COEF
    return a * h * h + b * h + c


def invert_piece_rel(target: float) -> float:
    """Обратная квадратика: ход ручки под нужный сдвиг куска target (≥0)."""
    a, b, c = _PIECE_COEF
    t = max(0.0, float(target))
    disc = b * b - 4 * a * (c - t)
    return (-b + math.sqrt(max(disc, 0.0))) / (2 * a)


def target_left_css(gap_x: float, piece_x0: float, scale: float) -> float:
    """Целевой left куска в CSS px: (gap_x − piece_x0) · scale (всё в native → CSS)."""
    return (float(gap_x) - float(piece_x0 or 0.0)) * float(scale or 1.0)


def required_piece_shift(target_left: float, piece_left_css: float | None) -> float:
    """Сколько куску надо проехать: от ФАКТИЧЕСКОГО старта, а не от нуля."""
    return float(target_left) - float(piece_left_css or 0.0)


def handle_distance_for(piece_shift: float, track_w: float | None,
                        handle_w: float | None, min_dist: float = _MIN_HANDLE_DIST):
    """Дистанция ручки под сдвиг куска, зажатая в [min_dist, track_w − handle_w]."""
    if piece_shift <= 0:
        return None
    h = invert_piece_rel(piece_shift)
    max_cmd = float(track_w or 0.0) - float(handle_w or 0.0)
    if max_cmd < min_dist:
        return None
    return float(min(max(h, min_dist), max_cmd))


def _norm_dts(weights, total: float):
    s = sum(weights) or 1.0
    return [w / s * total for w in weights]


def grab_verdict(moved: float | None, pred: float,
                 min_move: float = _GRAB_MIN_MOVE) -> dict:
    """ЧИСТАЯ проверка захвата (без page): зацепили ли кусок фазой grab.

    Возвращает {'grabbed','reason','note'}:
      * moved is None            — позиция куска не читается: не наказываем, тянем;
      * pred < min_move          — захват короче, чем сам порог движения (малая
        цель: grab_end = 0.45·h < ~13px, кусок за это время физически не может
        уехать на 2px) — судим ОТНОСИТЕЛЬНО: недобор < половины предсказания =
        не зацепили, иначе тянем и помечаем 'too-small-to-check' (иначе ложный
        «не зацепили» → бесконечный refresh);
      * |moved| < min_move       — кусок не сдвинулся: не зацепили, отпустить;
      * |moved| вне [0.5·pred, 2·pred] — кусок поехал не по квадратике: тянем,
        но помечаем расхождение для лога (сигнал «вариант с другой геометрией»).
    """
    if moved is None:
        return {"grabbed": True, "reason": "no-piece-read", "note": ""}
    if pred < min_move:
        # Абсолютный порог неприменим: захват короче самого порога (малая цель,
        # grab_end = 0.45·h), и зацеленный кусок физически не уедет на min_move.
        # Судим ОТНОСИТЕЛЬНО предсказания: явный недобор (< половины) — не зацепили.
        if abs(moved) < 0.5 * pred:
            return {"grabbed": False, "reason": "not-grabbed", "note": ""}
        note = (f"кусок {moved:+.1f}px против предсказания {pred:.2f}px"
                if moved > 2.0 * pred else "")
        return {"grabbed": True, "reason": "too-small-to-check", "note": note}
    if abs(moved) < min_move:
        return {"grabbed": False, "reason": "not-grabbed", "note": ""}
    if moved < 0.5 * pred or moved > 2.0 * pred:
        return {"grabbed": True, "reason": "ok",
                "note": f"квадратика не сходится — кусок {moved:+.1f}px "
                        f"(предсказание {pred:.1f}px)"}
    return {"grabbed": True, "reason": "ok", "note": ""}


def plan_drag(h: float, rng=None, y_amp: float = 1.0) -> dict:
    """ЧИСТЫЙ генератор траектории (без page/сна): план драга под дистанцию h.

    Фазы: grab (0→30px, медленно) → main (монотонный ease-out до h+перелёт) →
    hold (пауза 0.16–0.26 с) → correct (2–4 мелких шага ТОЧНО в h). Координаты
    точек — СМЕЩЕНИЯ от точки нажатия (px), y — джиттер (|y| ≤ y_amp).
    """
    rng = rng or random.Random()
    h = max(0.0, float(h))
    over = rng.uniform(_OVERSHOOT_MIN, _OVERSHOOT_MAX)
    hold = rng.uniform(_HOLD_MIN, _HOLD_MAX)
    total = min(_DUR_MAX, max(_DUR_MIN, _DUR_BASE + _DUR_PER_PX * h))
    t_grab = _GRAB_SEC
    t_main = _MAIN_FRACTION * total
    t_corr = total - t_grab - t_main - hold
    if t_corr < _CORR_MIN:                      # hold не влезает — сдвигаем к минимуму
        hold = max(_HOLD_MIN, hold - (_CORR_MIN - t_corr))
        t_corr = total - t_grab - t_main - hold
    if t_corr < _CORR_FLOOR:                    # и это не влезло — подрезаем основной ход
        t_main = max(0.30, total - t_grab - hold - _CORR_FLOOR)
        t_corr = max(_CORR_FLOOR, total - t_grab - t_main - hold)
    peak = h + over
    grab_end = _GRAB_PX if h >= 60.0 else max(4.0, 0.45 * h)
    grab_end = min(grab_end, 0.6 * peak)        # крошечная цель — захват короче

    points = []
    n_grab = 5
    for i, dt in enumerate(_norm_dts([rng.uniform(0.8, 1.2) for _ in range(n_grab)], t_grab), 1):
        points.append({"x": grab_end * i / n_grab, "y": rng.uniform(-0.8, 0.8) * y_amp,
                       "dt": dt, "phase": "grab"})
    grab_index = len(points) - 1

    n_main = int(min(40, max(20, round(t_main / 0.024))))
    for i, dt in enumerate(_norm_dts([rng.uniform(0.85, 1.15) for _ in range(n_main)], t_main), 1):
        t = i / n_main
        ease = 1.0 - (1.0 - t) ** 3             # ballistic: быстрый старт, медленный подход
        points.append({"x": grab_end + (peak - grab_end) * ease,
                       "y": math.sin(i * 0.8) * rng.uniform(0.35, 1.0) * y_amp,
                       "dt": dt, "phase": "main"})

    points.append({"x": peak, "y": rng.uniform(-0.5, 0.5) * y_amp, "dt": hold, "phase": "hold"})

    n_corr = rng.randint(2, 4)                  # доводка: 2–4 мелких шага точно в h
    corr = list(_norm_dts([rng.uniform(0.8, 1.2) for _ in range(n_corr)], t_corr))
    for j, dt in enumerate(corr, 1):
        t = j / n_corr
        x = h if j == n_corr else peak + (h - peak) * t
        points.append({"x": x, "y": rng.uniform(-0.7, 0.7) * y_amp,
                       "dt": dt, "phase": "correct"})

    return {
        "points": points, "grab_index": grab_index, "grab_end": grab_end,
        "target": h, "overshoot": over, "peak": peak, "hold": hold,
        "duration": sum(p["dt"] for p in points),
        "piece_grab_pred": piece_rel(grab_end),
        "phases": {"grab": t_grab, "main": t_main, "hold": hold, "correct": t_corr},
    }


# ── захват ассетов виджета ──────────────────────────────────────────────────
def _frame_list(page):
    try:
        return list(page.frames) or [page]
    except Exception:  # noqa: BLE001
        return [page]


def _b64_from_data_url(src: str) -> bytes | None:
    try:
        return base64.b64decode(src.split(",", 1)[1])
    except Exception:  # noqa: BLE001
        return None


def _data_url_to_bytes(value) -> bytes | None:
    if isinstance(value, str) and value.startswith("data:image"):
        return _b64_from_data_url(value)
    return None


_FETCH_JS = """async (u) => {
  try {
    const r = await fetch(u, {credentials: 'omit'});
    if (!r.ok) return '';
    const b = await r.blob();
    return await new Promise((res) => {
      const fr = new FileReader();
      fr.onload = () => res(String(fr.result || ''));
      fr.onerror = () => res('');
      fr.readAsDataURL(b);
    });
  } catch (e) { return ''; }
}"""

_CANVAS_JS = """(u) => {
  try {
    let el = null;
    for (const i of document.querySelectorAll('img')) {
      if (String(i.src || '') === u && i.naturalWidth) { el = i; break; }
    }
    if (!el) return '';
    const c = document.createElement('canvas');
    c.width = el.naturalWidth; c.height = el.naturalHeight;
    c.getContext('2d').drawImage(el, 0, 0);
    return c.toDataURL('image/png');
  } catch (e) { return ''; }
}"""


def _load_src_bytes(frame, src: str, log=None) -> tuple[bytes, str]:
    """Байты по src: data:URL → fetch в контексте страницы → canvas → urllib."""
    if not src:
        return b"", "none"
    if src.startswith("data:image"):
        raw = _b64_from_data_url(src)
        return (raw or b""), ("data-url" if raw else "bad-data")
    if src.startswith("http"):
        try:                                     # страница сама сходит (её origin/прокси)
            got = _data_url_to_bytes(frame.evaluate(_FETCH_JS, src))
            if got:
                return got, "page-fetch"
        except Exception:  # noqa: BLE001
            pass
        try:                                     # без сети: canvas по уже загруженной IMG
            got = _data_url_to_bytes(frame.evaluate(_CANVAS_JS, src))
            if got:
                return got, "canvas"
        except Exception:  # noqa: BLE001
            pass
        try:                                     # наш процесс (последний сетевой шанс)
            with urllib.request.urlopen(src, timeout=8) as resp:
                return resp.read(), "urllib"
        except Exception:  # noqa: BLE001
            pass
        if log:
            log(f"    [ассеты] не вытянул src {src[:60]!r}")
        return b"", "fail"
    return b"", "unknown"


def _assets_from_dom(frame, data: dict, log=None) -> dict | None:
    bg = data.get("bg") or {}
    pz = data.get("pz") or {}
    bg_png, bg_how = _load_src_bytes(frame, bg.get("src") or "", log)
    pz_png, pz_how = (b"", "none")
    if pz.get("src"):
        pz_png, pz_how = _load_src_bytes(frame, pz.get("src") or "", log)
    if not bg_png:
        return None
    bg_rect = bg.get("rect") or {}
    pz_rect = pz.get("rect") or {}
    css_w = float(bg_rect.get("w") or 0.0)
    css_h = float(bg_rect.get("h") or 0.0)
    nat_w = int(bg.get("nat_w") or 0)
    nat_h = int(bg.get("nat_h") or 0)
    scale = (css_w / nat_w) if (css_w > 0 and nat_w > 0) else 1.0
    handle = data.get("handle") or {}
    img_box = data.get("img_box") or {}
    handle_box = None
    if handle:
        handle_box = {"x": float(handle.get("x") or 0.0), "y": float(handle.get("y") or 0.0),
                      "width": float(handle.get("w") or 0.0),
                      "height": float(handle.get("h") or 0.0)}
    return {
        "bg_png": bg_png, "pz_png": pz_png,
        "css_w": css_w, "css_h": css_h, "nat_w": nat_w, "nat_h": nat_h,
        "scale": float(scale),
        "handle_box": handle_box,
        "track_w": float(data.get("track_w") or 0.0),
        "piece_left_css": data.get("piece_left"),
        "img_box_rect": {"x": float(img_box.get("x") or 0.0),
                         "y": float(img_box.get("y") or 0.0),
                         "w": float(img_box.get("w") or 0.0),
                         "h": float(img_box.get("h") or 0.0)} if img_box else None,
        "piece_box_rect": {"x": float(pz_rect.get("x") or 0.0),
                           "y": float(pz_rect.get("y") or 0.0),
                           "w": float(pz_rect.get("w") or 0.0),
                           "h": float(pz_rect.get("h") or 0.0)} if pz_rect else None,
        "piece_nat_w": int(pz.get("nat_w") or 0), "piece_nat_h": int(pz.get("nat_h") or 0),
        "method": "asset",
        "bg_source": bg_how, "pz_source": pz_how,
        "has_overlay": bool(data.get("has_overlay")),
    }


def _assets_by_screenshot(page, log=None) -> dict | None:
    """КРАЙНИЙ случай (для ручного пути/офлайна): пиксели = скриншот элементов.

    Для детекта выемки это заведомо ненадёжно (в клип попадает кусок) — auto_solve
    такие ассеты принимает только как «не тянем», а read_widget_gap оставляет как
    последний фолбэк.
    """
    shot = geom = None
    for fr in _frame_list(page):
        for sel in ("#aliyunCaptcha-img-box", "#aliyunCaptcha-img"):
            try:
                loc = fr.locator(sel).first
                if not loc.count():
                    continue
                box = loc.bounding_box() or {}
                if (box.get("width") or 0) < _MIN_WIDGET_W:
                    continue
                shot = loc.screenshot()
                break
            except Exception:  # noqa: BLE001
                continue
        for sel in ("#aliyunCaptcha-puzzle",):
            try:
                loc = fr.locator(sel).first
                if not loc.count():
                    continue
                geom = loc.bounding_box() or {}
                break
            except Exception:  # noqa: BLE001
                continue
        if shot:
            break
    if not shot:
        return None
    return {
        "bg_png": shot, "pz_png": b"", "css_w": 0.0, "css_h": 0.0, "nat_w": 0, "nat_h": 0,
        "scale": 1.0, "handle_box": None, "track_w": 0.0, "piece_left_css": None,
        "img_box_rect": None, "piece_box_rect": geom, "piece_nat_w": 0, "piece_nat_h": 0,
        "method": "screenshot", "bg_source": "screenshot", "pz_source": "none",
        "has_overlay": False,
    }


def capture_widget_assets(page, log=None, screenshot_fallback: bool = True) -> dict | None:
    """Фон+кусок виджета из АССЕТОВ по всем фреймам (shadow roots тоже).

    Возвращает {bg_png, pz_png, css_w, css_h, nat_w, nat_h, scale, handle_box,
    track_w, piece_left_css, img_box_rect, method, bg_source, pz_source, …} или
    None. Фолбэк-цепочка на каждый src: data:URL → fetch в контексте страницы →
    canvas → urllib; и только потом (screenshot_fallback=True) — скриншоты с
    пометкой method='screenshot'.
    """
    best = None
    for fr in _frame_list(page):
        try:
            data = fr.evaluate(_ASSETS_JS)
        except Exception as exc:  # noqa: BLE001
            if log:
                log(f"    [ассеты] фрейм не опросился: {exc}")
            continue
        if not isinstance(data, dict) or not data.get("ok"):
            continue
        cand = _assets_from_dom(fr, data, log=log)
        if not cand or not cand.get("bg_png"):
            continue
        score = (2 if cand.get("pz_png") else 0) + (1 if cand.get("handle_box") else 0)
        if best is None or score > best[0]:
            best = (score, cand)
    if best:
        cand = best[1]
        if log:
            log(f"    [ассеты] фон {len(cand['bg_png'])}b ({cand['bg_source']}), "
                f"кусок {len(cand['pz_png'])}b ({cand['pz_source']}), "
                f"css={cand['css_w']:.0f}x{cand['css_h']:.0f} nat={cand['nat_w']}x{cand['nat_h']} "
                f"scale={cand['scale']:.4f}")
        return cand
    if screenshot_fallback:
        return _assets_by_screenshot(page, log=log)
    return None


def install_mouse_tracker(page) -> bool:
    """Слушатель движений мыши (только с нажатой кнопкой) — для калибровки по человеку."""
    try:
        return bool(page.evaluate(_MOUSE_TRACK_JS))
    except Exception:  # noqa: BLE001
        return False


def mouse_trace(page) -> dict:
    """Что наслушал трекер: {x0, x, done} (пусто — трекер не поставлен)."""
    try:
        return page.evaluate("() => window.__zaiMouseTrack || {}") or {}
    except Exception:  # noqa: BLE001
        return {}


def _widget_candidates(page):
    """Крупные картинки/канвасы по ВСЕМ фреймам (старый путь read_widget_gap)."""
    out = []
    for fr in _frame_list(page):
        try:
            cands = fr.evaluate(_WIDGET_BG_JS) or []
        except Exception:  # noqa: BLE001
            continue
        for c in cands:
            if isinstance(c, dict):
                out.append(c)
    return out


def _detect_from_bytes(bg_png: bytes, pz_png: bytes, log=None, note=""):
    """detect_gap_x (замороженный интерфейс B1) → (gap_x, conf) | None."""
    from . import aliyun_solver
    if not bg_png:
        return None
    try:
        det = aliyun_solver.detect_gap_x(bg_png, pz_png or b"")
    except TypeError:                            # совместимость: старый detect_gap_x(back)
        try:
            det = aliyun_solver.detect_gap_x(bg_png)
        except Exception as exc:  # noqa: BLE001
            if log:
                log(f"    [калибровка] detect упал ({note}): {exc}")
            return None
    except Exception as exc:  # noqa: BLE001
        if log:
            log(f"    [калибровка] detect упал ({note}): {exc}")
        return None
    if log:
        log(f"    [калибровка] detect ({note}) → {det}")
    if det and str(det.get("method") or "") != "cv2-fail" \
            and int(det.get("gap_x") or 0) >= _MIN_GAP:
        return int(det["gap_x"]), float(det.get("confidence") or 0.0)
    return None


def read_widget_gap(page, log=None):
    """Детект выемки → (gap_x, conf) | None. Для КАЛИБРОВКИ ручного драга.

    Порядок: ассеты виджета (data:URL) → картинки DOM по фреймам → снимок
    элемента (диагностический фолбэк). Выемка в ассете есть сразу, до нажатия.
    """
    assets = capture_widget_assets(page, log=None, screenshot_fallback=False)
    if assets and assets.get("bg_png"):
        got = _detect_from_bytes(assets["bg_png"], assets.get("pz_png") or b"",
                                 log=log, note="asset")
        if got:
            return got

    # ── старый путь: пиксели картинок/канвасов из любого фрейма ────────────
    cands = _widget_candidates(page)
    if log:
        log(f"    [калибровка] кандидатов: {len(cands)}")
    dumped = False
    for c in cands:
        if int(c.get("w") or 0) < _MIN_WIDGET_W:
            continue                                  # иконки 20x20 мимо
        src = c.get("src")
        raw, how = b"", "none"
        if isinstance(src, str) and src.startswith("data:image"):
            raw, how = (_b64_from_data_url(src) or b""), "data-url"
        elif isinstance(src, str) and src.startswith("http"):
            try:
                with urllib.request.urlopen(src, timeout=8) as resp:
                    raw, how = resp.read(), "urllib"
            except Exception:  # noqa: BLE001
                raw = b""
        if log:
            log(f"    [калибровка] кандидат {c.get('tag')}|{c.get('id') or '-'}|"
                f"{c.get('w')}x{c.get('h')}|байт={len(raw)} ({how})")
        if raw and log and not dumped:
            dumped = True
            try:  # сырой кадр виджета — для офлайн-разбора
                dbg = os.path.join(os.path.dirname(CALIBRATION_PATH), "..", "debug")
                os.makedirs(dbg, exist_ok=True)
                with open(os.path.join(dbg, f"calib_{datetime.now():%H%M%S}.png"), "wb") as fh:
                    fh.write(raw)
            except Exception:  # noqa: BLE001
                pass
        got = _detect_from_bytes(raw, b"", log=log,
                                 note=f"{c.get('tag')}#{c.get('id') or '-'}")
        if got:
            return got
        if c.get("src") == "IFRAME" or c.get("tag") == "IFRAME":
            for fr in _frame_list(page):
                for sel in ("iframe", f"iframe#{c['id']}" if c.get("id") else "iframe"):
                    try:
                        loc = fr.locator(sel).first
                        if not loc.count():
                            continue
                        box = loc.bounding_box() or {}
                        if (box.get("width") or 0) < _MIN_WIDGET_W:
                            continue
                        shot = loc.screenshot()
                    except Exception:  # noqa: BLE001
                        continue
                    got = _detect_from_bytes(shot, b"", log=log, note=f"iframe-shot:{sel}")
                    if got:
                        return got

    # ── крайний фолбэк: снимок элемента (в клип попадает кусок — ненадёжно) ─
    for fr in _frame_list(page):
        for sel in _WIDGET_SHOT_SELECTORS:
            try:
                loc = fr.locator(sel).first
                if not loc.count():
                    continue
                box = loc.bounding_box() or {}
                if (box.get("width") or 0) < _MIN_WIDGET_W:
                    continue
                shot = loc.screenshot()
            except Exception:  # noqa: BLE001
                continue
            got = _detect_from_bytes(shot, b"", log=log, note=f"shot:{sel}")
            if got:
                return got

    if log:
        try:
            dom = page.evaluate(_WIDGET_DOM_JS) or []
        except Exception:  # noqa: BLE001
            dom = []
        log("    [калибровка] виджет не поймался, карта дерева (в т.ч. shadow):")
        for row in dom:
            log("      " + str(row))
    return None


def save_human_calibration(gap_x: int, dx: float, email: str = "", log=print):
    """Записать калибровку ручного драга: ratio = ход ползунка / выемка."""
    try:
        if not gap_x or dx <= 0:
            return None
        ratio = round(float(dx) / float(gap_x), 3)
        if not (0.2 <= ratio <= 5.0):
            return None
        os.makedirs(os.path.dirname(CALIBRATION_PATH), exist_ok=True)
        try:
            with open(CALIBRATION_PATH, encoding="utf-8") as fh:
                samples = json.load(fh)
            if not isinstance(samples, list):
                samples = []
        except Exception:  # noqa: BLE001
            samples = []
        samples.append({"ratio": ratio, "gap_x": int(gap_x), "dx": round(float(dx), 1),
                        "at": datetime.now().isoformat(timespec="seconds"), "email": email})
        tmp = CALIBRATION_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(samples[-50:], fh, ensure_ascii=False, indent=1)
        os.replace(tmp, CALIBRATION_PATH)
        log(f"    [калибровка] человеческий драг: ratio={ratio} (ход {dx:.0f}px на выемку {gap_x}px)")
        return ratio
    except Exception as exc:  # noqa: BLE001
        log(f"    [калибровка] не записалась: {exc}")
        return None


def calibration_ratio(limit: int = 20):
    """Медианный ratio из ручных драгов (data/drag_calibration.json) или None.

    Кросс-чек квадратики, НЕ источник дистанции. Запись 1.683 (ложный gap=139)
    портит медиану, если наберётся — поэтому в логе автосолвера она не участвует.
    """
    try:
        with open(CALIBRATION_PATH, encoding="utf-8") as fh:
            samples = json.load(fh)
    except Exception:  # noqa: BLE001
        return None
    vals = []
    for s in samples[-limit:] if isinstance(samples, list) else []:
        try:
            v = float(s.get("ratio"))
        except Exception:  # noqa: BLE001
            continue
        if 0.2 <= v <= 5.0:
            vals.append(v)
    if not vals:
        return None
    vals.sort()
    return vals[len(vals) // 2]


# ── цепочка авто-прохода капчи ──────────────────────────────────────────────
# Шаг 1 (дешёвый, без человека): минт проводного `captcha_verify_param` модулем
# zai/aliyun_solver.py в своём headless-окне → подстановка param в запрос
# signin/signup страницы (fetch+XHR-хук). Слайдер тогда вообще не поднимается.
# Шаг 2 (если минт не удался): ин-пейдж автосолвер (ниже в этом файле).
# Шаг 3 — ручной слайдер: им управляет вызывающий флоу (oauth/run_oauth2.py,
# баннер «СЛАЙДЕР!»), и он обязан оставаться рабочим при выключенном шаге 1.
def aliyun_config():
    """Настройки авто-минта из zai/config.py (без импорта на уровне модуля)."""
    from . import config
    return {
        "enabled": bool(getattr(config, "ALIYUN_CAPTCHA_ENABLED", False)),
        "scene": getattr(config, "ALIYUN_SCENE_ID", ""),
        "prefix": getattr(config, "ALIYUN_PREFIX", ""),
        "region": getattr(config, "ALIYUN_REGION", "cn"),
        "verify_host": getattr(config, "ALIYUN_VERIFY_HOST", ""),
        "timeout": int(getattr(config, "ALIYUN_TIMEOUT", 90) or 90),
        "attempts": int(getattr(config, "ALIYUN_ATTEMPTS", 12) or 12),
        "referer": getattr(config, "ALIYUN_REFERER", "https://zcode.z.ai/"),
        "origin": getattr(config, "ALIYUN_ORIGIN", "https://zcode.z.ai/__solver"),
        "require_t001": bool(getattr(config, "ALIYUN_REQUIRE_T001", False)),
        "node": bool(getattr(config, "ALIYUN_NODE_SOLVER", True)),
        "node_dir": getattr(config, "ALIYUN_NODE_DIR", ""),
        "node_timeout": int(getattr(config, "ALIYUN_NODE_TIMEOUT", 120) or 120),
        "node_attempts": int(getattr(config, "ALIYUN_NODE_ATTEMPTS", 3) or 3),
    }


def install_param_override(page, param=None, log=print):
    """Поставить хук подмены в запросах страницы (init-script, до навигации).

    Хук читает `window.__zaiCaptchaParam` в момент запроса, поэтому ставим его
    заранее, а значение кладём `set_param` уже после минта."""
    from . import aliyun_solver
    try:
        page.add_init_script(aliyun_solver.build_override_js())
    except Exception as exc:  # noqa: BLE001
        log(f"    [aliyun] хук подмены param не поставлен: {exc}")
        return False
    if param:
        return set_param(page, param, log=log)
    return True


def hook_installed(page):
    """Поставлен ли хук подмены в текущем документе страницы."""
    try:
        return bool(page.evaluate("() => !!window.__zaiParamHook"))
    except Exception:  # noqa: BLE001
        return False


def set_param(page, param, log=print):
    """Положить готовый param в окно страницы — он подставится в следующий signin."""
    try:
        page.evaluate("(p) => { window.__zaiCaptchaParam = p; }", param)
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"    [aliyun] param не доехал до страницы: {exc}")
        return False


def param_injected(page):
    """Сколько запросов ушло с подменённым param (для лога/диагностики)."""
    try:
        return int(page.evaluate("() => window.__zaiParamInjected || 0") or 0)
    except Exception:  # noqa: BLE001
        return 0


def mint_and_arm(page, log=print, budget_s=None, cfg=None, require_t001=None):
    """Шаг 1 цепочки: минт param (отдельный процесс) + подстановка в страницу.

    Возвращает {'ok': bool, 'param': str|None, 'reason': str, 'result': dict}.
    """
    from . import aliyun_solver
    cfg = cfg or aliyun_config()
    if not cfg["enabled"]:
        return {"ok": False, "param": None, "reason": "авто-минт выключен", "result": {}}
    budget = int(budget_s or cfg["timeout"])
    strict = cfg["require_t001"] if require_t001 is None else require_t001
    # сцена/префикс/регион — живые (client/configs z.ai, как у моста); config.py — фолбэк
    live = aliyun_solver.live_captcha_cfg()
    scene = live.get("scene") or cfg["scene"]
    prefix = live.get("prefix") or cfg["prefix"]
    region = live.get("region") or cfg["region"]
    log(f"    [aliyun] минт param: сцена {scene}/{prefix}/{region} "
        f"({'живая' if live else 'config'}), бюджет {budget} с")
    res = None
    if cfg.get("node", True):
        # node-солвер моста: param отдаёт сам SDK в окне реального origin — на живой
        # сцене это единственный путь, который пропускает эдж (см. zai/aliyun_solver.py)
        res = aliyun_solver.mint_via_node(
            scene_id=scene, prefix=prefix, region=region,
            timeout_s=int(cfg.get("node_timeout", 120) or 120),
            attempts=int(cfg.get("node_attempts", 3) or 3),
            log_line=log, solver_dir=cfg.get("node_dir", ""))
        if res.get("solved") and res.get("param"):
            log("    [aliyun] param от node-солвера моста — вердикт T001 не нужен, "
                "param уже прошёл device-VM SDK")
        else:
            log(f"    [aliyun] node-солвер не дал param: {res.get('error')} — пробую свой модуль")
            res = None
    if res is None:
        res = aliyun_solver.mint_param(
            scene_id=scene, prefix=prefix, region=region,
            timeout_s=budget, log_line=log, verify_host=cfg["verify_host"],
            extra_args=(["--attempts", str(cfg["attempts"])]
                        + (["--require-t001"] if strict else [])
                        + (["--referer", cfg["referer"]] if cfg["referer"] else [])
                        + (["--origin", cfg["origin"]] if cfg["origin"] else [])))
    res = dict(res)
    if not res.get("solved") or not res.get("param"):
        reason = res.get("error") or res.get("last_verify_code") or "нет param"
        log(f"    [aliyun] минт не удался: {reason}")
        return {"ok": False, "param": None, "reason": str(reason), "result": res}
    param = res["param"]
    if not hook_installed(page):
        # флоу не ставил init-script — патчим документ на месте (до запроса успеваем)
        try:
            page.evaluate("() => { " + aliyun_solver.build_override_js() + " }")
        except Exception as exc:  # noqa: BLE001
            log(f"    [aliyun] хук подмены param не поставлен: {exc}")
    ok = set_param(page, param, log=log)
    source = res.get("source") or "модуль"
    verdict = res.get("verify_code") or "—"
    unverified = "" if (res.get("verified") or source == "node") else ", НЕ подтверждён T001"
    log(f"    [aliyun] param готов ({len(param)} симв., источник {source}, "
        f"тип {res.get('captcha_type') or '?'}, вердикт {verdict}{unverified}) → в запрос логина")
    return {"ok": bool(ok), "param": param,
            "reason": "" if ok else "param не доехал до страницы", "result": res}


def auto_solve_with_chain(page, log=print, budget_s=None, max_attempts=8,
                          ask_dir=None, captured=None):
    """Полная авто-цепочка: минт param → ин-пейдж автосолвер.

    Возвращает 'minted' | 'solved' | False. Ручной путь не трогаем — он снаружи.
    """
    res = mint_and_arm(page, log=log, budget_s=budget_s)
    if res["ok"]:
        return "minted"
    if auto_solve(page, log=log, max_attempts=max_attempts, ask_dir=ask_dir,
                  captured=captured):
        return "solved"
    return False

# ── VLM-детектор (фолбэк под env-гейтом; для офлайн-разбора) ────────────────
# Переменные окружения: VLM_API_BASE (напр. http://127.0.0.1:PORT/v1),
# VLM_API_KEY, VLM_MODEL (напр. gemini-2.0-flash / gpt-4o-mini / qwen-vl).
# В автосолвере НЕ первичный: waguri намерили 0/6 на локализации выемки.
VLM_PROMPT = (
    "This image is a slider-captcha analysis: a picture with a coordinate grid "
    "(vertical red lines every 50px, labeled with their X value at the bottom) "
    "and a local-contrast map that makes the DARKENED puzzle-piece-shaped HOLE "
    "glow bright. Find the bright glowing puzzle-shaped hole. Answer ONLY with "
    "JSON, no other text: {\"x\": <X of the hole's LEFT edge in pixels, using "
    "the grid labels>, \"confidence\": <0-1>}"
)


def make_vlm_image(bg_png: bytes) -> bytes:
    """Карта локального контраста + красная сетка каждые 50px с подписями X."""
    bg = cv2.imdecode(np.frombuffer(bg_png, np.uint8), cv2.IMREAD_COLOR)
    g = cv2.cvtColor(bg, cv2.COLOR_BGR2GRAY).astype(np.float32)
    dark = 255.0 - g
    local = cv2.boxFilter(dark, -1, (51, 51))
    rel = np.clip((dark - local) * 2.2, 0, 255).astype(np.uint8)
    vis = cv2.applyColorMap(rel, cv2.COLORMAP_INFERNO)
    h, w = vis.shape[:2]
    for gx in range(50, w, 50):
        cv2.line(vis, (gx, 0), (gx, h - 14), (0, 0, 255), 1)
        cv2.putText(vis, str(gx), (gx - 12, h - 3), cv2.FONT_HERSHEY_SIMPLEX, 0.32, (255, 255, 255), 1)
    ok, enc = cv2.imencode(".png", vis)
    return enc.tobytes() if ok else bg_png


def vlm_find_gap(bg_png: bytes) -> tuple[int, float] | None:
    base = os.environ.get("VLM_API_BASE", "")
    key = os.environ.get("VLM_API_KEY", "")
    model = os.environ.get("VLM_MODEL", "")
    if not (base and key and model):
        return None
    try:
        grid_png = make_vlm_image(bg_png)
        b64 = base64.b64encode(grid_png).decode()
        body = json.dumps({
            "model": model,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": VLM_PROMPT},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ]}],
            "max_tokens": 3000,
        }).encode()
        req = urllib.request.Request(
            base.rstrip("/") + "/chat/completions", data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=90) as r:
            resp = json.load(r)
        msg = resp["choices"][0]["message"]
        text = (msg.get("content") or "") + "\n" + (msg.get("reasoning_content") or "")
        import re
        cands = re.findall(r'\{[^{}]*"x"\s*:\s*\d+[^{}]*\}', text)
        if not cands:
            nums = re.findall(r'"x"\s*[:=]\s*(\d+)', text)
            if nums:
                return int(nums[-1]), 0.7
            return None
        m = json.loads(cands[-1])
        if isinstance(m.get("x"), (int, float)):
            return int(m["x"]), float(m.get("confidence", 0.8))
    except Exception:
        return None
    return None


def find_gap(bg_png: bytes, piece_png: bytes) -> tuple[int, float]:
    """X выемки: композит куска (по alpha) на средний тон фона + TM_CCOEFF_NORMED.

    Офлайн-утилита (в продовом пути не используется: там detect_gap_x из B1)."""
    bg = cv2.imdecode(np.frombuffer(bg_png, np.uint8), cv2.IMREAD_UNCHANGED)
    pz = cv2.imdecode(np.frombuffer(piece_png, np.uint8), cv2.IMREAD_UNCHANGED)
    if bg is None or pz is None:
        raise RuntimeError("пустые скриншоты капчи")
    if bg.ndim == 3 and bg.shape[2] == 4:
        bg = bg[:, :, :3]
    bg_g = cv2.cvtColor(bg, cv2.COLOR_BGR2GRAY).astype(np.float32)
    if pz.ndim == 3 and pz.shape[2] == 4:
        a = pz[:, :, 3].astype(np.float32) / 255.0
        pz_rgb = pz[:, :, :3]
        pz_g = (cv2.cvtColor(pz_rgb, cv2.COLOR_BGR2GRAY).astype(np.float32)
                if pz_rgb.ndim == 3 else pz_rgb.astype(np.float32))
        comp = pz_g * a + float(bg_g.mean()) * (1 - a)   # кусок на среднем тоне
    elif pz.ndim == 3:
        comp = cv2.cvtColor(pz, cv2.COLOR_BGR2GRAY).astype(np.float32)
    else:
        comp = pz.astype(np.float32)
    comp = np.ascontiguousarray(comp, dtype=np.float32)
    img = np.ascontiguousarray(bg_g, dtype=np.float32)
    if comp.shape[0] > img.shape[0] or comp.shape[1] > img.shape[1]:
        raise RuntimeError("кусок больше фона")
    res = cv2.matchTemplate(img, comp, cv2.TM_CCOEFF_NORMED)
    _, max_val, _, max_loc = cv2.minMaxLoc(res)
    return max_loc[0], float(max_val)


# ── состояние виджета и результат ───────────────────────────────────────────
def _passed(page) -> bool:
    js = """() => {
        const vis = e => !!e.getClientRects().length;
        const nodes = document.querySelectorAll('[class*="aliyun"], [id*="aliyun"], [class*="captcha"]');
        return [...nodes].some(e => vis(e) && /验证通过|验证成功|滑动成功|Slide completed|Verification passed|Slide successful/i.test(e.innerText || ''));
    }"""
    for fr in _frame_list(page):
        try:
            if fr.evaluate(js):
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _captcha_up(page) -> bool:
    js = """() => {
        const vis = e => !!(e && e.getClientRects().length) &&
            getComputedStyle(e).visibility !== 'hidden' && getComputedStyle(e).display !== 'none';
        const pop = document.querySelector('#aliyunCaptcha-window-popup, #aliyunCaptcha-window-float, [id*=aliyunCaptcha-window]');
        const img = document.querySelector('#aliyunCaptcha-img');
        return vis(pop) || vis(img);
    }"""
    for fr in _frame_list(page):
        try:
            if fr.evaluate(js):
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _piece_left(page):
    """Текущий left куска в CSS px (style.left → transform); None — не читается."""
    for fr in _frame_list(page):
        try:
            v = fr.evaluate(_PIECE_LEFT_JS)
        except Exception:  # noqa: BLE001
            continue
        if v is not None:
            try:
                return float(v)
            except Exception:  # noqa: BLE001
                continue
    return None


def _slide_left(page) -> float:
    """Совместимость: прежнее имя читки left куска (0.0, если не читается)."""
    v = _piece_left(page)
    return float(v) if v is not None else 0.0


def _widget_sig(page) -> str:
    for fr in _frame_list(page):
        try:
            s = fr.evaluate(_WIDGET_SIG_JS)
        except Exception:  # noqa: BLE001
            continue
        if s:
            return str(s)
    return ""


_REFRESH_SELECTORS = (
    "#aliyunCaptcha-btn-refresh",
    "button#aliyunCaptcha-btn-refresh",
    "[id*=btn-refresh]",
    "[class*=btn-refresh]",
    "[aria-label*=refresh i]",
    "[class*=refresh]",
)


def _refresh_challenge(page, log=None) -> bool:
    """Клик по кнопке обновления челленджа (новый челлендж целиком).

    Ищем по всем фреймам и всем селекторам; видимость проверяем по bounding box.
    Если не нашли — пишем в лог, какие фреймы и селекторы смотрели, а не молчим.
    """
    seen = 0
    for fr in _frame_list(page):
        for sel in _REFRESH_SELECTORS:
            try:
                loc = fr.locator(sel)
                n = loc.count()
            except Exception:  # noqa: BLE001
                continue
            seen += n
            for i in range(min(n, 3)):
                try:
                    box = loc.nth(i).bounding_box()
                except Exception:  # noqa: BLE001
                    continue
                if not box or (box.get("width") or 0) <= 0 or (box.get("height") or 0) <= 0:
                    continue
                try:
                    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    if log:
                        log(f"    [слайдер-авто] refresh по {sel} (#{i})")
                    return True
                except Exception as exc:  # noqa: BLE001
                    if log:
                        log(f"    [слайдер-авто] refresh не кликнулся ({sel}): {exc}")
    if log:
        log(f"    [слайдер-авто] кнопка refresh не найдена "
            f"(фреймов={len(_frame_list(page))}, совпадений по селекторам={seen})")
    return False


def _wait_new_challenge(page, old_sig: str, budget_s: float = 6.0) -> bool:
    """Ждём смену челленджа (новый src фона / новый certifyId)."""
    t0 = time.time()
    while time.time() - t0 < budget_s:
        sig = _widget_sig(page)
        if sig and sig != old_sig:
            return True
        time.sleep(0.3)
    return False


def _ensure_handle_clickable(page, x: float, y: float, log=None) -> None:
    """Страховка от перехвата клика: если под точкой пелена — гасим её point-events.

    Живой дамп 09.10: у `#aliyunCaptcha-overlay` pointer-events:none, клик НЕ ест
    (elementFromPoint возвращает ручку во всех состояниях) — поэтому DOM на всякий
    случай не трогаем вообще, пелену гасим только если она реально перехватывает.
    """
    js = """(p) => {
        const el = document.elementFromPoint(p.x, p.y);
        return el ? ((el.id || '') + '|' + String(el.className || '')) : '';
    }"""
    try:
        who = page.evaluate(js, {"x": x, "y": y}) or ""
    except Exception:  # noqa: BLE001
        return
    if "overlay" not in str(who):
        return
    try:
        page.evaluate("""() => { const o = document.querySelector('#aliyunCaptcha-overlay');
            if (o) { o.style.pointerEvents = 'none'; } }""")
        if log:
            log(f"    [слайдер-авто] пелена перехватывала клик ({who}) — погасил pointer-events")
    except Exception:  # noqa: BLE001
        pass


# ── драг ────────────────────────────────────────────────────────────────────
def _drag_handle(page, sx: float, sy: float, plan: dict,
                 left_before=None, log=None) -> dict:
    """Исполнить план plan_drag от точки (sx, sy) мышью Playwright (тот же CDP).

    Проверка захвата: после фазы grab читаем left куска из DOM. Не сдвинулся
    (|Δ| < 2px) — отпускаем и говорим «не зацепили»; расхождение с квадратикой
    (quad(grab_end) ≈ 5.5px при 30px) больше чем вдвое — помечаем в лог.
    """
    rng = random.Random()
    points = plan["points"]
    gi = plan["grab_index"]
    trace = []                                        # покадровая запись (диагностика)
    t0 = time.perf_counter()

    def _mv(x, y, phase):
        page.mouse.move(x, y)
        trace.append({"t": round(time.perf_counter() - t0, 4), "x": round(x, 2),
                      "y": round(y, 2), "phase": phase})

    x_start = sx + rng.uniform(-1.5, 1.5)
    y_start = sy + rng.uniform(-0.8, 0.8)
    _mv(x_start, y_start, "approach")
    time.sleep(rng.uniform(0.03, 0.07))
    page.mouse.down()
    trace.append({"t": round(time.perf_counter() - t0, 4), "event": "down"})
    for pt in points[:gi + 1]:
        _mv(sx + pt["x"], sy + pt["y"], pt["phase"])
        time.sleep(pt["dt"])
    moved = None
    left_after = _piece_left(page)
    if left_before is not None and left_after is not None:
        moved = float(left_after) - float(left_before)
    pred = float(plan["piece_grab_pred"])
    verdict = grab_verdict(moved, pred)
    if not verdict["grabbed"]:
        page.mouse.up()
        trace.append({"t": round(time.perf_counter() - t0, 4), "event": "up",
                      "reason": verdict["reason"]})
        time.sleep(0.05)
        return {"grabbed": False, "piece_moved": moved, "piece_grab_pred": pred,
                "grab_reason": verdict["reason"], "trace": trace}
    if moved is None and log:
        log("    [слайдер-авто] позиция куска по DOM не читается — grab-check пропущен")
    elif verdict.get("note") and log:
        log(f"    [слайдер-авто] ВНИМАНИЕ: {verdict['note']} при ходе "
            f"{plan['grab_end']:.0f}px")
    elif verdict["reason"] == "too-small-to-check" and log:
        log(f"    [слайдер-авто] захват {plan['grab_end']:.1f}px слишком мал для "
            f"проверки (кусок ожидается на {pred:.2f}px) — grab-check пропущен")
    for pt in points[gi + 1:]:
        _mv(sx + pt["x"], sy + pt["y"], pt["phase"])
        time.sleep(pt["dt"])
    page.mouse.up()
    trace.append({"t": round(time.perf_counter() - t0, 4), "event": "up"})
    return {"grabbed": True, "piece_moved": moved, "piece_grab_pred": pred,
            "trace": trace, "trace_span_s": round(trace[-1]["t"], 4)}


def _gap_reject_reason(det, min_conf: float = _CONF_MIN) -> str:
    """Почему детект негоден ('' — годен). Мусорный гэп — не тянем, а refresh."""
    if not det:
        return "детект пуст"
    if str(det.get("method") or "") == "cv2-fail":
        return "cv2-fail"
    gap = det.get("gap_x")
    if gap is None:
        return "нет gap_x"
    gap = int(gap)
    if gap <= 0:
        return "gap<=0"
    if float(det.get("confidence") or 0.0) < min_conf:
        return f"conf<{min_conf}"
    piece = det.get("piece") or {}
    x0 = piece.get("x0", det.get("piece_x0"))
    pw = piece.get("w", det.get("piece_w"))
    if x0 is not None and pw:
        if gap < int(x0) + int(pw):
            return f"санити: gap {gap} левее/под куском (x0={x0}, w={pw})"
    elif gap < _MIN_GAP_NO_PIECE:
        return f"gap {gap} < {_MIN_GAP_NO_PIECE} без piece-инфы (само-матч?)"
    return ""


def _write_json(path: str, obj) -> None:
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=1, default=str)
    except Exception:  # noqa: BLE001
        pass


def _assets_export(assets: dict) -> dict:
    """Геометрия ассетов без байтов — в dom.json дебаг-дампа."""
    return {k: v for k, v in assets.items()
            if k not in ("bg_png", "pz_png") and isinstance(v, (int, float, str, bool, type(None), dict))}


def _dump_attempt(dbg: str, assets: dict, log=None) -> None:
    try:
        os.makedirs(dbg, exist_ok=True)
        if assets.get("bg_png"):
            with open(os.path.join(dbg, "bg.png"), "wb") as fh:
                fh.write(assets["bg_png"])
        if assets.get("pz_png"):
            with open(os.path.join(dbg, "pz.png"), "wb") as fh:
                fh.write(assets["pz_png"])
        _write_json(os.path.join(dbg, "dom.json"), _assets_export(assets))
    except Exception as exc:  # noqa: BLE001
        if log:
            log(f"    [слайдер-авто] дебаг-дамп не записался: {exc}")


def _dump_widget_shot(page, dbg: str, assets: dict) -> None:
    """Скриншот виджета как ДОП. улика (не источник пикселей)."""
    rect = assets.get("img_box_rect") or {}
    try:
        if rect.get("w") and rect.get("h"):
            page.screenshot(path=os.path.join(dbg, "widget.png"), clip={
                "x": max(0.0, rect["x"] - 2), "y": max(0.0, rect["y"] - 2),
                "width": rect["w"] + 4, "height": rect["h"] + 4})
        else:
            page.screenshot(path=os.path.join(dbg, "widget.png"))
    except Exception:  # noqa: BLE001
        pass


def auto_solve(page, log=print, max_attempts: int = 8, ask_dir: str | None = None,
               captured=None) -> bool:
    """Пройти слайдер сам: ассеты → детект → санити → ballistic-драг.

    Порядок попытки (главный урок провалов: НИКОГДА не тянуть с мусорным гэпом):
    виджет → capture_widget_assets → detect_gap_x(bg, pz) → если gap нет /
    'cv2-fail' / conf<0.35 / провалено санити (gap < piece.x0+piece.w) — клик
    refresh и следующий attempt.

    ask_dir: легаси-параметр логина; теперь туда кладётся картинка VLM-фолбэка
    (под env ZAI_SLIDER_VLM=1), ответ из answer.txt больше не читается.
    Дебаг: debug/<ts>_<attempt>/{bg,pz}.png + dom.json + detect.json + drag.json
    + widget.png.
    """
    def _won():
        if captured and captured():
            return True
        if _passed(page):
            return True
        try:
            return bool(page.evaluate("() => !!window.__captchaParam"))
        except Exception:  # noqa: BLE001
            return False

    dbg_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "debug")
    vlm_enabled = os.environ.get(_VLM_ENV) == "1"

    for attempt in range(1, max_attempts + 1):
        if _won():
            return True
        if not _captcha_up(page):
            time.sleep(1.0)
            continue
        stamp = f"{int(time.time())}_{attempt}"
        dbg = os.path.join(dbg_root, stamp)
        old_sig = _widget_sig(page)

        # 1) ассеты виджета (фон + кусок) — только из src, без скриншотов
        assets = capture_widget_assets(page, log=log)
        if not assets or not assets.get("bg_png"):
            log(f"    [слайдер-авто] {attempt}/{max_attempts}: ассеты виджета не снялись — refresh")
            _refresh_challenge(page, log=log)
            _wait_new_challenge(page, old_sig)
            continue
        _dump_attempt(dbg, assets, log=log)
        if assets.get("method") != "asset":
            # скриншотный фолбэк в проде не тянем: в клип попадает кусок (корень провалов)
            log(f"    [слайдер-авто] {attempt}/{max_attempts}: только скриншот "
                f"({assets.get('bg_source')}) — не тяну, refresh")
            _refresh_challenge(page, log=log)
            _wait_new_challenge(page, old_sig)
            continue

        # 2) детект выемки по чистым ассетам
        det = _detect_from_bytes_any(assets["bg_png"], assets.get("pz_png") or b"", log=log)
        if vlm_enabled and _vlm_worth_trying(det):
            # VLM — ТОЛЬКО если YOLO и cv2 ничего не дали, и только под env-гейтом.
            # ВАЖНО: честный «не нашёл» от B1 — это method='cv2-fail', а НЕ None
            # (замороженный интерфейс §3 всегда возвращает dict), поэтому проверяем
            # и его: иначе VLM-фолбэк недостижим (мёртвый код).
            log(f"    [слайдер-авто] YOLO и cv2 не дали выемку — VLM-фолбэк ({_VLM_ENV}=1)")
            vlm = None
            try:
                vlm = vlm_find_gap(assets["bg_png"])
            except Exception as exc:  # noqa: BLE001
                log(f"    [слайдер-авто] VLM упал: {exc}")
            if vlm:
                det = {"gap_x": int(vlm[0]), "confidence": float(vlm[1]),
                       "method": "vlm", "piece": None}
            if ask_dir:
                try:
                    os.makedirs(ask_dir, exist_ok=True)
                    with open(os.path.join(ask_dir, "slider_vlm_input.png"), "wb") as fh:
                        fh.write(make_vlm_image(assets["bg_png"]))
                except Exception:  # noqa: BLE001
                    pass
        _write_json(os.path.join(dbg, "detect.json"), det or {})

        reason = _gap_reject_reason(det)
        if reason:
            log(f"    [слайдер-авто] {attempt}/{max_attempts}: детект отбракован "
                f"({reason}: {det}) — refresh, не тяну")
            _refresh_challenge(page, log=log)
            _wait_new_challenge(page, old_sig)
            continue

        piece = (det.get("piece") or {})
        x0 = piece.get("x0", det.get("piece_x0")) or 0
        gap = int(det["gap_x"])
        scale = float(assets.get("scale") or 1.0)
        left0 = assets.get("piece_left_css")
        if left0 is None:
            left0 = 0.0
            log("    [слайдер-авто] стартовый left куска в DOM не читается — считаю от 0")
        target = target_left_css(gap, x0, scale)
        p_shift = required_piece_shift(target, left0)
        hb = assets.get("handle_box") or {}
        h = handle_distance_for(p_shift, assets.get("track_w"), hb.get("width"))
        if p_shift <= 0 or h is None:
            log(f"    [слайдер-авто] {attempt}/{max_attempts}: цель не сходится "
                f"(p={p_shift:.1f}, h={h}, трек={assets.get('track_w')}, "
                f"ручка={hb.get('width')}) — refresh")
            _refresh_challenge(page, log=log)
            _wait_new_challenge(page, old_sig)
            continue
        h_true = invert_piece_rel(p_shift)
        if abs(h - h_true) > 0.5:
            log(f"    [слайдер-авто] h зажат: {h_true:.1f} → {h:.1f} px "
                f"(трек − ручка = {float(assets.get('track_w') or 0) - float(hb.get('width') or 0):.1f})")
        log(f"    [слайдер-авто] {attempt}/{max_attempts}: gap={gap} conf="
            f"{float(det.get('confidence') or 0):.2f} ({det.get('method')}), x0={x0}, "
            f"scale={scale:.4f}, left0={left0:.1f} → target={target:.1f}, p={p_shift:.1f}px, "
            f"h={h:.1f}px")

        if not hb or not hb.get("width"):
            log("    [слайдер-авто] ручки нет — refresh")
            _refresh_challenge(page, log=log)
            _wait_new_challenge(page, old_sig)
            continue
        sx = float(hb["x"]) + float(hb["width"]) / 2
        sy = float(hb["y"]) + float(hb["height"]) / 2
        _ensure_handle_clickable(page, sx, sy, log=log)

        plan = plan_drag(h)
        drag_info = {
            "handle": {"cx": sx, "cy": sy, "w": hb.get("width")},
            "gap_x": gap, "piece_x0": x0, "scale": scale, "piece_left_css": left0,
            "target_left_css": target, "piece_shift": p_shift, "h": h, "h_true": h_true,
            "overshoot": plan["overshoot"], "hold": plan["hold"],
            "duration_plan": plan["duration"], "grab_end": plan["grab_end"],
            "piece_grab_pred": plan["piece_grab_pred"],
        }
        _write_json(os.path.join(dbg, "drag.json"), drag_info)
        _dump_widget_shot(page, dbg, assets)

        res = _drag_handle(page, sx, sy, plan, left_before=left0, log=log)
        trace = res.pop("trace", [])
        drag_info.update(res)
        _write_json(os.path.join(dbg, "drag.json"), drag_info)
        try:
            with open(os.path.join(dbg, "trace.jsonl"), "w", encoding="utf-8") as fh:
                for row in trace:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass
        if not res.get("grabbed"):
            log(f"    [слайдер-авто] драг не цепляет (кусок Δ={res.get('piece_moved')}px) — "
                f"отпускаю, refresh")
            _refresh_challenge(page, log=log)
            _wait_new_challenge(page, old_sig)
            continue

        # позиция куска сразу после отпускания: попал ли он в выемку (диагностика)
        left_after_up = _piece_left(page)
        drag_info["piece_left_after_up"] = left_after_up
        drag_info["target_error_px"] = (None if left_after_up is None
                                        else round(float(left_after_up) - target, 2))
        _write_json(os.path.join(dbg, "drag.json"), drag_info)
        log(f"    [слайдер-авто] после отпускания: кусок left={left_after_up}, "
            f"цель={target:.1f}, ошибка={drag_info['target_error_px']}px")

        time.sleep(1.6)                              # ждём вердикт/перерисовку виджета
        if _won():
            log("    [слайдер-авто] ✔ пройдено")
            drag_info["verdict"] = "won"
            _write_json(os.path.join(dbg, "drag.json"), drag_info)
            return True
        drag_info["verdict"] = "not-won"
        drag_info["piece_left_after_wait"] = _piece_left(page)
        _write_json(os.path.join(dbg, "drag.json"), drag_info)
        log(f"    [слайдер-авто] не прошло (h={h:.1f}, gap={gap}) — refresh")
        _refresh_challenge(page, log=log)
        _wait_new_challenge(page, old_sig)
    return False


def _vlm_worth_trying(det) -> bool:
    """Стоит ли звать VLM: детект пуст либо честный отказ B1 ('cv2-fail').

    B1 по контракту §3 возвращает dict и на «не нашёл» отдаёт method='cv2-fail',
    а не None. Поэтому детект-гейт VLM обязан ловить и этот случай, иначе фолбэк
    никогда не сработает. Найденный (даже слабый) gap сюда не попадает — VLM не
    первичен и не должен подменять численный ответ.
    """
    if det is None:
        return True
    if str(det.get("method") or "") == "cv2-fail":
        return True
    return det.get("gap_x") is None


def _detect_from_bytes_any(bg_png: bytes, pz_png: bytes, log=None):
    """detect_gap_x из B1 без порогов (пороги — у вызывающего: _gap_reject_reason)."""
    from . import aliyun_solver
    try:
        return aliyun_solver.detect_gap_x(bg_png, pz_png or b"")
    except TypeError:                                # совместимость: старый detect_gap_x(back)
        try:
            return aliyun_solver.detect_gap_x(bg_png)
        except Exception as exc:  # noqa: BLE001
            if log:
                log(f"    [слайдер-авто] detect упал: {exc}")
            return None
    except Exception as exc:  # noqa: BLE001
        if log:
            log(f"    [слайдер-авто] detect упал: {exc}")
        return None