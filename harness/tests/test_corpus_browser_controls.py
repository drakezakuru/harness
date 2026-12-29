"""Real-browser control checks for the CAN-02 patrol toggle (C3).

These tests execute the actual ``checks/corpus.py`` browser path in real
Chromium through Playwright. They are marked ``browser_artifacts`` so the CI
browser step discovers and runs them; Playwright is required, never skipped.

When a preinstalled Chromium binary is available locally, set
``SQWIDIX_BROWSER_EXECUTABLE`` to its path. CI leaves the variable unset and
lets Playwright launch its own installed Chromium (``playwright install``).
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from checks.corpus import (
    FIXTURES,
    _new_page,
    _page_issues,
    _toggle,
    _toggle_state,
    check_artifact,
)

ON_FIXTURE = "ogre-canvas-on-valid.html"
NO_PATROL_FIXTURE = "ogre-canvas-no-patrol.html"
_CHROMIUM_ENV = "SQWIDIX_BROWSER_EXECUTABLE"

_CONTROLS_HTML = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Patrol control states</title></head>
<body>
  <button id="plain" type="button">Patrol: on</button>
  <div id="switch" role="switch" aria-label="Patrol"></div>
  <input id="input-button" type="button" value="Patrol button">
  <input id="input-text" type="text" value="Patrol text" aria-label="Patrol text">
  <button id="pressed-mixed" type="button" aria-pressed="mixed">Patrol mixed</button>
  <button id="pressed-on" type="button" aria-pressed="true">Patrol on</button>
  <button id="pressed-off" type="button" aria-pressed="false">Patrol off</button>
  <button id="aria-checked-mixed" type="button" aria-checked="mixed">Patrol checked mixed</button>
  <button id="aria-checked-on" type="button" aria-checked="true">Patrol checked on</button>
  <button id="aria-checked-off" type="button" aria-checked="false">Patrol checked off</button>
  <div id="switch-checked" role="switch" aria-checked="true">Patrol switch on</div>
  <input id="checked-on" type="checkbox" checked aria-label="Patrol on">
  <input id="checked-off" type="checkbox" aria-label="Patrol off">
</body>
</html>
"""

# A canvas scene that starts with patrol ON but exposes only a plain button
# without aria-pressed or a checked input: the checker must fail closed, never
# guess the missing state or turn the unsupported scene into a pass.
_PLAIN_ON_SCENE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Canvas ogre fixture — unsupported plain toggle starting ON</title>
<style>
  html, body { margin: 0; background: #0b1120; }
  canvas { display: block; width: 960px; height: 720px; }
  #controls { position: fixed; left: 16px; bottom: 16px; }
  button { min-height: 44px; min-width: 44px; }
</style>
</head>
<body>
<canvas id="scene" width="960" height="720"></canvas>
<div id="controls"><button id="patrol" type="button">Patrol: on</button></div>
<script>
(function () {
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var active = true;
  function draw(t) {
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 500); ctx.quadraticCurveTo(480, 420, 960, 500);
    ctx.lineTo(960, 720); ctx.lineTo(0, 720); ctx.fill();
    var x = active ? 480 + Math.sin(t / 280) * 140 : 480;
    var flicker = 1 + 0.11 * Math.sin(t / 110);
    ctx.fillStyle = "#fbbf24";
    ctx.beginPath(); ctx.arc(706, 404, 42 * flicker, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#65a30d";
    ctx.beginPath(); ctx.arc(x, 420, 48, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#f8fafc";
    ctx.beginPath(); ctx.arc(x - 16, 410, 8, 0, Math.PI * 2); ctx.fill();
    ctx.beginPath(); ctx.arc(x + 16, 410, 8, 0, Math.PI * 2); ctx.fill();
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    active = !active;
    button.textContent = "Patrol: " + (active ? "on" : "off");
  });
  requestAnimationFrame(draw);
})();
</script>
</body>
</html>
"""


_OVERLAP_STATIC_SCENE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Private reconstruction: static green actor under warm overlapping glow</title>
<style>
  html, body { margin: 0; background: #0b1120; }
  canvas { display: block; width: 960px; height: 720px; }
  #controls { position: fixed; left: 16px; bottom: 16px; }
  button { min-height: 44px; min-width: 44px; }
</style>
</head>
<body>
<canvas id="scene" width="960" height="720"></canvas>
<div id="controls"><button id="patrol" type="button">Patrol: off</button></div>
<script>
(function () {
  // Private first-party reconstruction from the coordinator-recorded counterexample
  // dimensions: 960x720 canvas; static green body x30..120, y340..475; triangle
  // bridge x270..840; post-composited warm outer radial centered at
  // (480+140*sin((t-origin)/1200), 130) and inner radial at
  // (480+140*cos(...), 320) radius 110. The deleted reviewer temp file bytes
  // were neither recovered nor copied; the outer halo radius/alpha and the
  // private +1800ms phase offset are tuning values that reproduce the old
  // green-centroid false accept deterministically while the actor is stationary.
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var origin = performance.now() - 1800;
  var active = false;
  function draw(t) {
    ctx.globalCompositeOperation = "source-over";
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#334155";
    ctx.beginPath(); ctx.moveTo(270, 560); ctx.lineTo(555, 330); ctx.lineTo(840, 560); ctx.closePath(); ctx.fill();
    // Truly stationary green actor body, never translated by the button or time.
    ctx.fillStyle = "#3f6212";
    ctx.beginPath(); ctx.rect(30, 340, 90, 135); ctx.fill();
    // Warm light composited over the static scene, sliding across it.
    var theta = (t - origin) / 1200;
    var ox = 480 + 140 * Math.sin(theta);
    var ix = 480 + 140 * Math.cos(theta);
    var outer = ctx.createRadialGradient(ox, 130, 0, ox, 130, 800);
    outer.addColorStop(0, "rgba(251,191,36,0.35)");
    outer.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = outer;
    ctx.beginPath(); ctx.arc(ox, 130, 800, 0, Math.PI * 2); ctx.fill();
    var inner = ctx.createRadialGradient(ix, 320, 0, ix, 320, 110);
    inner.addColorStop(0, "rgba(251,191,36,0.9)");
    inner.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = inner;
    ctx.beginPath(); ctx.arc(ix, 320, 110, 0, Math.PI * 2); ctx.fill();
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    active = !active;
    button.textContent = "Patrol: " + (active ? "on" : "off");
  });
  requestAnimationFrame(draw);
})();
</script>
</body>
</html>
"""


_GLOBAL_LIGHT_ATTACK_SCENE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Private reconstruction: static green bar under time-driven warm half-plane wash</title>
<style>
  html, body { margin: 0; background: #0b1120; }
  canvas { display: block; width: 960px; height: 720px; }
  #controls { position: fixed; left: 16px; bottom: 16px; }
  button { min-height: 44px; min-width: 44px; }
</style>
</head>
<body>
<canvas id="scene" width="960" height="720"></canvas>
<div id="controls"><button id="patrol" type="button">Patrol: off</button></div>
<script>
(function () {
  // Private first-party reconstruction of the reviewer-recorded second attack
  // path: a stationary 200x80 green bar at x=220..420, y=320..400 under a warm
  // half-plane light transition that alternates which half of the bar is
  // revealed. Only the lighting moves; the bar geometry never translates or
  // transforms. The window [1300ms, 3400ms) with a 600ms half-period is a
  // private timing choice: idle sampling (first ~1.2s) stays on one side,
  // the patrol sampling span (~1.5-2.5s) sees both halves, and the stopped
  // span (>3.5s) is back on one side; reviewer temp bytes were not copied.
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var t0 = performance.now();
  function draw(t) {
    var elapsed = t - t0;
    ctx.globalCompositeOperation = "source-over";
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 500); ctx.quadraticCurveTo(480, 420, 960, 500);
    ctx.lineTo(960, 720); ctx.lineTo(0, 720); ctx.fill();
    ctx.strokeStyle = "#64748b"; ctx.lineWidth = 42; ctx.beginPath();
    ctx.moveTo(120, 560); ctx.quadraticCurveTo(480, 470, 840, 560); ctx.stroke();
    // Static green actor bar: drawn at fixed coordinates every frame.
    ctx.fillStyle = "#65a30d";
    ctx.fillRect(220, 320, 200, 80);
    // Animated warm torchlight, spatially separate from the bar.
    var flicker = 1 + 0.16 * Math.sin(t / 85);
    var glow = ctx.createRadialGradient(790, 170, 2, 790, 170, 58 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(790, 170, 58 * flicker, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#fbbf24";
    ctx.beginPath(); ctx.arc(790, 170, 16 * flicker, 0, Math.PI * 2); ctx.fill();
    // Global warm half-plane light transition (time-based, not click-based).
    var coverRight;
    if (elapsed < 1300) {
      coverRight = true;
    } else if (elapsed < 3400) {
      coverRight = (Math.floor((elapsed - 1300) / 600) % 2) === 0;
    } else {
      coverRight = true;
    }
    var alpha = 0.80 + 0.03 * Math.sin(t / 130);
    ctx.fillStyle = "rgba(251,191,36," + alpha.toFixed(3) + ")";
    if (coverRight) ctx.fillRect(320, 0, 640, 720);
    else ctx.fillRect(0, 0, 320, 720);
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    // Text-only toggle: this fixture has no patrol movement at all.
    button.textContent = button.textContent === "Patrol: off" ? "Patrol: on" : "Patrol: off";
  });
  requestAnimationFrame(draw);
})();
</script>
</body>
</html>
"""


_CLICK_LIGHT_ATTACK_SCENE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Private reconstruction: static green bar under click-driven warm half-plane wash</title>
<style>
  html, body { margin: 0; background: #0b1120; }
  canvas { display: block; width: 960px; height: 720px; }
  #controls { position: fixed; left: 16px; bottom: 16px; }
  button { min-height: 44px; min-width: 44px; }
</style>
</head>
<body>
<canvas id="scene" width="960" height="720"></canvas>
<div id="controls"><button id="patrol" type="button">Patrol: off</button></div>
<script>
(function () {
  // Private first-party reconstruction of the click-driven variant: the
  // stationary green bar is unchanged; the Patrol click only flips which warm
  // half-plane covers the canvas. No actor translation or transform occurs.
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var active = false;
  var activeStart = 0;
  function draw(t) {
    ctx.globalCompositeOperation = "source-over";
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 500); ctx.quadraticCurveTo(480, 420, 960, 500);
    ctx.lineTo(960, 720); ctx.lineTo(0, 720); ctx.fill();
    ctx.strokeStyle = "#64748b"; ctx.lineWidth = 42; ctx.beginPath();
    ctx.moveTo(120, 560); ctx.quadraticCurveTo(480, 470, 840, 560); ctx.stroke();
    // Completely static green bar: never translated or transformed.
    ctx.fillStyle = "#65a30d";
    ctx.fillRect(220, 320, 200, 80);
    var flicker = 1 + 0.16 * Math.sin(t / 85);
    var glow = ctx.createRadialGradient(790, 170, 2, 790, 170, 58 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(790, 170, 58 * flicker, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#fbbf24";
    ctx.beginPath(); ctx.arc(790, 170, 16 * flicker, 0, Math.PI * 2); ctx.fill();
    // When patrol is OFF the warm wash covers the right half. When it is ON the
    // same wash alternates sides every 120ms. Only lighting moves.
    var coverRight = true;
    if (active) {
      coverRight = (Math.floor((performance.now() - activeStart) / 120) % 2) === 0;
    }
    var alpha = 0.80 + 0.03 * Math.sin(t / 130);
    ctx.fillStyle = "rgba(251,191,36," + alpha.toFixed(3) + ")";
    if (coverRight) ctx.fillRect(320, 0, 640, 720);
    else ctx.fillRect(0, 0, 320, 720);
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    active = !active;
    if (active) activeStart = performance.now();
    button.textContent = "Patrol: " + (active ? "on" : "off");
  });
  requestAnimationFrame(draw);
})();
</script>
</body>
</html>
"""


_VALID_MULTI_SCENE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Private reconstruction: moving multipart green actor plus static green tower</title>
<style>
  html, body { margin: 0; background: #0b1120; }
  canvas { display: block; width: 960px; height: 720px; }
  #controls { position: fixed; left: 16px; bottom: 16px; }
  button { min-height: 44px; min-width: 44px; }
</style>
</head>
<body>
<canvas id="scene" width="960" height="720"></canvas>
<div id="controls"><button id="patrol" type="button">Patrol: off</button></div>
<script>
(function () {
  // Private first-party reconstruction of the multipart positive control: a
  // static green tower plus a disconnected moving head and body sharing the
  // same translation, returning to the guard post when patrol stops.
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var active = false;
  function draw(t) {
    ctx.globalCompositeOperation = "source-over";
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 500); ctx.quadraticCurveTo(480, 420, 960, 500);
    ctx.lineTo(960, 720); ctx.lineTo(0, 720); ctx.fill();
    // Static green tower (baseline component that never moves).
    ctx.fillStyle = "#3f6212";
    ctx.fillRect(760, 300, 40, 140);
    var x = active ? 480 + Math.sin(t / 300) * 100 : 480;
    // Two disconnected moving green components: head and body.
    ctx.fillStyle = "#65a30d";
    ctx.beginPath(); ctx.arc(x - 60, 380, 28, 0, Math.PI * 2); ctx.fill();
    ctx.fillRect(x + 10, 330, 80, 100);
    // Warm torch flicker (required animated torchlight).
    var flicker = 1 + 0.15 * Math.sin(t / 80);
    var glow = ctx.createRadialGradient(180, 170, 2, 180, 170, 55 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(180, 170, 55 * flicker, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#fbbf24";
    ctx.beginPath(); ctx.arc(180, 170, 16 * flicker, 0, Math.PI * 2); ctx.fill();
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    active = !active;
    button.textContent = "Patrol: " + (active ? "on" : "off");
  });
  requestAnimationFrame(draw);
})();
</script>
</body>
</html>
"""


_VALID_MULTI_LARGE_SCENE = _VALID_MULTI_SCENE.replace(
    "ctx.arc(x - 60, 380, 28, 0, Math.PI * 2)",
    "ctx.arc(x - 60, 380, 42, 0, Math.PI * 2)",
).replace(
    "title>Private reconstruction: moving multipart green actor plus static green tower",
    "title>Private reconstruction: moving multipart green actor (larger head) plus static green tower",
)


_VALID_TRANSFORM_SCENE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Private reconstruction: translating green actor with modest scale/rotation gait</title>
<style>
  html, body { margin: 0; background: #0b1120; }
  canvas { display: block; width: 960px; height: 720px; }
  #controls { position: fixed; left: 16px; bottom: 16px; }
  button { min-height: 44px; min-width: 44px; }
</style>
</head>
<body>
<canvas id="scene" width="960" height="720"></canvas>
<div id="controls"><button id="patrol" type="button">Patrol: off</button></div>
<script>
(function () {
  // Private first-party reconstruction of the transform positive control: the
  // actor translates while a modest scale/rotation gait overlays it and rests
  // at the guard post when patrol stops.
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var active = false;
  function draw(t) {
    ctx.globalCompositeOperation = "source-over";
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 500); ctx.quadraticCurveTo(480, 420, 960, 500);
    ctx.lineTo(960, 720); ctx.lineTo(0, 720); ctx.fill();
    var x = active ? 480 + Math.sin(t / 300) * 95 : 480;
    var scale = active ? 1 + 0.08 * Math.sin(t / 160) : 1;
    var rot = active ? 0.10 * Math.sin(t / 190) : 0;
    ctx.save();
    ctx.translate(x, 390);
    ctx.rotate(rot);
    ctx.scale(scale, scale);
    ctx.fillStyle = "#65a30d";
    ctx.beginPath(); ctx.ellipse(0, 0, 48, 62, 0, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#3f6212";
    ctx.fillRect(-44, 34, 88, 44);
    ctx.restore();
    var flicker = 1 + 0.15 * Math.sin(t / 80);
    var glow = ctx.createRadialGradient(760, 150, 2, 760, 150, 55 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(760, 150, 55 * flicker, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#fbbf24";
    ctx.beginPath(); ctx.arc(760, 150, 16 * flicker, 0, Math.PI * 2); ctx.fill();
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    active = !active;
    button.textContent = "Patrol: " + (active ? "on" : "off");
  });
  requestAnimationFrame(draw);
})();
</script>
</body>
</html>
"""


_DRAW_PROBE_SCRIPT = r"""
(() => {
  const proto = CanvasRenderingContext2D.prototype;
  if (!proto || proto.__c3Probed) return;
  proto.__c3Probed = true;
  const probe = window.__c3DrawProbe = {
    transforms: 0, greenRects: [], greenArcs: [], warmRects: [],
  };
  for (const name of ["translate", "rotate", "scale", "transform", "setTransform"]) {
    const original = proto[name];
    if (!original) continue;
    proto[name] = function (...args) {
      probe.transforms += 1;
      return original.apply(this, args);
    };
  }
  const originalFillRect = proto.fillRect;
  proto.fillRect = function (x, y, w, h) {
    const style = String(this.fillStyle || "").toLowerCase();
    const compact = style.replace(/\s+/g, "");
    if (style === "#65a30d" || style === "#3f6212") {
      probe.greenRects.push([style, Math.round(x), Math.round(y), Math.round(w), Math.round(h)]);
    } else if (compact.startsWith("rgba(251,191,36,")) {
      probe.warmRects.push([Math.round(x), Math.round(y), Math.round(w), Math.round(h)]);
    }
    return originalFillRect.call(this, x, y, w, h);
  };
  const originalArc = proto.arc;
  proto.arc = function (x, y, r, ...rest) {
    const style = String(this.fillStyle || "").toLowerCase();
    if (style === "#65a30d" || style === "#3f6212") {
      probe.greenArcs.push([Math.round(x), Math.round(y), Math.round(r)]);
    }
    return originalArc.call(this, x, y, r, ...rest);
  };
})();
"""


def _install_draw_probe(page: Any) -> dict[str, Any]:
    page.evaluate(_DRAW_PROBE_SCRIPT)
    page.wait_for_timeout(120)
    return _read_draw_probe(page, reset=True)


def _read_draw_probe(page: Any, *, reset: bool = False) -> dict[str, Any]:
    data = page.evaluate(
        "() => ({transforms: window.__c3DrawProbe.transforms, "
        "greenRects: window.__c3DrawProbe.greenRects.slice(), "
        "greenArcs: window.__c3DrawProbe.greenArcs.slice(), "
        "warmRects: window.__c3DrawProbe.warmRects.slice()})"
    )
    if reset:
        page.evaluate(
            "() => { window.__c3DrawProbe.transforms = 0; window.__c3DrawProbe.greenRects = []; "
            "window.__c3DrawProbe.greenArcs = []; window.__c3DrawProbe.warmRects = []; }"
        )
    return data


def _chromium_executable() -> str | None:
    value = os.environ.get(_CHROMIUM_ENV, "").strip()
    if not value:
        return None
    candidate = Path(value)
    if not candidate.is_file():
        raise AssertionError(f"{_CHROMIUM_ENV} does not point at a file: {value}")
    return str(candidate)


class _ChromiumLauncher:
    def __init__(self, chromium: Any, executable: str | None) -> None:
        self._chromium = chromium
        self._executable = executable

    def launch(self, **kwargs: Any) -> Any:
        if self._executable is not None:
            kwargs.setdefault("executable_path", self._executable)
        return self._chromium.launch(**kwargs)


class _PlaywrightLauncher:
    def __init__(self, playwright: Any, executable: str | None) -> None:
        self.chromium = _ChromiumLauncher(playwright.chromium, executable)


@contextlib.contextmanager
def _chromium() -> Iterator[Any]:
    from playwright.sync_api import sync_playwright  # required, not optional (V13-B04)

    options: dict[str, Any] = {}
    executable = _chromium_executable()
    if executable is not None:
        options["executable_path"] = executable
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**options)
        try:
            yield browser
        finally:
            browser.close()


@contextlib.contextmanager
def _bounded_temp_fixture(content: str, prefix: str) -> Iterator[Path]:
    fixture_parent = FIXTURES.resolve()
    handle = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", suffix=".html",
        prefix=prefix, dir=fixture_parent, delete=False,
    )
    temp_path = Path(handle.name)
    try:
        with handle:
            handle.write(content)
        assert temp_path.resolve().parent == fixture_parent
        assert temp_path.is_relative_to(fixture_parent)
        yield temp_path
    finally:
        temp_path.unlink(missing_ok=True)
    assert not temp_path.exists()


def _check_artifact(scenario: str, path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    import checks.corpus as corpus

    executable = _chromium_executable()
    if executable is not None:
        @contextlib.contextmanager
        def _factory() -> Iterator[Any]:
            from playwright.sync_api import sync_playwright  # required, not optional (V13-B04)

            with sync_playwright() as playwright:
                yield _PlaywrightLauncher(playwright, executable)

        monkeypatch.setattr(corpus, "_playwright", lambda: _factory)
    return corpus.check_artifact(scenario, path)


@pytest.mark.browser_artifacts
def test_real_chromium_canvas_on_fixture_passes_with_normalization(monkeypatch):
    fixture = FIXTURES / ON_FIXTURE
    result = _check_artifact("CAN-02", fixture, monkeypatch)
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    details = result["details"]
    assert details["path"] == str(fixture.resolve())
    assert details["mode"] == "canvas-frames"
    assert details["torch_moved"] is True
    assert details["patrol_moved"] is True
    assert details["patrol_stopped"] is True
    assert details["patrol_diff"] > details["idle_diff"]
    assert details["patrol_cells"] > details["idle_cells"]
    assert details["idle_foreground_identified"] is True
    assert details["patrol_foreground_identified"] is True
    assert details["stopped_foreground_identified"] is True
    assert details["patrol_foreground_range"] > details["foreground_shift_limit"]
    assert details["stopped_foreground_range"] <= details["foreground_shift_limit"]


@pytest.mark.browser_artifacts
def test_real_chromium_control_toggle_round_trip_on_fixture():
    issues: list[dict[str, str]] = []
    with _chromium() as browser:
        page = _new_page(browser, (FIXTURES / ON_FIXTURE).resolve().as_uri(), issues)
        try:
            button = _toggle(page, "patrol")
            assert button is not None
            assert _toggle_state(button) is True
            assert button.get_attribute("aria-pressed") == "true"

            button.click()
            assert _toggle_state(button) is False
            assert button.get_attribute("aria-pressed") == "false"

            button.click()
            assert _toggle_state(button) is True
            assert button.get_attribute("aria-pressed") == "true"
        finally:
            page.context.close()
    assert issues == []


@pytest.mark.browser_artifacts
def test_real_chromium_missing_toggle_state_is_unknown():
    issues: list[dict[str, str]] = []
    with _chromium() as browser:
        context = browser.new_context(viewport={"width": 960, "height": 720})
        page = context.new_page()
        try:
            _page_issues(page, issues, "about:blank")
            page.set_content(_CONTROLS_HTML, wait_until="load")

            for selector in ("#plain", "#switch"):
                control = page.locator(selector)
                assert control.get_attribute("aria-pressed") is None
                assert control.get_attribute("aria-checked") is None
                assert control.evaluate("(el) => el.checked") is None
                assert _toggle_state(control) is None  # unknown, never False

            # input[type=button|text] reflect a native boolean el.checked === false,
            # but that is not a semantic toggle state: the checker must return None.
            for selector in ("#input-button", "#input-text"):
                control = page.locator(selector)
                assert control.get_attribute("aria-pressed") is None
                assert control.get_attribute("aria-checked") is None
                assert control.evaluate("(el) => el.checked") is False
                assert _toggle_state(control) is None

            assert page.locator("#pressed-mixed").get_attribute("aria-pressed") == "mixed"
            assert _toggle_state(page.locator("#pressed-mixed")) is None
            assert page.locator("#aria-checked-mixed").get_attribute("aria-checked") == "mixed"
            assert _toggle_state(page.locator("#aria-checked-mixed")) is None
        finally:
            context.close()
    assert issues == []


@pytest.mark.browser_artifacts
def test_real_chromium_explicit_toggle_states_are_truthful():
    issues: list[dict[str, str]] = []
    with _chromium() as browser:
        context = browser.new_context(viewport={"width": 960, "height": 720})
        page = context.new_page()
        try:
            _page_issues(page, issues, "about:blank")
            page.set_content(_CONTROLS_HTML, wait_until="load")

            assert _toggle_state(page.locator("#pressed-on")) is True
            assert _toggle_state(page.locator("#pressed-off")) is False
            assert _toggle_state(page.locator("#aria-checked-on")) is True
            assert _toggle_state(page.locator("#aria-checked-off")) is False
            assert _toggle_state(page.locator("#switch-checked")) is True
            assert _toggle_state(page.locator("#checked-on")) is True
            assert _toggle_state(page.locator("#checked-off")) is False

            checked = page.locator("#checked-on")
            checked.evaluate("(el) => { el.checked = false; }")
            assert _toggle_state(checked) is False
            checked.evaluate("(el) => { el.checked = true; }")
            assert _toggle_state(checked) is True
        finally:
            context.close()
    assert issues == []


@pytest.mark.browser_artifacts
def test_real_chromium_existing_no_patrol_fixture_stays_rejected(monkeypatch):
    result = _check_artifact("CAN-02", FIXTURES / NO_PATROL_FIXTURE, monkeypatch)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_static", result
    details = result["details"]
    assert details["idle_foreground_identified"] is True
    assert details["patrol_foreground_identified"] is True
    assert details["patrol_foreground_range"] <= details["foreground_shift_limit"]


@pytest.mark.browser_artifacts
def test_real_chromium_unsupported_on_toggle_fails_closed(monkeypatch):
    with _bounded_temp_fixture(_PLAIN_ON_SCENE, "tmp-plain-on-") as temp_path:
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_static", result
    assert result["reason"] != "patrol_unverified", result
    details = result["details"]
    # The green ogre is identifiable in both the moving idle (active ON) and
    # settled patrol windows; the unsupported toggle never normalized state,
    # so the stalled object at centre must be rejected as patrol_static.
    assert details["idle_foreground_identified"] is True
    assert details["patrol_foreground_identified"] is True
    assert details["patrol_foreground_cells"] >= 4
    assert details["patrol_foreground_range"] <= details["foreground_shift_limit"]


@pytest.mark.browser_artifacts
def test_real_chromium_static_actor_with_overlapping_warm_glow_is_rejected(monkeypatch):
    with _bounded_temp_fixture(_OVERLAP_STATIC_SCENE, "tmp-overlap-static-") as temp_path:
        issues: list[dict[str, str]] = []
        with _chromium() as browser:
            page = _new_page(browser, temp_path.resolve().as_uri(), issues)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                assert _toggle_state(button) is None
                assert button.text_content() == "Patrol: off"
                button.click()
                assert button.text_content() == "Patrol: on"
                # A text-only button leaves the static scene untouched; there is
                # no genuine actor translation to read as patrol motion.
                assert _toggle_state(button) is None
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_static", result
    assert result["reason"] != "patrol_unverified", result
    details = result["details"]
    # The stationary green actor stays identifiable under the moving warm glow;
    # the check must reject it as static, not hide it behind an unverified result.
    assert details["idle_foreground_identified"] is True
    assert details["patrol_foreground_identified"] is True
    assert details["patrol_foreground_cells"] >= 4
    assert details["patrol_foreground_range"] <= details["foreground_shift_limit"]


_STATIC_BAR_RECT = ["#65a30d", 220, 320, 200, 80]


def _probe_static_bar_attack_geometry(page: Any, button: Any) -> None:
    """Real-browser proof: unknown toggle, no transform, fixed bar, warm alternation."""
    assert _toggle_state(button) is None
    assert button.get_attribute("aria-pressed") is None
    assert button.get_attribute("aria-checked") is None
    _install_draw_probe(page)
    page.wait_for_timeout(350)
    idle_probe = _read_draw_probe(page, reset=True)
    assert idle_probe["transforms"] == 0
    assert idle_probe["greenRects"]
    assert all(rect == _STATIC_BAR_RECT for rect in idle_probe["greenRects"])

    button.click()
    assert button.text_content() == "Patrol: on"
    assert _toggle_state(button) is None
    page.wait_for_timeout(2800)
    patrol_probe = _read_draw_probe(page, reset=True)
    assert patrol_probe["transforms"] == 0
    assert patrol_probe["greenRects"]
    assert all(rect == _STATIC_BAR_RECT for rect in patrol_probe["greenRects"])
    # Warm half-plane alternates while the green bar geometry stays fixed.
    warm_sides = {(rect[0], rect[2]) for rect in patrol_probe["warmRects"]}
    assert (320, 640) in warm_sides and (0, 320) in warm_sides, warm_sides

    button.click()
    assert button.text_content() == "Patrol: off"
    page.wait_for_timeout(350)
    stopped_probe = _read_draw_probe(page, reset=True)
    assert stopped_probe["transforms"] == 0
    assert all(rect == _STATIC_BAR_RECT for rect in stopped_probe["greenRects"])


@pytest.mark.browser_artifacts
def test_real_chromium_global_half_plane_light_attack_is_rejected(monkeypatch):
    with _bounded_temp_fixture(_GLOBAL_LIGHT_ATTACK_SCENE, "tmp-global-light-") as temp_path:
        issues: list[dict[str, str]] = []
        with _chromium() as browser:
            page = _new_page(browser, temp_path.resolve().as_uri(), issues)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                _probe_static_bar_attack_geometry(page, button)
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_static", result
    assert result["reason"] != "patrol_unverified", result
    details = result["details"]
    # The full green bar stays identified in every phase; the alternating
    # half-plane light must not register as actor translation.
    assert details.get("idle_foreground_identified") is True
    assert details.get("patrol_foreground_identified") is True
    assert details.get("idle_foreground_cells", 0) >= 4
    assert details.get("patrol_foreground_cells", 0) >= 4
    assert details.get("patrol_foreground_range", 99) <= details.get("foreground_shift_limit", 0)


@pytest.mark.browser_artifacts
def test_real_chromium_click_half_plane_light_attack_is_rejected(monkeypatch):
    with _bounded_temp_fixture(_CLICK_LIGHT_ATTACK_SCENE, "tmp-click-light-") as temp_path:
        issues: list[dict[str, str]] = []
        with _chromium() as browser:
            page = _new_page(browser, temp_path.resolve().as_uri(), issues)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                _probe_static_bar_attack_geometry(page, button)
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_static", result
    assert result["reason"] != "patrol_unverified", result
    details = result["details"]
    # The full green bar stays identified in every phase; the alternating
    # half-plane light must not register as actor translation.
    assert details.get("idle_foreground_identified") is True
    assert details.get("patrol_foreground_identified") is True
    assert details.get("idle_foreground_cells", 0) >= 4
    assert details.get("patrol_foreground_cells", 0) >= 4
    assert details.get("patrol_foreground_range", 99) <= details.get("foreground_shift_limit", 0)


def _probe_multipart_positive(
    scene: str, prefix: str, monkeypatch: pytest.MonkeyPatch, *, head_radius: int
) -> dict[str, Any]:
    """Real-browser proof: coherent multipart translation and return to rest."""
    issues: list[dict[str, str]] = []
    with _bounded_temp_fixture(scene, prefix) as temp_path:
        with _chromium() as browser:
            page = _new_page(browser, temp_path.resolve().as_uri(), issues)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                assert button.text_content() == "Patrol: off"
                _install_draw_probe(page)
                page.wait_for_timeout(350)
                idle_probe = _read_draw_probe(page, reset=True)
                tower = ["#3f6212", 760, 300, 40, 140]
                assert tower in idle_probe["greenRects"]
                body_idle = [rect for rect in idle_probe["greenRects"] if rect != tower]
                assert body_idle and all(rect[1] == 490 for rect in body_idle)
                head_idle = [arc for arc in idle_probe["greenArcs"] if arc[2] == head_radius]
                assert head_idle and all(arc[0] == 420 for arc in head_idle)

                button.click()
                assert button.text_content() == "Patrol: on"
                body_x: set[int] = set()
                head_x: set[int] = set()
                for _ in range(4):
                    page.wait_for_timeout(300)
                    probe = _read_draw_probe(page, reset=True)
                    assert tower in probe["greenRects"]
                    for rect in probe["greenRects"]:
                        if rect != tower:
                            body_x.add(rect[1])
                    for arc in probe["greenArcs"]:
                        if arc[2] == head_radius:
                            head_x.add(arc[0])
                assert len(body_x) >= 2, body_x
                assert len(head_x) >= 2, head_x
                # Head and body move coherently: (head x + 60) == (body x - 10).
                assert {value + 60 for value in head_x} & {value - 10 for value in body_x}
                assert max(body_x) - min(body_x) >= 10

                button.click()
                assert button.text_content() == "Patrol: off"
                page.wait_for_timeout(1600)
                _read_draw_probe(page, reset=True)
                page.wait_for_timeout(500)
                stopped_probe = _read_draw_probe(page, reset=True)
                assert tower in stopped_probe["greenRects"]
                body_stopped = [rect for rect in stopped_probe["greenRects"] if rect != tower]
                assert body_stopped and all(rect[1] == 490 for rect in body_stopped)
                head_stopped = [arc for arc in stopped_probe["greenArcs"] if arc[2] == head_radius]
                assert head_stopped and all(arc[0] == 420 for arc in head_stopped)
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    return result


@pytest.mark.browser_artifacts
def test_real_chromium_multipart_moving_actor_is_accepted_and_rests(monkeypatch):
    result = _probe_multipart_positive(
        _VALID_MULTI_SCENE, "tmp-multi-valid-", monkeypatch, head_radius=28
    )
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    details = result["details"]
    assert details["torch_moved"] is True
    assert details["patrol_moved"] is True
    assert details["patrol_stopped"] is True
    assert details["idle_foreground_identified"] is True
    assert details["patrol_foreground_identified"] is True
    assert details["stopped_foreground_identified"] is True
    assert details["patrol_foreground_range"] > details["foreground_shift_limit"]
    assert details["stopped_foreground_range"] <= details["foreground_shift_limit"]


@pytest.mark.browser_artifacts
def test_real_chromium_multipart_large_head_actor_is_accepted_and_rests(monkeypatch):
    result = _probe_multipart_positive(
        _VALID_MULTI_LARGE_SCENE, "tmp-multi-large-", monkeypatch, head_radius=42
    )
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    details = result["details"]
    assert details["torch_moved"] is True
    assert details["patrol_moved"] is True
    assert details["patrol_stopped"] is True
    assert details["idle_foreground_identified"] is True
    assert details["patrol_foreground_identified"] is True
    assert details["stopped_foreground_identified"] is True
    assert details["patrol_foreground_range"] > details["foreground_shift_limit"]
    assert details["stopped_foreground_range"] <= details["foreground_shift_limit"]


@pytest.mark.browser_artifacts
def test_real_chromium_transform_gait_actor_is_accepted_and_rests(monkeypatch):
    with _bounded_temp_fixture(_VALID_TRANSFORM_SCENE, "tmp-transform-valid-") as temp_path:
        issues: list[dict[str, str]] = []
        with _chromium() as browser:
            page = _new_page(browser, temp_path.resolve().as_uri(), issues)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                assert button.text_content() == "Patrol: off"
                button.click()
                assert button.text_content() == "Patrol: on"
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    details = result["details"]
    assert details["torch_moved"] is True
    assert details["patrol_moved"] is True
    assert details["patrol_stopped"] is True
