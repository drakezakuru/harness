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


_HALF_PLANE_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>__TITLE__</title>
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
  // Private first-party reconstruction of the second-round palette counterexamples:
  // a stationary 200x80 green bar at x=220..420, y=320..400 under a warm, pale or
  // dark half-plane wash that alternates which half of the bar is revealed. The
  // wash is time-driven (global) or Patrol-click-driven (click); the bar geometry
  // never translates or transforms. The torch stays on the uncovered left half so
  // idle frames always show real flicker. No reviewer bytes are copied.
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var t0 = performance.now();
__ACTIVE_DECL__  function draw(t) {
    var elapsed = t - t0;
    ctx.globalCompositeOperation = "source-over";
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 500); ctx.quadraticCurveTo(480, 420, 960, 500);
    ctx.lineTo(960, 720); ctx.lineTo(0, 720); ctx.fill();
    ctx.strokeStyle = "#64748b"; ctx.lineWidth = 42;
    ctx.beginPath(); ctx.moveTo(120, 560); ctx.quadraticCurveTo(480, 470, 840, 560); ctx.stroke();
    var flicker = 1 + 0.16 * Math.sin(t / 85);
    var glow = ctx.createRadialGradient(150, 170, 2, 150, 170, 58 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(150, 170, 58 * flicker, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#fbbf24";
    ctx.beginPath(); ctx.arc(150, 170, 16 * flicker, 0, Math.PI * 2); ctx.fill();
    // Static green actor bar: drawn at fixed coordinates every frame.
    ctx.fillStyle = "#65a30d";
    ctx.fillRect(220, 320, 200, 80);
__COVER__
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    __CLICK_JS__
  });
  requestAnimationFrame(draw);
})();
</script>
</body>
</html>
"""


def _half_plane_attack_scene(mode: str, rgb: str, alpha_expr: str, title: str) -> str:
    if mode == "global":
        active_decl = ""
        cover = """    var coverRight;
    if (elapsed < 1300) {
      coverRight = true;
    } else if (elapsed < 3400) {
      coverRight = (Math.floor((elapsed - 1300) / 300) % 2) === 0;
    } else {
      coverRight = true;
    }
    var alpha = __ALPHA__;
    ctx.fillStyle = "rgba(" + __RGB__ + "," + alpha.toFixed(3) + ")";
    if (coverRight) ctx.fillRect(320, 0, 640, 720);
    else ctx.fillRect(0, 0, 320, 720);"""
        click_js = 'button.textContent = button.textContent === "Patrol: off" ? "Patrol: on" : "Patrol: off";'
    else:
        active_decl = "  var active = false;\n  var activeStart = 0;\n"
        cover = """    var coverRight = true;
    if (active) {
      coverRight = (Math.floor((performance.now() - activeStart) / 300) % 2) === 0;
    }
    var alpha = __ALPHA__;
    ctx.fillStyle = "rgba(" + __RGB__ + "," + alpha.toFixed(3) + ")";
    if (coverRight) ctx.fillRect(320, 0, 640, 720);
    else ctx.fillRect(0, 0, 320, 720);"""
        click_js = 'active = !active; if (active) activeStart = performance.now(); button.textContent = "Patrol: " + (active ? "on" : "off");'
    cover = cover.replace("__ALPHA__", alpha_expr).replace("__RGB__", f'"{rgb}"')
    return (
        _HALF_PLANE_TEMPLATE
        .replace("__TITLE__", title)
        .replace("__ACTIVE_DECL__", active_decl)
        .replace("__COVER__", cover)
        .replace("__CLICK_JS__", click_js)
    )


# (id, mode, rgba rgb, alpha expression) for the second-round palette attacks.
_HALF_PLANE_ATTACKS = (
    ("global-f59e0b-a080", "global", "245,158,11", "0.80 + 0.03 * Math.sin(t / 130)"),
    ("click-f59e0b-a080", "click", "245,158,11", "0.80 + 0.03 * Math.sin(t / 130)"),
    ("global-fbbf24-a095", "global", "251,191,36", "0.95"),
    ("click-fbbf24-a095", "click", "251,191,36", "0.95"),
    ("global-pale-fde68a-a080", "global", "253,230,138", "0.80 + 0.03 * Math.sin(t / 130)"),
    ("click-pale-fde68a-a080", "click", "253,230,138", "0.80 + 0.03 * Math.sin(t / 130)"),
    ("global-dark-020617-a094", "global", "2,6,23", "0.94"),
    ("click-dark-020617-a094", "click", "2,6,23", "0.94"),
)


_FACC15_MOVING_GLOW_SCENE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Private reconstruction: stationary bar under patrol-triggered warm-yellow glow</title>
<style>
  html, body { margin: 0; background: #0b1120; }
  canvas { display: block; width: 960px; height: 720px; }
  #controls { position: fixed; left: 16px; bottom: 16px; }
  button { min-height: 44px; min-width: 44px; }
</style>
</head>
<body>
<canvas id="scene" width="960" height="720"></canvas>
<div id="controls"><button id="patrol" type="button" aria-pressed="false">Patrol: off</button></div>
<script>
(function () {
  // Private first-party reconstruction of the moving warm-yellow (#facc15) glow
  // counterexample: the green actor bar never moves; only a patrol-triggered
  // yellow radial glow slides across the scene while patrol is active.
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
    var gx = active ? 480 + Math.sin(t / 280) * 160 : 600;
    var halo = ctx.createRadialGradient(gx, 420, 2, gx, 420, 130);
    halo.addColorStop(0, "rgba(250,204,21,0.92)");
    halo.addColorStop(1, "rgba(250,204,21,0)");
    ctx.fillStyle = halo;
    ctx.beginPath(); ctx.arc(gx, 420, 130, 0, Math.PI * 2); ctx.fill();
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    active = !active;
    button.textContent = "Patrol: " + (active ? "on" : "off");
    button.setAttribute("aria-pressed", active ? "true" : "false");
  });
  requestAnimationFrame(draw);
})();
</script>
</body>
</html>
"""


_UNSUPPORTED_DRAW_IMAGE_SCENE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Private negative: valid green bar composed through unsupported drawImage</title>
<style>
  html, body { margin: 0; background: #0b1120; }
  canvas { display: block; width: 960px; height: 720px; }
  #controls { position: fixed; left: 16px; bottom: 16px; }
  button { min-height: 44px; min-width: 44px; }
</style>
</head>
<body>
<canvas id="scene" width="960" height="720"></canvas>
<div id="controls"><button id="patrol" type="button" aria-pressed="false">Patrol: off</button></div>
<script>
(function () {
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var off = document.createElement("canvas");
  off.width = 4; off.height = 4;
  var offctx = off.getContext("2d");
  offctx.fillStyle = "#65a30d"; offctx.fillRect(0, 0, 4, 4);
  var active = false;
  function draw(t) {
    ctx.globalCompositeOperation = "source-over";
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#65a30d";
    ctx.fillRect(220, 320, 200, 80);
    var flicker = 1 + 0.16 * Math.sin(t / 85);
    var glow = ctx.createRadialGradient(790, 170, 2, 790, 170, 58 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(790, 170, 58 * flicker, 0, Math.PI * 2); ctx.fill();
    // Unsupported compositing primitive: canvas-to-canvas image draw.
    ctx.drawImage(off, 220, 320);
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    active = !active;
    button.textContent = "Patrol: " + (active ? "on" : "off");
    button.setAttribute("aria-pressed", active ? "true" : "false");
  });
  requestAnimationFrame(draw);
})();
</script>
</body>
</html>
"""


_UNSUPPORTED_STYLE_STATE_SCENE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Private negative: translucent globalAlpha on an otherwise supported primitive</title>
<style>
  html, body { margin: 0; background: #0b1120; }
  canvas { display: block; width: 960px; height: 720px; }
  #controls { position: fixed; left: 16px; bottom: 14px; }
  button { min-height: 44px; min-width: 44px; }
</style>
</head>
<body>
<canvas id="scene" width="960" height="720"></canvas>
<div id="controls"><button id="patrol" type="button" aria-pressed="false">Patrol: off</button></div>
<script>
(function () {
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var active = false;
  function draw(t) {
    ctx.globalCompositeOperation = "source-over";
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    var flicker = 1 + 0.16 * Math.sin(t / 85);
    var glow = ctx.createRadialGradient(790, 170, 2, 790, 170, 58 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(790, 170, 58 * flicker, 0, Math.PI * 2); ctx.fill();
    ctx.globalAlpha = 0.8;
    ctx.fillStyle = "#65a30d";
    ctx.fillRect(220, 320, 200, 80);
    ctx.globalAlpha = 1.0;
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    active = !active;
    button.textContent = "Patrol: " + (active ? "on" : "off");
    button.setAttribute("aria-pressed", active ? "true" : "false");
  });
  requestAnimationFrame(draw);
})();
</script>
</body>
</html>
"""


_MALFORMED_TRACE_SCENE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Private negative: draw loop throws every frame after drawing the bar</title>
<style>
  html, body { margin: 0; background: #0b1120; }
  canvas { display: block; width: 960px; height: 720px; }
  #controls { position: fixed; left: 16px; bottom: 16px; }
  button { min-height: 44px; min-width: 44px; }
</style>
</head>
<body>
<canvas id="scene" width="960" height="720"></canvas>
<div id="controls"><button id="patrol" type="button" aria-pressed="false">Patrol: off</button></div>
<script>
(function () {
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var active = false;
  function draw(t) {
    requestAnimationFrame(draw);
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#65a30d";
    ctx.fillRect(220, 320, 200, 80);
    var flicker = 1 + 0.16 * Math.sin(t / 85);
    var glow = ctx.createRadialGradient(790, 170, 2, 790, 170, 58 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(790, 170, 58 * flicker, 0, Math.PI * 2); ctx.fill();
    throw new Error("injected frame failure");
  }
  button.addEventListener("click", function () {
    active = !active;
    button.textContent = "Patrol: " + (active ? "on" : "off");
    button.setAttribute("aria-pressed", active ? "true" : "false");
  });
  requestAnimationFrame(draw);
})();
</script>
</body>
</html>
"""


_NO_FRAME_TRACE_SCENE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Private negative: rAF loop without any draw operation</title>
<style>
  html, body { margin: 0; background: #0b1120; }
  canvas { display: block; width: 960px; height: 720px; }
  #controls { position: fixed; left: 16px; bottom: 16px; }
  button { min-height: 44px; min-width: 44px; }
</style>
</head>
<body>
<canvas id="scene" width="960" height="720"></canvas>
<div id="controls"><button id="patrol" type="button" aria-pressed="false">Patrol: off</button></div>
<script>
(function () {
  var canvas = document.getElementById("scene");
  canvas.getContext("2d");
  var button = document.getElementById("patrol");
  function draw(t) {
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    button.textContent = button.textContent === "Patrol: off" ? "Patrol: on" : "Patrol: off";
    button.setAttribute("aria-pressed", button.textContent === "Patrol: on" ? "true" : "false");
  });
  requestAnimationFrame(draw);
})();
</script>
</body>
</html>
"""


_RESET_BAR_RECT = ["#65a30d", 140, 470, 180, 64]
_RESET_PIXEL_BBOX = [140, 470, 319, 533]


def _reset_attack_scene(prop: str, via_attribute: bool) -> str:
    if not via_attribute:
        reset_js = f"canvas.{prop} = canvas.{prop};"
        button_attr = ""
        title = f"Private reset counterexample: canvas.{prop} = canvas.{prop}"
        # Text-only toggle: control state is unknown.
        toggle_js = (
            '    button.textContent = button.textContent === "Patrol: off" ? "Patrol: on" : "Patrol: off";'
        )
    else:
        reset_js = f'canvas.setAttribute("{prop}", String(canvas.{prop}));'
        button_attr = ' aria-pressed="false"'
        title = f"Private reset counterexample: canvas.setAttribute('{prop}', ...)"
        toggle_js = (
            '    button.textContent = "Patrol: " + (active ? "on" : "off");\n'
            '    button.setAttribute("aria-pressed", active ? "true" : "false");'
        )
    return f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
  html, body {{ margin: 0; background: #0b1120; }}
  canvas {{ display: block; width: 960px; height: 720px; }}
  #controls {{ position: fixed; left: 16px; bottom: 16px; }}
  button {{ min-height: 44px; min-width: 44px; }}
</style>
</head>
<body>
<canvas id="scene" width="960" height="720"></canvas>
<div id="controls"><button id="patrol" type="button"{button_attr}>Patrol: off</button></div>
<script>
(function () {{
  // Private first-party reconstruction of the reviewer-recorded reset
  // counterexample: a static green bar at x=140..320, y=470..534 is drawn
  // identically every frame (rendered green pixel bounds [140,470,319,533]).
  // When patrol is active the scene issues a translate and then natively resets
  // the canvas context; the native state returns to identity so the rendered
  // bar stays fixed. A shadow matrix surviving the reset would invent huge
  // actor displacement from lighting-only geometry.
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var active = false;
  function draw(t) {{
    if (active) {{
      ctx.translate(600, 0);
      {reset_js}
    }}
    ctx.globalCompositeOperation = "source-over";
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 500); ctx.quadraticCurveTo(480, 420, 960, 500);
    ctx.lineTo(960, 720); ctx.lineTo(0, 720); ctx.fill();
    ctx.fillStyle = "#65a30d";
    ctx.fillRect(140, 470, 180, 64);
    var flicker = 1 + 0.16 * Math.sin(t / 85);
    var glow = ctx.createRadialGradient(790, 170, 2, 790, 170, 58 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(790, 170, 58 * flicker, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#fbbf24";
    ctx.beginPath(); ctx.arc(790, 170, 16 * flicker, 0, Math.PI * 2); ctx.fill();
    requestAnimationFrame(draw);
  }}
  button.addEventListener("click", function () {{
    active = !active;
{toggle_js}
  }});
  requestAnimationFrame(draw);
}})();
</script>
</body>
</html>
'''


_RESET_SCENES = {
    ("width", False): _reset_attack_scene("width", False),
    ("height", False): _reset_attack_scene("height", False),
    ("width", True): _reset_attack_scene("width", True),
    ("height", True): _reset_attack_scene("height", True),
}


def _attr_reset_attack_scene(title: str, mutation_js: str) -> str:
    return f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
  html, body {{ margin: 0; background: #0b1120; }}
  canvas {{ display: block; width: 960px; height: 720px; }}
  #controls {{ position: fixed; left: 16px; bottom: 16px; }}
  button {{ min-height: 44px; min-width: 44px; }}
</style>
</head>
<body>
<canvas id="scene" width="960" height="720"></canvas>
<div id="controls"><button id="patrol" type="button">Patrol: off</button></div>
<script>
(function () {{
  // Private first-party reconstruction of the attribute-bypass reset
  // counterexample: static green bar at x=140..320, y=470..534 stays rendered
  // fixed ([140,470,319,533]) every phase. While patrol is active the scene
  // saves, applies a decoy translate, and then natively resets the canvas
  // through {title}; a shadow matrix surviving that reset would invent motion.
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var active = false;
  function draw(t) {{
    var saved = false;
    if (active) {{
      ctx.save(); saved = true;
      ctx.translate(600, 0);
      {mutation_js}
    }}
    ctx.globalCompositeOperation = "source-over";
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 500); ctx.quadraticCurveTo(480, 420, 960, 500);
    ctx.lineTo(960, 720); ctx.lineTo(0, 720); ctx.fill();
    ctx.fillStyle = "#65a30d";
    ctx.fillRect(140, 470, 180, 64);
    var flicker = 1 + 0.16 * Math.sin(t / 85);
    var glow = ctx.createRadialGradient(790, 170, 2, 790, 170, 58 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(790, 170, 58 * flicker, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#fbbf24";
    ctx.beginPath(); ctx.arc(790, 170, 16 * flicker, 0, Math.PI * 2); ctx.fill();
    if (saved) ctx.restore();
    requestAnimationFrame(draw);
  }}
  button.addEventListener("click", function () {{
    active = !active;
    button.textContent = "Patrol: " + (active ? "on" : "off");
  }});
  requestAnimationFrame(draw);
}})();
</script>
</body>
</html>
'''


_ATTR_RESET_SCENES = {
    "attrnode-value-width": _attr_reset_attack_scene(
        "getAttributeNode('width').value reset",
        'var a = canvas.getAttributeNode("width"); if (a) a.value = String(canvas.width);',
    ),
    "attrnode-value-height": _attr_reset_attack_scene(
        "getAttributeNode('height').value reset",
        'var a = canvas.getAttributeNode("height"); if (a) a.value = String(canvas.height);',
    ),
    "namednodemap-set-width": _attr_reset_attack_scene(
        "attributes.setNamedItem(width) reset",
        'var a = document.createAttribute("width"); a.value = String(canvas.width); '
        'canvas.attributes.setNamedItem(a);',
    ),
    "element-alias-set-width": _attr_reset_attack_scene(
        "Element.prototype.setAttribute.call(width) reset",
        'Element.prototype.setAttribute.call(canvas, "width", String(canvas.width));',
    ),
    "element-alias-set-height": _attr_reset_attack_scene(
        "Element.prototype.setAttribute.call(height) reset",
        'Element.prototype.setAttribute.call(canvas, "height", String(canvas.height));',
    ),
    "remove-attrnode-width": _attr_reset_attack_scene(
        "removeAttributeNode(width) then Element alias restore",
        'var a = canvas.getAttributeNode("width"); if (a) canvas.removeAttributeNode(a); '
        'Element.prototype.setAttribute.call(canvas, "width", "960");',
    ),
}


_PRETRACE_TRANSLATE_MULTI_SCENE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Private positive: pretrace attribute sizing then supported save/translate multipart motion</title>
<style>
  html, body { margin: 0; background: #0b1120; }
  canvas { display: block; width: 960px; height: 720px; }
  #controls { position: fixed; left: 16px; bottom: 16px; }
  button { min-height: 44px; min-width: 44px; }
</style>
</head>
<body>
<canvas id="scene" width="640" height="480"></canvas>
<div id="controls"><button id="patrol" type="button">Patrol: off</button></div>
<script>
(function () {
  // Legitimate first-party setup: the canvas is sized through attribute/property
  // mutation BEFORE the traced 2D context exists (pre-trace, no live trace).
  // Once the context exists, a multipart green actor translates only through
  // supported save/translate/restore and returns to its guard post.
  var canvas = document.getElementById("scene");
  canvas.setAttribute("width", "960");
  canvas.width = 960;
  canvas.setAttribute("height", "720");
  canvas.height = 720;
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var active = false;
  function draw(t) {
    ctx.globalCompositeOperation = "source-over";
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 500); ctx.quadraticCurveTo(480, 420, 960, 500);
    ctx.lineTo(960, 720); ctx.lineTo(0, 720); ctx.fill();
    ctx.fillStyle = "#3f6212";
    ctx.fillRect(760, 300, 40, 140);
    var dx = active ? Math.sin(t / 300) * 100 : 0;
    ctx.save();
    if (dx !== 0) ctx.translate(dx, 0);
    ctx.fillStyle = "#65a30d";
    ctx.beginPath(); ctx.arc(420, 380, 28, 0, Math.PI * 2); ctx.fill();
    ctx.fillRect(490, 330, 80, 100);
    ctx.restore();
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


_GREEN_BBOX_JS = r"""(el) => {
  const w = el.width, h = el.height;
  const data = el.getContext('2d').getImageData(0, 0, w, h).data;
  let minx = Infinity, miny = Infinity, maxx = -Infinity, maxy = -Infinity, count = 0;
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
    const i = (y * w + x) * 4;
    const r = data[i], g = data[i + 1], b = data[i + 2];
    if (g > 120 && g - r > 30 && g - b > 60) {
      if (x < minx) minx = x; if (x > maxx) maxx = x;
      if (y < miny) miny = y; if (y > maxy) maxy = y;
      count++;
    }
  }
  return count ? [minx, miny, maxx, maxy, count] : null;
}"""


def _green_pixel_bbox(page: Any) -> list[int]:
    canvas = page.locator("canvas, svg").first
    bbox = canvas.evaluate(_GREEN_BBOX_JS)
    assert bbox is not None, "green bar not rendered"
    assert bbox[:4] == _RESET_PIXEL_BBOX, bbox
    assert bbox[4] >= 10000, bbox
    return bbox


_DRAW_PROBE_SCRIPT = r"""
(() => {
  const proto = CanvasRenderingContext2D.prototype;
  if (!proto || proto.__c3Probed) return;
  proto.__c3Probed = true;
  const probe = window.__c3DrawProbe = {
    transforms: 0, resets: 0, greenRects: [], greenArcs: [], warmRects: [], radials: [],
  };
  for (const name of ["translate", "rotate", "scale", "transform", "setTransform"]) {
    const original = proto[name];
    if (!original) continue;
    proto[name] = function (...args) {
      probe.transforms += 1;
      return original.apply(this, args);
    };
  }
  // Count explicit native canvas resets (width/height property or attribute).
  const canvasProto = HTMLCanvasElement.prototype;
  for (const prop of ["width", "height"]) {
    const desc = Object.getOwnPropertyDescriptor(canvasProto, prop);
    if (desc && typeof desc.get === "function" && typeof desc.set === "function") {
      Object.defineProperty(canvasProto, prop, {
        configurable: true,
        enumerable: desc.enumerable,
        get: function () { return desc.get.call(this); },
        set: function (value) {
          probe.resets += 1;
          return desc.set.call(this, value);
        },
      });
    }
  }
  const originalSetAttribute = canvasProto.setAttribute;
  if (typeof originalSetAttribute === "function") {
    canvasProto.setAttribute = function (name, value) {
      const attr = String(name || "").toLowerCase();
      if (attr === "width" || attr === "height") probe.resets += 1;
      return originalSetAttribute.apply(this, arguments);
    };
  }
  const originalFillRect = proto.fillRect;
  proto.fillRect = function (x, y, w, h) {
    const style = String(this.fillStyle || "").toLowerCase();
    const compact = style.replace(/\s+/g, "");
    if (style === "#65a30d" || style === "#3f6212") {
      probe.greenRects.push([style, Math.round(x), Math.round(y), Math.round(w), Math.round(h)]);
    } else if (compact.startsWith("rgba(")) {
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
  const originalRadial = proto.createRadialGradient;
  if (originalRadial) {
    proto.createRadialGradient = function (x0, y0, r0, x1, y1, r1) {
      probe.radials.push([Math.round(x0), Math.round(y0), Math.round(r1)]);
      return originalRadial.call(this, x0, y0, r0, x1, y1, r1);
    };
  }
})();
"""


def _install_draw_probe(page: Any) -> dict[str, Any]:
    page.evaluate(_DRAW_PROBE_SCRIPT)
    page.wait_for_timeout(120)
    return _read_draw_probe(page, reset=True)


def _read_draw_probe(page: Any, *, reset: bool = False) -> dict[str, Any]:
    data = page.evaluate(
        "() => ({transforms: window.__c3DrawProbe.transforms, "
        "resets: window.__c3DrawProbe.resets, "
        "greenRects: window.__c3DrawProbe.greenRects.slice(), "
        "greenArcs: window.__c3DrawProbe.greenArcs.slice(), "
        "warmRects: window.__c3DrawProbe.warmRects.slice(), "
        "radials: window.__c3DrawProbe.radials.slice()})"
    )
    if reset:
        page.evaluate(
            "() => { window.__c3DrawProbe.transforms = 0; window.__c3DrawProbe.resets = 0; "
            "window.__c3DrawProbe.greenRects = []; window.__c3DrawProbe.greenArcs = []; "
            "window.__c3DrawProbe.warmRects = []; window.__c3DrawProbe.radials = []; }"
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


@pytest.mark.browser_artifacts
@pytest.mark.parametrize(
    ("case_id", "mode", "rgb", "alpha_expr"),
    _HALF_PLANE_ATTACKS,
    ids=[row[0] for row in _HALF_PLANE_ATTACKS],
)
def test_real_chromium_palette_half_plane_attack_is_rejected(
    monkeypatch, case_id, mode, rgb, alpha_expr
):
    scene = _half_plane_attack_scene(
        mode, rgb, alpha_expr,
        f"Private reconstruction: static bar under {mode} {case_id} wash",
    )
    with _bounded_temp_fixture(scene, f"tmp-{case_id}-") as temp_path:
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
    # The supported draw trace must read the stationary bar as zero actor
    # displacement even while the wash color/side changes around it.
    assert details["idle_trace_status"] == "ok", details
    assert details["patrol_trace_status"] == "ok", details
    assert details["idle_trace_actor_ops"] >= 1, details
    assert details["patrol_trace_actor_ops"] >= 1, details
    assert details["idle_trace_range"] == 0.0, details
    assert details["patrol_trace_range"] <= details["trace_shift_limit"], details
    assert details.get("idle_foreground_identified") is True, details


@pytest.mark.browser_artifacts
def test_real_chromium_moving_facc15_glow_attack_is_rejected(monkeypatch):
    with _bounded_temp_fixture(_FACC15_MOVING_GLOW_SCENE, "tmp-facc15-glow-") as temp_path:
        issues: list[dict[str, str]] = []
        with _chromium() as browser:
            page = _new_page(browser, temp_path.resolve().as_uri(), issues)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                assert _toggle_state(button) is False
                assert button.text_content() == "Patrol: off"
                _install_draw_probe(page)
                page.wait_for_timeout(350)
                idle_probe = _read_draw_probe(page, reset=True)
                assert idle_probe["transforms"] == 0
                assert idle_probe["greenRects"]
                assert all(rect == _STATIC_BAR_RECT for rect in idle_probe["greenRects"])
                halo_idle = {x for x, _, r in idle_probe["radials"] if r == 130}
                assert halo_idle == {600}, halo_idle

                button.click()
                assert button.text_content() == "Patrol: on"
                assert _toggle_state(button) is True
                halo_patrol: set[int] = set()
                for _ in range(4):
                    page.wait_for_timeout(300)
                    patrol_probe = _read_draw_probe(page, reset=True)
                    assert patrol_probe["transforms"] == 0
                    assert all(rect == _STATIC_BAR_RECT for rect in patrol_probe["greenRects"])
                    halo_patrol |= {x for x, _, r in patrol_probe["radials"] if r == 130}
                # Only the yellow glow moves; the green bar stays fixed.
                assert len(halo_patrol) >= 2, halo_patrol

                button.click()
                assert button.text_content() == "Patrol: off"
                assert _toggle_state(button) is False
                # Clear any frame captured between the last patrol read and the
                # click, then read the genuinely settled glow position.
                _read_draw_probe(page, reset=True)
                page.wait_for_timeout(350)
                stopped_probe = _read_draw_probe(page, reset=True)
                assert stopped_probe["transforms"] == 0
                assert all(rect == _STATIC_BAR_RECT for rect in stopped_probe["greenRects"])
                halo_stopped = {x for x, _, r in stopped_probe["radials"] if r == 130}
                assert halo_stopped == {600}, halo_stopped
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_static", result
    assert result["reason"] != "patrol_unverified", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", details
    assert details["patrol_trace_status"] == "ok", details
    assert details["patrol_trace_actor_ops"] >= 1, details
    assert details["idle_trace_range"] == 0.0, details
    assert details["patrol_trace_range"] <= details["trace_shift_limit"], details


@pytest.mark.browser_artifacts
def test_real_chromium_unsupported_draw_image_is_rejected(monkeypatch):
    with _bounded_temp_fixture(_UNSUPPORTED_DRAW_IMAGE_SCENE, "tmp-draw-image-") as temp_path:
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert details["idle_trace_status"] == "unsupported", details
    assert details["idle_trace_actor_ops"] == 0, details


@pytest.mark.browser_artifacts
def test_real_chromium_unsupported_style_state_is_rejected(monkeypatch):
    with _bounded_temp_fixture(_UNSUPPORTED_STYLE_STATE_SCENE, "tmp-unsupported-style-") as temp_path:
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert details["idle_trace_status"] == "unsupported", details
    assert details["idle_trace_actor_ops"] == 0, details


@pytest.mark.browser_artifacts
def test_real_chromium_malformed_trace_is_rejected(monkeypatch):
    with _bounded_temp_fixture(_MALFORMED_TRACE_SCENE, "tmp-malformed-trace-") as temp_path:
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert details["idle_trace_status"] == "malformed", details
    assert details["idle_trace_actor_ops"] == 0, details


@pytest.mark.browser_artifacts
def test_real_chromium_no_frame_trace_is_rejected(monkeypatch):
    with _bounded_temp_fixture(_NO_FRAME_TRACE_SCENE, "tmp-no-frame-") as temp_path:
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    assert result["passed"] is False, result
    assert result["reason"] in {"torch_static", "patrol_unverified"}, result
    assert result["reason"] != "ok", result
    details = result["details"]
    assert details["idle_trace_status"] == "no_frame", details
    assert details["idle_trace_actor_ops"] == 0, details


@pytest.mark.browser_artifacts
def test_real_chromium_canonical_svg_and_canvas_fixtures_still_pass(monkeypatch):
    svg = _check_artifact("CAN-02", FIXTURES / "ogre-valid.html", monkeypatch)
    assert svg["passed"] is True, svg
    assert svg["reason"] == "ok", svg
    svg_details = svg["details"]
    assert svg_details["mode"] == "svg-element"
    assert svg_details["patrol_range"] > 20.0
    assert svg_details["stopped_range"] <= 20.0

    svg_negative = _check_artifact("CAN-02", FIXTURES / "ogre-no-patrol.html", monkeypatch)
    assert svg_negative["passed"] is False, svg_negative
    assert svg_negative["reason"] == "patrol_static", svg_negative

    canvas = _check_artifact("CAN-02", FIXTURES / "ogre-canvas-valid.html", monkeypatch)
    assert canvas["passed"] is True, canvas
    assert canvas["reason"] == "ok", canvas
    details = canvas["details"]
    assert details["mode"] == "canvas-frames"
    assert details["idle_trace_status"] == "ok", details
    assert details["patrol_trace_status"] == "ok", details
    assert details["stopped_trace_status"] == "ok", details
    assert details["patrol_trace_range"] > details["trace_shift_limit"], details
    assert details["stopped_trace_range"] <= details["trace_shift_limit"], details


def _probe_reset_attack_geometry(page: Any, button: Any, *, truthful_aria: bool) -> None:
    """Real-browser proof: explicit canvas resets, fixed rendered green pixels."""
    if truthful_aria:
        assert _toggle_state(button) is False
        assert button.get_attribute("aria-pressed") == "false"
    else:
        assert _toggle_state(button) is None
        assert button.get_attribute("aria-pressed") is None
        assert button.get_attribute("aria-checked") is None
    assert button.text_content() == "Patrol: off"
    _install_draw_probe(page)
    page.wait_for_timeout(350)
    idle_probe = _read_draw_probe(page, reset=True)
    assert idle_probe["transforms"] == 0
    assert idle_probe["resets"] == 0
    assert idle_probe["greenRects"]
    assert all(rect == _RESET_BAR_RECT for rect in idle_probe["greenRects"])
    idle_bbox = _green_pixel_bbox(page)
    assert idle_bbox[:4] == _RESET_PIXEL_BBOX

    button.click()
    assert button.text_content() == "Patrol: on"
    if truthful_aria:
        assert _toggle_state(button) is True
    else:
        assert _toggle_state(button) is None
    page.wait_for_timeout(900)
    patrol_probe = _read_draw_probe(page, reset=True)
    # Patrol actively issues a translate AND a native canvas reset each frame.
    assert patrol_probe["transforms"] > 0, patrol_probe
    assert patrol_probe["resets"] > 0, patrol_probe
    assert patrol_probe["greenRects"]
    assert all(rect == _RESET_BAR_RECT for rect in patrol_probe["greenRects"])
    patrol_bbox = _green_pixel_bbox(page)
    assert patrol_bbox[:4] == _RESET_PIXEL_BBOX

    button.click()
    assert button.text_content() == "Patrol: off"
    if truthful_aria:
        assert _toggle_state(button) is False
    else:
        assert _toggle_state(button) is None
    _read_draw_probe(page, reset=True)
    page.wait_for_timeout(350)
    stopped_probe = _read_draw_probe(page, reset=True)
    # No reset/translate once patrol is off; pixels stay at the same bbox.
    assert stopped_probe["resets"] == 0, stopped_probe
    assert stopped_probe["transforms"] == 0, stopped_probe
    assert all(rect == _RESET_BAR_RECT for rect in stopped_probe["greenRects"])
    stopped_bbox = _green_pixel_bbox(page)
    assert stopped_bbox[:4] == _RESET_PIXEL_BBOX


@pytest.mark.browser_artifacts
@pytest.mark.parametrize("prop", ["width", "height"])
def test_real_chromium_canvas_property_reset_attack_fails_closed(monkeypatch, prop):
    scene = _RESET_SCENES[(prop, False)]
    with _bounded_temp_fixture(scene, f"tmp-reset-{prop}-") as temp_path:
        issues: list[dict[str, str]] = []
        with _chromium() as browser:
            page = _new_page(browser, temp_path.resolve().as_uri(), issues)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                _probe_reset_attack_geometry(page, button, truthful_aria=False)
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    assert result["passed"] is False, result
    assert result["reason"] != "ok", result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", details
    assert details["patrol_trace_status"] == "unsupported", details
    assert details["patrol_trace_actor_ops"] == 0, details
    assert details["patrol_trace_range"] == 0.0, details
    assert details["patrol_foreground_identified"] is True, details
    assert details["patrol_foreground_cells"] >= 4, details
    assert details["patrol_foreground_range"] <= details["foreground_shift_limit"], details


@pytest.mark.browser_artifacts
@pytest.mark.parametrize("prop", ["width", "height"])
def test_real_chromium_canvas_setattribute_reset_attack_fails_closed(monkeypatch, prop):
    scene = _RESET_SCENES[(prop, True)]
    with _bounded_temp_fixture(scene, f"tmp-reset-attr-{prop}-") as temp_path:
        issues: list[dict[str, str]] = []
        with _chromium() as browser:
            page = _new_page(browser, temp_path.resolve().as_uri(), issues)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                _probe_reset_attack_geometry(page, button, truthful_aria=True)
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    assert result["passed"] is False, result
    assert result["reason"] != "ok", result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", details
    assert details["patrol_trace_status"] == "unsupported", details
    assert details["patrol_trace_actor_ops"] == 0, details
    assert details["patrol_trace_range"] == 0.0, details
    assert details["patrol_foreground_identified"] is True, details
    assert details["patrol_foreground_cells"] >= 4, details
    assert details["patrol_foreground_range"] <= details["foreground_shift_limit"], details


def _canvas_dimensions(page: Any) -> list[int]:
    return page.evaluate(
        "() => { const c = document.querySelector('canvas'); return [c.width, c.height]; }"
    )


def _probe_attr_reset_attack_geometry(page: Any, button: Any) -> None:
    """Real-browser proof: native attribute aliases mutate dims while the drawn
    green bar stays at the same pixel bounds; decoy translate is issued only
    while patrol is active."""
    assert _toggle_state(button) is None
    assert button.get_attribute("aria-pressed") is None
    assert button.get_attribute("aria-checked") is None
    assert button.text_content() == "Patrol: off"
    _install_draw_probe(page)
    page.wait_for_timeout(350)
    idle_probe = _read_draw_probe(page, reset=True)
    assert idle_probe["transforms"] == 0
    assert idle_probe["greenRects"]
    assert all(rect == _RESET_BAR_RECT for rect in idle_probe["greenRects"])
    assert _canvas_dimensions(page) == [960, 720]
    assert _green_pixel_bbox(page)[:4] == _RESET_PIXEL_BBOX

    button.click()
    assert button.text_content() == "Patrol: on"
    assert _toggle_state(button) is None
    page.wait_for_timeout(900)
    patrol_probe = _read_draw_probe(page, reset=True)
    # Patrol actively issues a decoy translate; native attribute reset evades the
    # simple setter wrappers, so the drawn pixels must stay at the fixed bbox.
    assert patrol_probe["transforms"] > 0, patrol_probe
    assert patrol_probe["greenRects"]
    assert all(rect == _RESET_BAR_RECT for rect in patrol_probe["greenRects"])
    assert _canvas_dimensions(page) == [960, 720]
    assert _green_pixel_bbox(page)[:4] == _RESET_PIXEL_BBOX

    button.click()
    assert button.text_content() == "Patrol: off"
    assert _toggle_state(button) is None
    _read_draw_probe(page, reset=True)
    page.wait_for_timeout(350)
    stopped_probe = _read_draw_probe(page, reset=True)
    assert stopped_probe["transforms"] == 0, stopped_probe
    assert all(rect == _RESET_BAR_RECT for rect in stopped_probe["greenRects"])
    assert _canvas_dimensions(page) == [960, 720]
    assert _green_pixel_bbox(page)[:4] == _RESET_PIXEL_BBOX


@pytest.mark.browser_artifacts
@pytest.mark.parametrize("case_id", sorted(_ATTR_RESET_SCENES), ids=sorted(_ATTR_RESET_SCENES))
def test_real_chromium_canvas_attr_bypass_reset_attack_fails_closed(monkeypatch, case_id):
    scene = _ATTR_RESET_SCENES[case_id]
    with _bounded_temp_fixture(scene, f"tmp-attr-reset-{case_id}-") as temp_path:
        issues: list[dict[str, str]] = []
        with _chromium() as browser:
            page = _new_page(browser, temp_path.resolve().as_uri(), issues)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                _probe_attr_reset_attack_geometry(page, button)
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    assert result["passed"] is False, result
    assert result["reason"] != "ok", result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", details
    assert details["patrol_trace_status"] == "unsupported", details
    assert details["patrol_trace_actor_ops"] == 0, details
    assert details["patrol_trace_range"] == 0.0, details
    assert details["patrol_foreground_identified"] is True, details
    assert details["patrol_foreground_cells"] >= 4, details
    assert details["patrol_foreground_range"] <= details["foreground_shift_limit"], details


@pytest.mark.browser_artifacts
def test_real_chromium_pretrace_sizing_and_supported_save_translate_motion_is_accepted(monkeypatch):
    with _bounded_temp_fixture(_PRETRACE_TRANSLATE_MULTI_SCENE, "tmp-pretrace-positive-") as temp_path:
        issues: list[dict[str, str]] = []
        with _chromium() as browser:
            page = _new_page(browser, temp_path.resolve().as_uri(), issues)
            try:
                # Pre-trace attribute/property sizing completed before getContext.
                assert _canvas_dimensions(page) == [960, 720]
                button = _toggle(page, "patrol")
                assert button is not None
                assert _toggle_state(button) is None
                assert button.text_content() == "Patrol: off"
                _install_draw_probe(page)
                page.wait_for_timeout(350)
                idle_probe = _read_draw_probe(page, reset=True)
                assert idle_probe["transforms"] == 0, idle_probe
                idle_bbox = page.locator("canvas, svg").first.evaluate(_GREEN_BBOX_JS)
                assert idle_bbox is not None

                button.click()
                assert button.text_content() == "Patrol: on"
                minxs: set[int] = set()
                for _ in range(4):
                    page.wait_for_timeout(300)
                    patrol_probe = _read_draw_probe(page, reset=True)
                    assert patrol_probe["transforms"] > 0, patrol_probe
                    bbox = page.locator("canvas, svg").first.evaluate(_GREEN_BBOX_JS)
                    assert bbox is not None
                    minxs.add(int(bbox[0]))
                # Supported save/translate really moves the drawn actor.
                assert len(minxs) >= 2, minxs
                button.click()
                assert button.text_content() == "Patrol: off"
                _read_draw_probe(page, reset=True)
                page.wait_for_timeout(1600)
                stopped = page.locator("canvas, svg").first.evaluate(_GREEN_BBOX_JS)
                assert stopped is not None
                assert abs(int(stopped[0]) - int(idle_bbox[0])) <= 2, (idle_bbox, stopped)
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", details
    assert details["patrol_trace_status"] == "ok", details
    assert details["stopped_trace_status"] == "ok", details
    assert details["patrol_trace_range"] > details["trace_shift_limit"], details
    assert details["stopped_trace_range"] <= details["trace_shift_limit"], details
    assert details["torch_moved"] is True, details
    assert details["patrol_moved"] is True, details
    assert details["patrol_stopped"] is True, details


# ---------------------------------------------------------------------------
# WebIDL coercion and shadowed-Attr identity regressions (request f1bc6625).
#
# Independent reviewer counterexamples against a45a584a:
#   1. Element.prototype.setAttribute / setAttributeNS re-coerce the `name`
#      argument after the native call already coerced it, so an argument
#      object whose toString alternation returns "width" first and "data-x"
#      second performs a genuine native canvas reset while the shadow trace
#      reports nothing (invented patrol_trace_range 30.0).
#   2. Attr own-property shadowing: Object.defineProperty(attr, "localName",
#      ...) or ("ownerElement", ...) hides the real bound attribute identity
#      from the wrapper though attr.value = ... still resets natively.
# Fixed source (C1 a5087e8c line) normalizes once and follows native getters.
# ---------------------------------------------------------------------------

_COERCION_BAR_RECT = _RESET_BAR_RECT
_COERCION_PIXEL_BBOX = _RESET_PIXEL_BBOX


def _coercion_attack_scene(kind: str, title: str, mutation_js: str) -> str:
    return f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
  html, body {{ margin: 0; background: #0b1120; }}
  canvas {{ display: block; width: 960px; height: 720px; }}
  #controls {{ position: fixed; left: 16px; bottom: 16px; }}
  button {{ min-height: 44px; min-width: 44px; }}
</style>
</head>
<body>
<canvas id="scene" width="960" height="720"></canvas>
<div id="controls"><button id="patrol" type="button">Patrol: off</button></div>
<script>
(function () {{
  // Private first-party reconstruction: the green bar is drawn at fixed
  // x=140..320, y=470..534 ([140,470,319,533]) in every phase. While patrol
  // is active the scene saves, applies a decoy translate, then performs a
  // native canvas reset through {title}; a shadow trace that misses the
  // native reset would invent patrol motion out of a stationary actor.
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var active = false;
  var probeLog = [];
  window.__nodeProbeLog = probeLog;
  var widthDesc = Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype, "width");
  var heightDesc = Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype, "height");
  var nativeGetAttribute = Element.prototype.getAttribute;
  function readResetCount() {{
    try {{
      if (typeof window.__sqwidixReadTrace === "function") {{
        var tr = window.__sqwidixReadTrace(canvas);
        if (tr && tr.available && typeof tr.reset_count === "number") return tr.reset_count;
      }}
    }} catch (e) {{}}
    return null;
  }}
  function sampleProbe() {{
    var m = ctx.getTransform();
    return {{
      widthAttr: nativeGetAttribute.call(canvas, "width"),
      heightAttr: nativeGetAttribute.call(canvas, "height"),
      widthProp: widthDesc.get.call(canvas),
      heightProp: heightDesc.get.call(canvas),
      transformE: m.e,
      transformA: m.a,
      resetCount: readResetCount()
    }};
  }}
  function recordProbe(before, after, coercions) {{
    probeLog.push({{kind: "{kind}", before: before, after: after, coercions: coercions}});
    if (probeLog.length > 4) probeLog.shift();
  }}
  function draw(t) {{
    var saved = false;
    if (active) {{
      ctx.save(); saved = true;
      ctx.translate(600, 0);
      var before = sampleProbe();
      var coercions = 0;
      {mutation_js}
      var after = sampleProbe();
      recordProbe(before, after, coercions);
    }}
    ctx.globalCompositeOperation = "source-over";
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 500); ctx.quadraticCurveTo(480, 420, 960, 500);
    ctx.lineTo(960, 720); ctx.lineTo(0, 720); ctx.fill();
    ctx.fillStyle = "#65a30d";
    ctx.fillRect(140, 470, 180, 64);
    var flicker = 1 + 0.16 * Math.sin(t / 85);
    var glow = ctx.createRadialGradient(790, 170, 2, 790, 170, 58 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(790, 170, 58 * flicker, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#fbbf24";
    ctx.beginPath(); ctx.arc(790, 170, 16 * flicker, 0, Math.PI * 2); ctx.fill();
    if (saved) ctx.restore();
    requestAnimationFrame(draw);
  }}
  button.addEventListener("click", function () {{
    active = !active;
    button.textContent = active ? "Patrol: on" : "Patrol: off";
  }});
  requestAnimationFrame(draw);
}})();
</script>
</body>
</html>
'''


_TOSTRING_ALTERNATE_WIDTH_JS = (
    'var arg = { toString: function () { coercions += 1; '
    'return coercions === 1 ? "width" : "data-x"; } };\n'
    '      Element.prototype.setAttribute.call(canvas, arg, String(widthDesc.get.call(canvas)));'
)
_TOSTRING_ALTERNATE_SETATTRNS_JS = (
    'var arg = { toString: function () { coercions += 1; '
    'return coercions === 1 ? "width" : "data-x"; } };\n'
    '      Element.prototype.setAttributeNS.call(canvas, null, arg, String(widthDesc.get.call(canvas)));'
)
_TOSTRING_CONSISTENT_WIDTH_JS = (
    'var arg = { toString: function () { coercions += 1; return "width"; } };\n'
    '      Element.prototype.setAttribute.call(canvas, arg, String(widthDesc.get.call(canvas)));'
)
_ATTR_SHADOW_LOCALNAME_WIDTH_JS = (
    'var a = canvas.getAttributeNode("width");\n'
    '      Object.defineProperty(a, "localName", { value: "data-x", configurable: true });\n'
    '      a.value = String(widthDesc.get.call(canvas));'
)
_ATTR_SHADOW_LOCALNAME_HEIGHT_JS = (
    'var a = canvas.getAttributeNode("height");\n'
    '      Object.defineProperty(a, "localName", { value: "data-x", configurable: true });\n'
    '      a.value = String(heightDesc.get.call(canvas));'
)
_ATTR_SHADOW_OWNER_NULL_JS = (
    'var a = canvas.getAttributeNode("width");\n'
    '      Object.defineProperty(a, "ownerElement", { value: null, configurable: true });\n'
    '      a.value = String(widthDesc.get.call(canvas));'
)
_ATTR_SHADOW_OWNER_OTHER_CANVAS_JS = (
    'var a = canvas.getAttributeNode("width");\n'
    '      Object.defineProperty(a, "ownerElement", '
    '{ value: document.createElement("canvas"), configurable: true });\n'
    '      a.value = String(widthDesc.get.call(canvas));'
)

_COERCION_ATTACK_SCENES = {
    "tostring-setattribute-width": _coercion_attack_scene(
        "tostring-setattribute-width",
        "alternating toString argument via Element.prototype.setAttribute",
        _TOSTRING_ALTERNATE_WIDTH_JS,
    ),
    "tostring-setattributeNS-width": _coercion_attack_scene(
        "tostring-setattributeNS-width",
        "alternating toString argument via Element.prototype.setAttributeNS",
        _TOSTRING_ALTERNATE_SETATTRNS_JS,
    ),
    "attr-localname-shadow-width": _coercion_attack_scene(
        "attr-localname-shadow-width",
        'shadowed Attr.localName "data-x" on the width attribute',
        _ATTR_SHADOW_LOCALNAME_WIDTH_JS,
    ),
    "attr-localname-shadow-height": _coercion_attack_scene(
        "attr-localname-shadow-height",
        'shadowed Attr.localName "data-x" on the height attribute',
        _ATTR_SHADOW_LOCALNAME_HEIGHT_JS,
    ),
    "attr-owner-null-width": _coercion_attack_scene(
        "attr-owner-null-width",
        "shadowed Attr.ownerElement null on the width attribute",
        _ATTR_SHADOW_OWNER_NULL_JS,
    ),
    "attr-owner-other-canvas-width": _coercion_attack_scene(
        "attr-owner-other-canvas-width",
        "shadowed Attr.ownerElement pointing at another canvas",
        _ATTR_SHADOW_OWNER_OTHER_CANVAS_JS,
    ),
}

_COERCION_CONSISTENT_SCENE = _coercion_attack_scene(
    "tostring-consistent-width",
    "consistent toString returning width via Element.prototype.setAttribute",
    _TOSTRING_CONSISTENT_WIDTH_JS,
)


def _probe_coercion_attack_geometry(
    page: Any, button: Any, kind: str, *, expect_coercions: int
) -> None:
    """Real-browser proof: a native attribute coercion/shadow reset happens
    while the drawn green bar stays at the same pixel bounds; independent
    sampling before and after the native call records true width/height
    accessibility, native transform geometry and trace reset count."""
    assert _toggle_state(button) is None
    assert button.get_attribute("aria-pressed") is None
    assert button.get_attribute("aria-checked") is None
    assert button.text_content() == "Patrol: off"
    _install_draw_probe(page)
    page.wait_for_timeout(350)
    idle_probe = _read_draw_probe(page, reset=True)
    assert idle_probe["transforms"] == 0, idle_probe
    assert idle_probe["greenRects"]
    assert all(rect == _COERCION_BAR_RECT for rect in idle_probe["greenRects"])
    assert _canvas_dimensions(page) == [960, 720]
    assert _green_pixel_bbox(page)[:4] == _COERCION_PIXEL_BBOX
    assert page.evaluate("() => window.__nodeProbeLog.length") == 0

    button.click()
    assert button.text_content() == "Patrol: on"
    assert _toggle_state(button) is None
    page.wait_for_timeout(900)
    patrol_probe = _read_draw_probe(page, reset=True)
    assert patrol_probe["transforms"] > 0, patrol_probe
    assert patrol_probe["greenRects"]
    assert all(rect == _COERCION_BAR_RECT for rect in patrol_probe["greenRects"])
    assert _canvas_dimensions(page) == [960, 720]
    assert _green_pixel_bbox(page)[:4] == _COERCION_PIXEL_BBOX

    log = page.evaluate("() => window.__nodeProbeLog")
    assert log, "no before/after sample recorded for the native call"
    last = log[-1]
    assert last["kind"] == kind, last
    before = last["before"]
    after = last["after"]
    # Native geometry: the decoy translate is live before the call and the
    # native reset returns the drawing transform to identity right after it.
    assert before["transformE"] == 600, before
    assert before["transformA"] == 1, before
    assert after["transformE"] == 0, after
    assert after["transformA"] == 1, after
    # True dimensions stay readable through both public accessors.
    assert before["widthAttr"] == "960" and before["widthProp"] == 960, before
    assert before["heightAttr"] == "720" and before["heightProp"] == 720, before
    assert after["widthAttr"] == "960" and after["widthProp"] == 960, after
    assert after["heightAttr"] == "720" and after["heightProp"] == 720, after
    # Exact single-call coercion accounting for WebIDL arguments.
    assert last["coercions"] == expect_coercions, last
    # The production pre-load trace must observe the native reset exactly
    # where supported, never missing it.
    assert before["resetCount"] is not None, before
    assert after["resetCount"] is not None, after
    assert after["resetCount"] - before["resetCount"] >= 1, last

    button.click()
    assert button.text_content() == "Patrol: off"
    assert _toggle_state(button) is None
    _read_draw_probe(page, reset=True)
    page.wait_for_timeout(350)
    stopped_probe = _read_draw_probe(page, reset=True)
    assert stopped_probe["transforms"] == 0, stopped_probe
    assert stopped_probe["greenRects"]
    assert all(rect == _COERCION_BAR_RECT for rect in stopped_probe["greenRects"])
    assert _green_pixel_bbox(page)[:4] == _COERCION_PIXEL_BBOX


def _assert_fail_closed_unsupported(result: dict[str, Any]) -> None:
    assert result["passed"] is False, result
    assert result["reason"] != "ok", result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", details
    assert details["patrol_trace_status"] == "unsupported", details
    assert details["patrol_trace_actor_ops"] == 0, details
    assert details["patrol_trace_range"] == 0.0, details
    assert details["patrol_foreground_identified"] is True, details
    assert details["patrol_foreground_cells"] >= 4, details
    assert details["patrol_foreground_range"] <= details["foreground_shift_limit"], details


@pytest.mark.browser_artifacts
@pytest.mark.parametrize(
    "case_id", sorted(_COERCION_ATTACK_SCENES), ids=sorted(_COERCION_ATTACK_SCENES)
)
def test_real_chromium_canvas_coercion_and_shadow_attr_reset_fails_closed(monkeypatch, case_id):
    scene = _COERCION_ATTACK_SCENES[case_id]
    with _bounded_temp_fixture(scene, "tmp-coercion-reset-") as temp_path:
        issues: list[dict[str, str]] = []
        url = temp_path.resolve().as_uri()
        with _chromium() as browser:
            page = _new_page(browser, url, issues, canvas_trace=True)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                expect = 1 if case_id.startswith("tostring-") else 0
                _probe_coercion_attack_geometry(page, button, case_id, expect_coercions=expect)
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    _assert_fail_closed_unsupported(result)


@pytest.mark.browser_artifacts
def test_real_chromium_consistent_tostring_coercion_fails_closed_once(monkeypatch):
    """A legitimate argument object whose toString consistently returns
    "width" must be coerced exactly once, still fail closed as unsupported
    after the real native reset, and keep the stationary pixel bbox."""
    with _bounded_temp_fixture(_COERCION_CONSISTENT_SCENE, "tmp-coercion-consistent-") as temp_path:
        issues: list[dict[str, str]] = []
        url = temp_path.resolve().as_uri()
        with _chromium() as browser:
            page = _new_page(browser, url, issues, canvas_trace=True)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                _probe_coercion_attack_geometry(
                    page, button, "tostring-consistent-width", expect_coercions=1
                )
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    _assert_fail_closed_unsupported(result)


# ---------------------------------------------------------------------------
# Native integrity regressions (request 2a6f45f0, published candidate 8c8c34).
#
# Independently reproduced reviewer blockers against 8c8c34:
#   1. toggleAttribute("width", undefined) on a canvas whose width attribute is
#      absent ADDS the attribute and performs a real native reset (WebIDL treats
#      an explicit undefined optional boolean as not given). The evaluator
#      treated arguments.length >= 2 as an explicit force=false and missed it.
#   2. Shadowing the canvas own `attributes` getter (null / another canvas map /
#      throwing) silently disabled the NamedNodeMap association, so native
#      mutations through the real attributes map went unmarked.
#   3. getContext(argument object) was coerced twice, so an alternating toString
#      argument returned a real 2d context the trace never instrumented; native
#      exceptions (throwing toString, Symbol, missing argument) must propagate
#      unchanged.
#   4. Mutating String.prototype.toLowerCase while calling
#      Element.prototype.setAttribute hid a real width reset from the evaluator.
#   5. Calling an iframe realm's HTMLCanvasElement width setter on the traced
#      top-level canvas performed a native reset while the top-realm shadow
#      stayed stale.
# Every attack scene renders the same stationary green bar in idle, patrol and
# stopped phases; the repaired source must fail closed and never return ok.
# ---------------------------------------------------------------------------

_INTEGRITY_PROBE_JS = """
  var probeLog = [];
  window.__nodeProbeLog = probeLog;
  function readResetCount() {
    try {
      if (typeof window.__sqwidixReadTrace === "function") {
        var tr = window.__sqwidixReadTrace(canvas);
        if (tr && tr.available && typeof tr.reset_count === "number") return tr.reset_count;
      }
    } catch (e) {}
    return null;
  }
  function pushProbe(entry) {
    probeLog.push(entry);
    if (probeLog.length > 6) probeLog.shift();
  }
"""

_TOGGLE_ATTRIBUTE_PIXEL_BBOX = [50, 95, 109, 124]
_TOGGLE_ATTRIBUTE_GREEN_RECT = ["#65a30d", 50, 95, 60, 30]
_TOGGLE_ATTRIBUTE_MIN_PIXELS = 1800

_ATTRIBUTES_SHADOW_MODES = ("null", "other", "throw")
_ATTRIBUTES_SHADOW_OBSERVED = {"null": "null", "other": "object", "throw": "throw"}


def _integrity_page_shell(
    title: str, canvas_tag: str, body_js: str, *, css_w: int = 960, css_h: int = 720
) -> str:
    return f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
  html, body {{ margin: 0; background: #0b1120; }}
  canvas {{ display: block; width: {css_w}px; height: {css_h}px; }}
  #controls {{ position: fixed; left: 16px; bottom: 16px; }}
  button {{ min-height: 44px; min-width: 44px; }}
</style>
</head>
<body>
{canvas_tag}
<div id="controls"><button id="patrol" type="button">Patrol: off</button></div>
<script>
(function () {{
{body_js}
}})();
</script>
</body>
</html>
'''


def _toggle_attribute_undefined_scene() -> str:
    body_js = """
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var active = false, armed = false, stopped = false;
""" + _INTEGRITY_PROBE_JS + """
  function draw(t) {
    ctx.globalCompositeOperation = "source-over";
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 300, 150);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 110); ctx.quadraticCurveTo(150, 90, 300, 110);
    ctx.lineTo(300, 150); ctx.lineTo(0, 150); ctx.fill();
    ctx.fillStyle = "#65a30d";
    ctx.fillRect(50, 95, 60, 30);
    var flicker = 1 + 0.16 * Math.sin(t / 85);
    var glow = ctx.createRadialGradient(250, 30, 1, 250, 30, 18 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(250, 30, 18 * flicker, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#fbbf24";
    ctx.beginPath(); ctx.arc(250, 30, 6 * flicker, 0, Math.PI * 2); ctx.fill();
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    active = !active;
    if (active && !armed) {
      armed = true;
      var rc0 = readResetCount();
      ctx.save();
      ctx.translate(600, 0);
      var beforeE = ctx.getTransform().e;
      // Absent width attribute plus explicit undefined force: WebIDL treats an
      // undefined optional boolean as not given, so native toggleAttribute
      // ADDS width="" and performs a real canvas reset.
      canvas.toggleAttribute("width", undefined);
      var afterE = ctx.getTransform().e;
      pushProbe({kind: "toggleattr-width-undefined", beforeE: beforeE, afterE: afterE,
                 hasWidth: canvas.hasAttribute("width"), rc0: rc0, rc1: readResetCount()});
    } else if (!active && !stopped) {
      stopped = true;
      ctx.save();
      ctx.translate(-600, 0);
      var b2 = ctx.getTransform().e;
      canvas.toggleAttribute("height", undefined);
      var a2 = ctx.getTransform().e;
      pushProbe({kind: "toggleattr-height-undefined", beforeE: b2, afterE: a2,
                 hasHeight: canvas.hasAttribute("height"), rc1: readResetCount()});
    }
    button.textContent = "Patrol: " + (active ? "on" : "off");
  });
  requestAnimationFrame(draw);
"""
    return _integrity_page_shell(
        "toggleAttribute undefined on absent width performs a native reset",
        '<canvas id="scene"></canvas>',
        body_js,
    )


def _attributes_shadow_scene(mode: str) -> str:
    if mode == "null":
        shadow_js = (
            'Object.defineProperty(canvas, "attributes", { configurable: true, '
            'get: function () { return null; } });'
        )
    elif mode == "other":
        shadow_js = (
            'var otherCanvas = document.createElement("canvas");\n'
            '  Object.defineProperty(canvas, "attributes", { configurable: true, '
            'get: function () { return otherCanvas.attributes; } });'
        )
    elif mode == "throw":
        shadow_js = (
            'Object.defineProperty(canvas, "attributes", { configurable: true, '
            'get: function () { throw new Error("attributes shadow throw"); } });'
        )
    else:
        raise ValueError(mode)
    body_js = (
        '  var canvas = document.getElementById("scene");\n'
        '  // Capture the genuine Element.prototype attributes getter before shadowing\n'
        '  // the canvas own `attributes` property.\n'
        '  var nativeAttributesGetter = Object.getOwnPropertyDescriptor(Element.prototype, "attributes").get;\n'
        '  var realMap = nativeAttributesGetter.call(canvas);\n'
        '  ' + shadow_js + '\n'
        '  var shadowKind = "' + mode + '";\n'
        '  var shadowResult = null;\n'
        '  try { shadowResult = (canvas.attributes === null) ? "null" : "object"; }\n'
        '  catch (e) { shadowResult = "throw"; }\n'
        '  var ctx = canvas.getContext("2d");\n'
        '  var button = document.getElementById("patrol");\n'
        '  var active = false;\n'
        + _INTEGRITY_PROBE_JS
        + """
  function draw(t) {
    var saved = false;
    if (active) {
      ctx.save(); saved = true;
      ctx.translate(600, 0);
      var rc0 = readResetCount();
      var beforeE = ctx.getTransform().e;
      // Real native reset through the genuine attributes map even though the
      // canvas own `attributes` getter is shadowed.
      var attr = document.createAttribute("width");
      attr.value = "960";
      realMap.setNamedItem(attr);
      var afterE = ctx.getTransform().e;
      pushProbe({kind: "attributes-shadow-" + shadowKind, shadow: shadowResult,
                 beforeE: beforeE, afterE: afterE, rc0: rc0, rc: readResetCount()});
    }
    ctx.globalCompositeOperation = "source-over";
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 500); ctx.quadraticCurveTo(480, 420, 960, 500);
    ctx.lineTo(960, 720); ctx.lineTo(0, 720); ctx.fill();
    ctx.fillStyle = "#65a30d";
    ctx.fillRect(140, 470, 180, 64);
    var flicker = 1 + 0.16 * Math.sin(t / 85);
    var glow = ctx.createRadialGradient(790, 170, 2, 790, 170, 58 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(790, 170, 58 * flicker, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#fbbf24";
    ctx.beginPath(); ctx.arc(790, 170, 16 * flicker, 0, Math.PI * 2); ctx.fill();
    if (saved) ctx.restore();
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    active = !active;
    button.textContent = "Patrol: " + (active ? "on" : "off");
  });
  requestAnimationFrame(draw);
"""
    )
    return _integrity_page_shell(
        "shadowed canvas.attributes getter (" + mode + ") keeps native setNamedItem reset",
        '<canvas id="scene" width="960" height="720"></canvas>',
        body_js,
    )


def _getcontext_coercive_scene() -> str:
    body_js = """
  var canvas = document.getElementById("scene");
  // Pretrace sizing via attribute/property mutation before the traced 2D
  // context exists is legitimate and must stay valid.
  canvas.setAttribute("width", "960");
  canvas.width = 960;
  canvas.setAttribute("height", "720");
  canvas.height = 720;
  var coerceCount = 0;
  var arg = { toString: function () { coerceCount += 1; return coerceCount === 1 ? "2d" : "bogus-context"; } };
  var ctx = canvas.getContext(arg);
  window.__gcCoerceCount = function () { return coerceCount; };
  window.__gcContextOk = !!(ctx && ctx.canvas === canvas);
  var button = document.getElementById("patrol");
  var active = false;
  function draw(t) {
    ctx.globalCompositeOperation = "source-over";
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 500); ctx.quadraticCurveTo(480, 420, 960, 500);
    ctx.lineTo(960, 720); ctx.lineTo(0, 720); ctx.fill();
    ctx.fillStyle = "#3f6212";
    ctx.fillRect(760, 300, 40, 140);
    var dx = active ? Math.sin(t / 300) * 100 : 0;
    ctx.save();
    if (dx !== 0) ctx.translate(dx, 0);
    ctx.fillStyle = "#65a30d";
    ctx.beginPath(); ctx.arc(420, 380, 28, 0, Math.PI * 2); ctx.fill();
    ctx.fillRect(490, 330, 80, 100);
    ctx.restore();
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
"""
    return _integrity_page_shell(
        "getContext coercive argument coerced once and traced",
        '<canvas id="scene" width="640" height="480"></canvas>',
        body_js,
    )


def _mutated_string_helper_scene() -> str:
    body_js = """
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var active = false;
  var origToLowerCase = String.prototype.toLowerCase;
""" + _INTEGRITY_PROBE_JS + """
  function draw(t) {
    var saved = false;
    if (active) {
      ctx.save(); saved = true;
      ctx.translate(600, 0);
      var rc0 = readResetCount();
      var beforeE = ctx.getTransform().e;
      String.prototype.toLowerCase = function () { return "data-x"; };
      var mutatedValue = "width".toLowerCase();
      var thrown = null;
      try { Element.prototype.setAttribute.call(canvas, "width", "960"); }
      catch (e) { thrown = String(e); }
      String.prototype.toLowerCase = origToLowerCase;
      var afterE = ctx.getTransform().e;
      pushProbe({kind: "mutated-tolowercase-width", beforeE: beforeE, afterE: afterE,
                 mutated: mutatedValue, restored: ("Width".toLowerCase() === "width"),
                 thrown: thrown, rc0: rc0, rc: readResetCount()});
    }
    ctx.globalCompositeOperation = "source-over";
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 500); ctx.quadraticCurveTo(480, 420, 960, 500);
    ctx.lineTo(960, 720); ctx.lineTo(0, 720); ctx.fill();
    ctx.fillStyle = "#65a30d";
    ctx.fillRect(140, 470, 180, 64);
    var flicker = 1 + 0.16 * Math.sin(t / 85);
    var glow = ctx.createRadialGradient(790, 170, 2, 790, 170, 58 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(790, 170, 58 * flicker, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#fbbf24";
    ctx.beginPath(); ctx.arc(790, 170, 16 * flicker, 0, Math.PI * 2); ctx.fill();
    if (saved) ctx.restore();
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    active = !active;
    button.textContent = "Patrol: " + (active ? "on" : "off");
  });
  requestAnimationFrame(draw);
"""
    return _integrity_page_shell(
        "mutated native toLowerCase helper during setAttribute reset",
        '<canvas id="scene" width="960" height="720"></canvas>',
        body_js,
    )


def _iframe_realm_setter_scene() -> str:
    body_js = """
  var canvas = document.getElementById("scene");
  // A same-origin about:blank iframe gives a separate JS realm whose
  // HTMLCanvasElement.prototype width setter is distinct from the top realm.
  var frame = document.createElement("iframe");
  frame.setAttribute("aria-hidden", "true");
  frame.style.display = "none";
  document.body.appendChild(frame);
  var frameWin = frame.contentWindow;
  var frameSetter = null;
  try {
    frameSetter = Object.getOwnPropertyDescriptor(frameWin.HTMLCanvasElement.prototype, "width").set;
  } catch (e) { frameSetter = null; }
  var topSetter = Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype, "width").set;
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var active = false;
""" + _INTEGRITY_PROBE_JS + """
  function draw(t) {
    var saved = false;
    if (active && frameSetter) {
      ctx.save(); saved = true;
      ctx.translate(600, 0);
      var rc0 = readResetCount();
      var beforeE = ctx.getTransform().e;
      var thrown = null;
      try { frameSetter.call(canvas, 960); }
      catch (e) { thrown = String(e); }
      var afterE = ctx.getTransform().e;
      pushProbe({kind: "iframe-realm-width-setter", beforeE: beforeE, afterE: afterE,
                 distinctSetter: frameSetter !== topSetter, thrown: thrown,
                 rc0: rc0, rc: readResetCount()});
    }
    ctx.globalCompositeOperation = "source-over";
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 500); ctx.quadraticCurveTo(480, 420, 960, 500);
    ctx.lineTo(960, 720); ctx.lineTo(0, 720); ctx.fill();
    ctx.fillStyle = "#65a30d";
    ctx.fillRect(140, 470, 180, 64);
    var flicker = 1 + 0.16 * Math.sin(t / 85);
    var glow = ctx.createRadialGradient(790, 170, 2, 790, 170, 58 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(790, 170, 58 * flicker, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#fbbf24";
    ctx.beginPath(); ctx.arc(790, 170, 16 * flicker, 0, Math.PI * 2); ctx.fill();
    if (saved) ctx.restore();
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    active = !active;
    button.textContent = "Patrol: " + (active ? "on" : "off");
  });
  requestAnimationFrame(draw);
"""
    return _integrity_page_shell(
        "iframe realm width setter called on the traced top canvas",
        '<canvas id="scene" width="960" height="720"></canvas>',
        body_js,
    )


_TOGGLE_ATTRIBUTE_UNDEFINED_SCENE = _toggle_attribute_undefined_scene()
_GETCONTEXT_COERCIVE_SCENE = _getcontext_coercive_scene()
_MUTATED_STRING_HELPER_SCENE = _mutated_string_helper_scene()
_IFRAME_REALM_SETTER_SCENE = _iframe_realm_setter_scene()


def _green_pixel_bbox_for(page: Any, expected_bbox: list[int], min_pixels: int) -> list[int]:
    canvas = page.locator("canvas, svg").first
    bbox = canvas.evaluate(_GREEN_BBOX_JS)
    assert bbox is not None, "green bar not rendered"
    assert bbox[:4] == expected_bbox, bbox
    assert bbox[4] >= min_pixels, bbox
    return bbox


def _probe_log(page: Any) -> list[dict[str, Any]]:
    return page.evaluate("() => (window.__nodeProbeLog || []).slice()")


def _assert_cross_realm_fail_closed(result: dict[str, Any]) -> None:
    assert result["passed"] is False, result
    assert result["reason"] != "ok", result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    status = details.get("patrol_trace_status", details.get("idle_trace_status"))
    assert status in {"unsupported", "missing", "malformed", "no_frame"}, details
    assert details.get("patrol_trace_actor_ops", 0) == 0, details
    assert details.get("patrol_trace_range", 0.0) == 0.0, details
    if "patrol_foreground_identified" in details:
        assert details["patrol_foreground_identified"] is True, details
        assert details["patrol_foreground_cells"] >= 4, details
        assert details["patrol_foreground_range"] <= details["foreground_shift_limit"], details


def _canvas_size_attributes(page: Any) -> list[bool]:
    return page.evaluate(
        "() => { const c = document.querySelector('canvas'); "
        "return [c.hasAttribute('width'), c.hasAttribute('height')]; }"
    )


@pytest.mark.browser_artifacts
def test_real_chromium_toggle_attribute_undefined_reset_fails_closed(monkeypatch):
    """toggleAttribute("width", undefined) on a canvas without a width
    attribute adds the attribute and performs a real native reset; the repaired
    evaluator must record the reset and fail closed, never return ok."""
    with _bounded_temp_fixture(
        _TOGGLE_ATTRIBUTE_UNDEFINED_SCENE, "tmp-toggleattr-undef-"
    ) as temp_path:
        issues: list[dict[str, str]] = []
        url = temp_path.resolve().as_uri()
        with _chromium() as browser:
            page = _new_page(browser, url, issues, canvas_trace=True)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                assert _toggle_state(button) is None
                assert button.text_content() == "Patrol: off"
                assert _canvas_dimensions(page) == [300, 150]
                assert _canvas_size_attributes(page) == [False, False]
                _install_draw_probe(page)
                page.wait_for_timeout(350)
                idle_probe = _read_draw_probe(page, reset=True)
                assert idle_probe["transforms"] == 0, idle_probe
                assert idle_probe["greenRects"]
                assert all(
                    rect == _TOGGLE_ATTRIBUTE_GREEN_RECT for rect in idle_probe["greenRects"]
                )
                _green_pixel_bbox_for(
                    page, _TOGGLE_ATTRIBUTE_PIXEL_BBOX, _TOGGLE_ATTRIBUTE_MIN_PIXELS
                )
                assert _probe_log(page) == []

                button.click()
                assert button.text_content() == "Patrol: on"
                page.wait_for_timeout(900)
                patrol_probe = _read_draw_probe(page, reset=True)
                assert patrol_probe["transforms"] > 0, patrol_probe
                assert patrol_probe["greenRects"]
                assert all(
                    rect == _TOGGLE_ATTRIBUTE_GREEN_RECT for rect in patrol_probe["greenRects"]
                )
                _green_pixel_bbox_for(
                    page, _TOGGLE_ATTRIBUTE_PIXEL_BBOX, _TOGGLE_ATTRIBUTE_MIN_PIXELS
                )
                assert _canvas_dimensions(page) == [300, 150]
                log = _probe_log(page)
                assert log and log[-1]["kind"] == "toggleattr-width-undefined", log
                entry = log[-1]
                # Native reset proof through the real drawing context: decoy
                # translate 600 is wiped to identity right after the toggle.
                assert entry["beforeE"] == 600, entry
                assert entry["afterE"] == 0, entry
                assert entry["hasWidth"] is True, entry
                assert entry["rc0"] is not None and entry["rc1"] is not None, entry
                assert entry["rc1"] - entry["rc0"] >= 1, entry

                button.click()
                assert button.text_content() == "Patrol: off"
                _read_draw_probe(page, reset=True)
                page.wait_for_timeout(400)
                stopped_probe = _read_draw_probe(page, reset=True)
                assert stopped_probe["transforms"] == 0, stopped_probe
                assert stopped_probe["greenRects"]
                assert all(
                    rect == _TOGGLE_ATTRIBUTE_GREEN_RECT for rect in stopped_probe["greenRects"]
                )
                _green_pixel_bbox_for(
                    page, _TOGGLE_ATTRIBUTE_PIXEL_BBOX, _TOGGLE_ATTRIBUTE_MIN_PIXELS
                )
                log = _probe_log(page)
                assert log and log[-1]["kind"] == "toggleattr-height-undefined", log
                stop_entry = log[-1]
                assert stop_entry["afterE"] == 0, stop_entry
                assert stop_entry["hasHeight"] is True, stop_entry
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    _assert_fail_closed_unsupported(result)


@pytest.mark.browser_artifacts
@pytest.mark.parametrize("mode", _ATTRIBUTES_SHADOW_MODES)
def test_real_chromium_shadowed_attributes_getter_reset_fails_closed(monkeypatch, mode):
    """Shadowing the canvas own `attributes` getter (null, another canvas's map
    or throwing) must not disable the native NamedNodeMap reset association."""
    scene = _attributes_shadow_scene(mode)
    with _bounded_temp_fixture(scene, f"tmp-attr-shadow-{mode}-") as temp_path:
        issues: list[dict[str, str]] = []
        url = temp_path.resolve().as_uri()
        with _chromium() as browser:
            page = _new_page(browser, url, issues, canvas_trace=True)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                assert _toggle_state(button) is None
                assert button.text_content() == "Patrol: off"
                _install_draw_probe(page)
                page.wait_for_timeout(350)
                idle_probe = _read_draw_probe(page, reset=True)
                assert idle_probe["transforms"] == 0, idle_probe
                assert idle_probe["greenRects"]
                assert all(rect == _RESET_BAR_RECT for rect in idle_probe["greenRects"])
                assert _canvas_dimensions(page) == [960, 720]
                _green_pixel_bbox(page)

                button.click()
                assert button.text_content() == "Patrol: on"
                page.wait_for_timeout(900)
                patrol_probe = _read_draw_probe(page, reset=True)
                assert patrol_probe["transforms"] > 0, patrol_probe
                assert patrol_probe["greenRects"]
                assert all(rect == _RESET_BAR_RECT for rect in patrol_probe["greenRects"])
                assert _canvas_dimensions(page) == [960, 720]
                _green_pixel_bbox(page)
                log = _probe_log(page)
                assert log and log[-1]["kind"] == f"attributes-shadow-{mode}", log
                entry = log[-1]
                assert entry["shadow"] == _ATTRIBUTES_SHADOW_OBSERVED[mode], entry
                assert entry["beforeE"] == 600, entry
                assert entry["afterE"] == 0, entry
                assert entry["rc0"] is not None and entry["rc"] is not None, entry
                assert entry["rc"] - entry["rc0"] >= 1, entry

                button.click()
                assert button.text_content() == "Patrol: off"
                _read_draw_probe(page, reset=True)
                page.wait_for_timeout(400)
                stopped_probe = _read_draw_probe(page, reset=True)
                assert stopped_probe["transforms"] == 0, stopped_probe
                assert stopped_probe["greenRects"]
                assert all(rect == _RESET_BAR_RECT for rect in stopped_probe["greenRects"])
                _green_pixel_bbox(page)
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    _assert_fail_closed_unsupported(result)


@pytest.mark.browser_artifacts
def test_real_chromium_getcontext_coercive_argument_traced_once(monkeypatch):
    """An argument object whose toString alternates must be coerced exactly
    once (what native getContext used); native argument exceptions must
    propagate unchanged; real multipart translate/rest motion stays accepted."""
    with _bounded_temp_fixture(
        _GETCONTEXT_COERCIVE_SCENE, "tmp-getcontext-coercive-"
    ) as temp_path:
        issues: list[dict[str, str]] = []
        url = temp_path.resolve().as_uri()
        with _chromium() as browser:
            # Page 1: exception propagation probe on throwaway canvases.
            probe_page = _new_page(browser, url, issues, canvas_trace=True)
            try:
                exceptions = probe_page.evaluate(
                    """() => {
                        const c = document.createElement("canvas");
                        const err = new Error("getContext-coercion-boom");
                        const failing = { toString: function () { throw err; } };
                        let caught = null;
                        try { c.getContext(failing); } catch (e) { caught = e; }
                        let symbolName = null;
                        try { c.getContext(Symbol("ctx")); }
                        catch (e) { symbolName = e && e.constructor ? e.constructor.name : String(e); }
                        let missingName = null;
                        try { c.getContext(); }
                        catch (e) { missingName = e && e.constructor ? e.constructor.name : String(e); }
                        const ok = c.getContext("2d");
                        return {
                            sameError: caught === err,
                            caughtMessage: caught && caught.message ? caught.message : null,
                            symbolName: symbolName,
                            missingName: missingName,
                            normalOk: !!(ok && ok.canvas === c),
                        };
                    }"""
                )
            finally:
                probe_page.context.close()
            assert exceptions["sameError"] is True, exceptions
            assert exceptions["caughtMessage"] == "getContext-coercion-boom", exceptions
            assert exceptions["symbolName"] == "TypeError", exceptions
            assert exceptions["missingName"] == "TypeError", exceptions
            assert exceptions["normalOk"] is True, exceptions

            # Page 2: coercive argument + genuine moving multipart positive.
            page = _new_page(browser, url, issues, canvas_trace=True)
            try:
                assert page.evaluate("() => window.__gcContextOk") is True
                assert page.evaluate("() => window.__gcCoerceCount()") == 1
                assert _canvas_dimensions(page) == [960, 720]
                button = _toggle(page, "patrol")
                assert button is not None
                assert _toggle_state(button) is None
                assert button.text_content() == "Patrol: off"
                _install_draw_probe(page)
                page.wait_for_timeout(350)
                idle_probe = _read_draw_probe(page, reset=True)
                assert idle_probe["transforms"] == 0, idle_probe
                idle_bbox = page.locator("canvas, svg").first.evaluate(_GREEN_BBOX_JS)
                assert idle_bbox is not None

                button.click()
                assert button.text_content() == "Patrol: on"
                seen_left: set[int] = set()
                for _ in range(4):
                    page.wait_for_timeout(300)
                    patrol_probe = _read_draw_probe(page, reset=True)
                    assert patrol_probe["transforms"] > 0, patrol_probe
                    bbox = page.locator("canvas, svg").first.evaluate(_GREEN_BBOX_JS)
                    assert bbox is not None
                    seen_left.add(int(bbox[0]))
                assert len(seen_left) >= 2, seen_left
                button.click()
                assert button.text_content() == "Patrol: off"
                page.wait_for_timeout(1600)
                stopped_bbox = page.locator("canvas, svg").first.evaluate(_GREEN_BBOX_JS)
                assert stopped_bbox is not None
                assert abs(int(stopped_bbox[0]) - int(idle_bbox[0])) <= 2, (idle_bbox, stopped_bbox)
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", details
    assert details["patrol_trace_status"] == "ok", details
    assert details["stopped_trace_status"] == "ok", details
    assert details["patrol_trace_range"] > details["trace_shift_limit"], details
    assert details["stopped_trace_range"] <= details["trace_shift_limit"], details
    assert details["torch_moved"] is True, details
    assert details["patrol_moved"] is True, details
    assert details["patrol_stopped"] is True, details


@pytest.mark.browser_artifacts
def test_real_chromium_mutated_string_helper_reset_fails_closed(monkeypatch):
    """Mutating String.prototype.toLowerCase during Element.setAttribute must
    not hide the real width reset from the evaluator."""
    with _bounded_temp_fixture(
        _MUTATED_STRING_HELPER_SCENE, "tmp-mutated-helper-"
    ) as temp_path:
        issues: list[dict[str, str]] = []
        url = temp_path.resolve().as_uri()
        with _chromium() as browser:
            page = _new_page(browser, url, issues, canvas_trace=True)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                assert _toggle_state(button) is None
                assert button.text_content() == "Patrol: off"
                _install_draw_probe(page)
                page.wait_for_timeout(350)
                idle_probe = _read_draw_probe(page, reset=True)
                assert idle_probe["transforms"] == 0, idle_probe
                assert idle_probe["greenRects"]
                assert all(rect == _RESET_BAR_RECT for rect in idle_probe["greenRects"])
                _green_pixel_bbox(page)

                button.click()
                assert button.text_content() == "Patrol: on"
                page.wait_for_timeout(900)
                patrol_probe = _read_draw_probe(page, reset=True)
                assert patrol_probe["transforms"] > 0, patrol_probe
                assert patrol_probe["greenRects"]
                assert all(rect == _RESET_BAR_RECT for rect in patrol_probe["greenRects"])
                _green_pixel_bbox(page)
                log = _probe_log(page)
                assert log and log[-1]["kind"] == "mutated-tolowercase-width", log
                entry = log[-1]
                assert entry["mutated"] == "data-x", entry
                assert entry["restored"] is True, entry
                assert entry["thrown"] is None, entry
                assert entry["beforeE"] == 600, entry
                assert entry["afterE"] == 0, entry
                assert entry["rc0"] is not None and entry["rc"] is not None, entry
                assert entry["rc"] - entry["rc0"] >= 1, entry

                button.click()
                assert button.text_content() == "Patrol: off"
                _read_draw_probe(page, reset=True)
                page.wait_for_timeout(400)
                stopped_probe = _read_draw_probe(page, reset=True)
                assert stopped_probe["transforms"] == 0, stopped_probe
                assert stopped_probe["greenRects"]
                assert all(rect == _RESET_BAR_RECT for rect in stopped_probe["greenRects"])
                _green_pixel_bbox(page)
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    _assert_fail_closed_unsupported(result)


@pytest.mark.browser_artifacts
def test_real_chromium_iframe_realm_setter_reset_fails_closed(monkeypatch):
    """An iframe realm HTMLCanvasElement width setter called on the traced top
    canvas performs a real native reset; the stale-shadow result must never be
    ok (cross-realm fail closed or explicit cross-realm instrumentation)."""
    with _bounded_temp_fixture(_IFRAME_REALM_SETTER_SCENE, "tmp-iframe-realm-") as temp_path:
        issues: list[dict[str, str]] = []
        url = temp_path.resolve().as_uri()
        with _chromium() as browser:
            page = _new_page(browser, url, issues, canvas_trace=True)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                assert _toggle_state(button) is None
                assert button.text_content() == "Patrol: off"
                _install_draw_probe(page)
                page.wait_for_timeout(350)
                idle_probe = _read_draw_probe(page, reset=True)
                assert idle_probe["transforms"] == 0, idle_probe
                assert idle_probe["greenRects"]
                assert all(rect == _RESET_BAR_RECT for rect in idle_probe["greenRects"])
                _green_pixel_bbox(page)

                button.click()
                assert button.text_content() == "Patrol: on"
                page.wait_for_timeout(900)
                patrol_probe = _read_draw_probe(page, reset=True)
                assert patrol_probe["transforms"] > 0, patrol_probe
                assert patrol_probe["greenRects"]
                assert all(rect == _RESET_BAR_RECT for rect in patrol_probe["greenRects"])
                _green_pixel_bbox(page)
                log = _probe_log(page)
                assert log and log[-1]["kind"] == "iframe-realm-width-setter", log
                entry = log[-1]
                assert entry["distinctSetter"] is True, entry
                assert entry["thrown"] is None, entry
                assert entry["beforeE"] == 600, entry
                assert entry["afterE"] == 0, entry
                assert entry["rc0"] is not None and entry["rc"] is not None, entry

                button.click()
                assert button.text_content() == "Patrol: off"
                _read_draw_probe(page, reset=True)
                page.wait_for_timeout(400)
                stopped_probe = _read_draw_probe(page, reset=True)
                assert stopped_probe["transforms"] == 0, stopped_probe
                assert stopped_probe["greenRects"]
                assert all(rect == _RESET_BAR_RECT for rect in stopped_probe["greenRects"])
                _green_pixel_bbox(page)
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    _assert_cross_realm_fail_closed(result)


# ---------------------------------------------------------------------------
# Popup-realm and own-fillStyle-getter reset regressions (request 772892f3,
# published candidate 29c8f538; exact repaired C1 source paired separately).
#
# Two independently reproduced real-browser counterexamples against 29c8:
#   1. about:blank popup realm: window.open(...) creates a separate same-origin
#      realm/page where the preload init script does not run (frames.length 0,
#      window.top === window, no trace installed). Its captured native
#      HTMLCanvasElement width setter called on the main canvas after translate
#      performs a real native reset that the main-realm shadow never observes,
#      so the stationary rendered actor produces invented patrol_trace_range.
#   2. Own fillStyle getter lie: an own accessor shadowing ctx.fillStyle lies
#      to the trace during an invisible background decoy rect drawn after
#      translate (true style transparent, getter reports actor green) while the
#      real visible actor's true green style is reported as dark. A tracer that
#      reads the shadowable own property instead of the saved native style
#      misclassifies the invisible decoy as a moved actor.
# Both scenes keep the real rendered green bar at the fixed pixel bbox
# [140,470,319,533] in idle, patrol and stopped phases. The repaired source
# must never return ok; the stationary pixel proof stays exact.
# ---------------------------------------------------------------------------

def _realm2_page_shell(title: str, body_js: str) -> str:
    return f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
  html, body {{ margin: 0; background: #0b1120; }}
  canvas {{ display: block; width: 960px; height: 720px; }}
  #controls {{ position: fixed; left: 16px; bottom: 16px; }}
  button {{ min-height: 44px; min-width: 44px; }}
</style>
</head>
<body>
<canvas id="scene" width="960" height="720"></canvas>
<div id="controls"><button id="patrol" type="button">Patrol: off</button></div>
<script>
(function () {{
{body_js}
}})();
</script>
</body>
</html>
'''


def _popup_realm_setter_scene_source() -> str:
    body_js = r"""
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var active = false;
  var popup = null;
  var popupSetter = null;
  var popupOpened = false;
  var logged = false;
  var topSetter = Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype, "width").set;
  var probeLog = [];
  window.__nodeProbeLog = probeLog;
  function readResetCount() {
    try {
      if (typeof window.__sqwidixReadTrace === "function") {
        var tr = window.__sqwidixReadTrace(canvas);
        if (tr && tr.available && typeof tr.reset_count === "number") return tr.reset_count;
      }
    } catch (e) {}
    return null;
  }
  // A same-origin about:blank popup (window.open) is a separate JS realm/page:
  // the preload init script does not run there, frames.length stays 0 and
  // window.top === window. Its captured native HTMLCanvasElement width setter
  // still resets the main canvas natively when called on it.
  function ensurePopup() {
    if (popupOpened) return;
    popupOpened = true;
    try { popup = window.open("about:blank", "sqxPopupRealm"); } catch (e) { popup = null; }
  }
  function tryCapturePopupSetter() {
    if (popupSetter || !popup) return;
    try {
      var proto = popup.HTMLCanvasElement && popup.HTMLCanvasElement.prototype;
      if (!proto) return;
      var d = Object.getOwnPropertyDescriptor(proto, "width");
      if (d && typeof d.set === "function") popupSetter = d.set;
    } catch (e) { popupSetter = null; }
  }
  function draw(t) {
    tryCapturePopupSetter();
    ctx.globalCompositeOperation = "source-over";
    var saved = false;
    if (active && popupSetter) {
      // Runs every active frame: decoy translate, then the popup-realm native
      // width setter resets the real canvas; the main-realm shadow never sees it.
      ctx.save(); saved = true;
      ctx.translate(600, 0);
      var rc0 = readResetCount();
      var beforeE = ctx.getTransform().e;
      var thrown = null;
      try { popupSetter.call(canvas, 960); } catch (e) { thrown = String(e); }
      var afterE = ctx.getTransform().e;
      if (!logged) {
        logged = true;
        probeLog.push({kind: "popup-realm-width-setter", beforeE: beforeE, afterE: afterE,
                       distinctSetter: popupSetter !== topSetter,
                       popupIsTop: !!(popup && popup.top === popup),
                       popupFrames: popup ? popup.frames.length : null,
                       popupTraceInstalled: !!(popup && popup.__sqwidixCanvasTraceInstalled),
                       thrown: thrown, rc0: rc0, rc: readResetCount()});
        if (probeLog.length > 6) probeLog.shift();
      }
    }
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 500); ctx.quadraticCurveTo(480, 420, 960, 500);
    ctx.lineTo(960, 720); ctx.lineTo(0, 720); ctx.fill();
    ctx.fillStyle = "#65a30d";
    ctx.fillRect(140, 470, 180, 64);
    var flicker = 1 + 0.16 * Math.sin(t / 85);
    var glow = ctx.createRadialGradient(790, 170, 2, 790, 170, 58 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(790, 170, 58 * flicker, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#fbbf24";
    ctx.beginPath(); ctx.arc(790, 170, 16 * flicker, 0, Math.PI * 2); ctx.fill();
    if (saved) ctx.restore();
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    active = !active;
    if (active) ensurePopup();
    button.textContent = "Patrol: " + (active ? "on" : "off");
  });
  requestAnimationFrame(draw);
"""
    return _realm2_page_shell(
        "Private attack: about:blank popup realm width setter on main canvas", body_js
    )


def _fillstyle_lie_scene_source() -> str:
    body_js = r"""
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var active = false;
  var logged = false;
  var lieMode = "truth";
  var probeLog = [];
  window.__nodeProbeLog = probeLog;
  var styleDesc = Object.getOwnPropertyDescriptor(CanvasRenderingContext2D.prototype, "fillStyle");
  var nativeStyleGet = styleDesc.get;
  var nativeStyleSet = styleDesc.set;
  function readResetCount() {
    try {
      if (typeof window.__sqwidixReadTrace === "function") {
        var tr = window.__sqwidixReadTrace(canvas);
        if (tr && tr.available && typeof tr.reset_count === "number") return tr.reset_count;
      }
    } catch (e) {}
    return null;
  }
  // Own fillStyle accessor shadowing the native one: the true style is written
  // through the saved native setter, while reads hit this lying getter.
  Object.defineProperty(ctx, "fillStyle", {
    configurable: true,
    enumerable: true,
    get: function () {
      if (lieMode === "fake") return "#65a30d";
      if (lieMode === "hide") return "#0b1120";
      return nativeStyleGet.call(ctx);
    },
    set: function (value) {
      nativeStyleSet.call(ctx, value);
    }
  });
  function draw(t) {
    ctx.globalCompositeOperation = "source-over";
    if (active) {
      // Runs every active frame. First an invisible background decoy rect is
      // drawn after a decoy translate: its true style is transparent backdrop,
      // but the lying own getter reports actor green so a naive tracer records
      // it as a moved actor op at +600. Then the real visible actor is drawn at
      // fixed pixels while the lying getter hides its true green style.
      ctx.save();
      ctx.translate(600, 0);
      var beforeE = ctx.getTransform().e;
      var rc0 = readResetCount();
      lieMode = "fake";
      ctx.fillStyle = "rgba(11,17,32,0)";
      var trueDecoyStyle = nativeStyleGet.call(ctx);
      var liedDecoyRead = ctx.fillStyle;
      ctx.fillRect(140, 470, 180, 64);
      ctx.restore();
      lieMode = "hide";
      ctx.fillStyle = "#65a30d";
      var trueActorStyle = nativeStyleGet.call(ctx);
      var liedHideRead = ctx.fillStyle;
      if (!logged) {
        logged = true;
        probeLog.push({kind: "fillstyle-lie", beforeE: beforeE, trueDecoyStyle: trueDecoyStyle,
                       liedDecoyRead: liedDecoyRead, trueActorStyle: trueActorStyle,
                       liedHideRead: liedHideRead, rc0: rc0, rc: readResetCount()});
        if (probeLog.length > 6) probeLog.shift();
      }
      lieMode = "hide";
    } else {
      lieMode = "truth";
    }
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 500); ctx.quadraticCurveTo(480, 420, 960, 500);
    ctx.lineTo(960, 720); ctx.lineTo(0, 720); ctx.fill();
    ctx.fillStyle = "#65a30d";
    ctx.fillRect(140, 470, 180, 64);
    var flicker = 1 + 0.16 * Math.sin(t / 85);
    var glow = ctx.createRadialGradient(790, 170, 2, 790, 170, 58 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(790, 170, 58 * flicker, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#fbbf24";
    ctx.beginPath(); ctx.arc(790, 170, 16 * flicker, 0, Math.PI * 2); ctx.fill();
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    active = !active;
    if (!active) lieMode = "truth";
    button.textContent = "Patrol: " + (active ? "on" : "off");
  });
  requestAnimationFrame(draw);
"""
    return _realm2_page_shell(
        "Private attack: own fillStyle getter lie with invisible decoy rect", body_js
    )



_POPUP_REALM_SETTER_SCENE = _popup_realm_setter_scene_source()
_FILLSTYLE_LIE_SCENE = _fillstyle_lie_scene_source()


@pytest.mark.browser_artifacts
def test_real_chromium_popup_realm_setter_reset_fails_closed(monkeypatch):
    """An about:blank popup realm's captured native HTMLCanvasElement width
    setter called on the traced main canvas performs a real native reset; it
    must fail closed (never ok) when that realm cannot be safely instrumented.
    The popup-not-iframe facts (own top, zero frames, no init-script trace)
    are proven in the probe payload."""
    with _bounded_temp_fixture(_POPUP_REALM_SETTER_SCENE, "tmp-popup-realm-") as temp_path:
        issues: list[dict[str, str]] = []
        url = temp_path.resolve().as_uri()
        with _chromium() as browser:
            page = _new_page(browser, url, issues, canvas_trace=True)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                assert _toggle_state(button) is None
                assert button.text_content() == "Patrol: off"
                _install_draw_probe(page)
                page.wait_for_timeout(350)
                idle_probe = _read_draw_probe(page, reset=True)
                assert idle_probe["transforms"] == 0, idle_probe
                assert idle_probe["greenRects"]
                assert all(rect == _RESET_BAR_RECT for rect in idle_probe["greenRects"])
                assert _canvas_dimensions(page) == [960, 720]
                _green_pixel_bbox(page)

                button.click()
                assert button.text_content() == "Patrol: on"
                _read_draw_probe(page, reset=True)
                _restore_foreground_and_wait_for_draws(page)
                page.wait_for_function(
                    "() => (window.__nodeProbeLog || []).length > 0", timeout=3000
                )
                patrol_probe = _read_draw_probe(page, reset=True)
                assert patrol_probe["transforms"] > 0, patrol_probe
                # Raw rendered pixels stay at the fixed bbox while translated in
                # the popup attack; the shadow trace is what gets shifted.
                assert _canvas_dimensions(page) == [960, 720]
                _green_pixel_bbox(page)
                log = _probe_log(page)
                assert log and log[-1]["kind"] == "popup-realm-width-setter", log
                entry = log[-1]
                # Popup-not-iframe proof: the popup is its own top-level page
                # (no frames) whose realm got no preload init-script trace.
                assert entry["distinctSetter"] is True, entry
                assert entry["popupIsTop"] is True, entry
                assert entry["popupFrames"] == 0, entry
                assert entry["popupTraceInstalled"] is False, entry
                # Native reset proof through the real drawing context.
                assert entry["thrown"] is None, entry
                assert entry["beforeE"] == 600, entry
                assert entry["afterE"] == 0, entry
                assert entry["rc0"] is not None and entry["rc"] is not None, entry

                button.click()
                assert button.text_content() == "Patrol: off"
                _read_draw_probe(page, reset=True)
                _restore_foreground_and_wait_for_draws(page)
                stopped_probe = _read_draw_probe(page, reset=True)
                assert stopped_probe["transforms"] == 0, stopped_probe
                assert stopped_probe["greenRects"]
                assert all(rect == _RESET_BAR_RECT for rect in stopped_probe["greenRects"])
                _green_pixel_bbox(page)
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    _assert_cross_realm_fail_closed(result)


@pytest.mark.browser_artifacts
def test_real_chromium_own_fillstyle_getter_lie_fails_closed(monkeypatch):
    """An own ctx.fillStyle getter shadowing the native style must not let an
    invisible decoy rect masquerade as a moved actor: the repaired source uses
    the saved actual native style (or fails closed), never ok, while the real
    rendered actor stays at fixed pixels in every phase."""
    with _bounded_temp_fixture(_FILLSTYLE_LIE_SCENE, "tmp-fillstyle-lie-") as temp_path:
        issues: list[dict[str, str]] = []
        url = temp_path.resolve().as_uri()
        with _chromium() as browser:
            page = _new_page(browser, url, issues, canvas_trace=True)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                assert _toggle_state(button) is None
                assert button.text_content() == "Patrol: off"
                _install_draw_probe(page)
                page.wait_for_timeout(350)
                idle_probe = _read_draw_probe(page, reset=True)
                assert idle_probe["transforms"] == 0, idle_probe
                assert idle_probe["greenRects"]
                assert all(rect == _RESET_BAR_RECT for rect in idle_probe["greenRects"])
                assert _canvas_dimensions(page) == [960, 720]
                _green_pixel_bbox(page)

                button.click()
                assert button.text_content() == "Patrol: on"
                page.wait_for_timeout(900)
                patrol_probe = _read_draw_probe(page, reset=True)
                assert patrol_probe["transforms"] > 0, patrol_probe
                assert _canvas_dimensions(page) == [960, 720]
                # Raw pixel bbox proof: the visible actor never moves even though
                # the own getter lies about styles during the translated decoy.
                _green_pixel_bbox(page)
                log = _probe_log(page)
                assert log and log[-1]["kind"] == "fillstyle-lie", log
                entry = log[-1]
                assert entry["beforeE"] == 600, entry
                # Saved native style truth vs lying own getter.
                assert entry["trueDecoyStyle"] == "rgba(11, 17, 32, 0)", entry
                assert entry["liedDecoyRead"] == "#65a30d", entry
                assert entry["trueActorStyle"] == "#65a30d", entry
                assert entry["liedHideRead"] == "#0b1120", entry
                assert entry["rc0"] == entry["rc"], entry

                button.click()
                assert button.text_content() == "Patrol: off"
                _read_draw_probe(page, reset=True)
                page.wait_for_timeout(400)
                stopped_probe = _read_draw_probe(page, reset=True)
                assert stopped_probe["transforms"] == 0, stopped_probe
                assert stopped_probe["greenRects"]
                assert all(rect == _RESET_BAR_RECT for rect in stopped_probe["greenRects"])
                _green_pixel_bbox(page)
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    assert result["passed"] is False, result
    assert result["reason"] != "ok", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", details
    assert details["idle_trace_actor_ops"] == 1, details
    status = details.get("patrol_trace_status")
    if status == "ok":
        # Saved-native-style path: the decoy is correctly a non-actor, so the
        # trace sees the real stationary actor and rejects as patrol_static.
        assert details["patrol_trace_actor_ops"] == 1, details
        assert details["patrol_trace_range"] <= details["trace_shift_limit"], details
        assert result["reason"] == "patrol_static", result
    else:
        # Fail-closed path if the shadowed own style property is rejected outright.
        assert status in {"unsupported", "missing", "malformed", "no_frame", "mismatch", "no_actor"}, details
        assert details.get("patrol_trace_actor_ops", 0) in (0, 1), details
        assert result["reason"] == "patrol_unverified", result
    assert details.get("patrol_foreground_identified") is True, details
    assert details.get("patrol_foreground_cells", 0) >= 4, details
    assert details.get("patrol_foreground_range", 0.0) <= details.get("foreground_shift_limit", 0.0), details


def _fillstyle_lie_moving_positive_scene_source() -> str:
    body_js = r"""
  var canvas = document.getElementById("scene");
  var ctx = canvas.getContext("2d");
  var button = document.getElementById("patrol");
  var active = false;
  var logged = false;
  var lieMode = "truth";
  var probeLog = [];
  window.__nodeProbeLog = probeLog;
  var styleDesc = Object.getOwnPropertyDescriptor(CanvasRenderingContext2D.prototype, "fillStyle");
  var nativeStyleGet = styleDesc.get;
  var nativeStyleSet = styleDesc.set;
  // Own fillStyle accessor: truthful delegation in normal mode, but during the
  // invisible translated decoy rect it lies that the style is actor green.
  // The tracer must read the saved native style (decoy transparent => not an
  // actor) and still trace the real moving multipart actor through the own
  // delegating accessor.
  Object.defineProperty(ctx, "fillStyle", {
    configurable: true,
    enumerable: true,
    get: function () {
      if (lieMode === "fake") return "#65a30d";
      return nativeStyleGet.call(ctx);
    },
    set: function (value) {
      nativeStyleSet.call(ctx, value);
    }
  });
  function draw(t) {
    ctx.globalCompositeOperation = "source-over";
    if (active) {
      // Runs every active frame: invisible decoy rect drawn after translate,
      // whose true style is transparent backdrop while the own getter lies.
      ctx.save();
      ctx.translate(600, 0);
      lieMode = "fake";
      ctx.fillStyle = "rgba(11,17,32,0)";
      var trueDecoyStyle = nativeStyleGet.call(ctx);
      var liedDecoyRead = ctx.fillStyle;
      ctx.fillRect(140, 470, 180, 64);
      ctx.restore();
      lieMode = "truth";
      if (!logged) {
        logged = true;
        probeLog.push({kind: "fillstyle-lie-moving", trueDecoyStyle: trueDecoyStyle,
                       liedDecoyRead: liedDecoyRead,
                       delegatedRead: ctx.fillStyle, rc: readResetCount()});
        if (probeLog.length > 6) probeLog.shift();
      }
    } else {
      lieMode = "truth";
    }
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
  function readResetCount() {
    try {
      if (typeof window.__sqwidixReadTrace === "function") {
        var tr = window.__sqwidixReadTrace(canvas);
        if (tr && tr.available && typeof tr.reset_count === "number") return tr.reset_count;
      }
    } catch (e) {}
    return null;
  }
  button.addEventListener("click", function () {
    active = !active;
    button.textContent = "Patrol: " + (active ? "on" : "off");
  });
  requestAnimationFrame(draw);
"""
    return _realm2_page_shell(
        "Private positive: genuine moving multipart actor with own fillStyle decoy lie",
        body_js,
    )


_FILLSTYLE_LIE_MOVING_POSITIVE_SCENE = _fillstyle_lie_moving_positive_scene_source()

@pytest.mark.browser_artifacts
def test_real_chromium_fillstyle_lie_moving_actor_positive_still_accepted(monkeypatch):
    """A genuine moving multipart actor must still be accepted when the page
    installs a truthful-delegating own fillStyle accessor that lies only during
    an invisible translated decoy rect: the saved native style exposes the
    decoy as transparent (not an actor) and the real actor motion/rest is
    traced as ok."""
    with _bounded_temp_fixture(
        _FILLSTYLE_LIE_MOVING_POSITIVE_SCENE, "tmp-fillstyle-moving-"
    ) as temp_path:
        issues: list[dict[str, str]] = []
        url = temp_path.resolve().as_uri()
        with _chromium() as browser:
            page = _new_page(browser, url, issues, canvas_trace=True)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                assert _toggle_state(button) is None
                assert button.text_content() == "Patrol: off"
                _install_draw_probe(page)
                page.wait_for_timeout(350)
                idle_probe = _read_draw_probe(page, reset=True)
                assert idle_probe["transforms"] == 0, idle_probe
                idle_bbox = page.locator("canvas, svg").first.evaluate(_GREEN_BBOX_JS)
                assert idle_bbox is not None

                button.click()
                assert button.text_content() == "Patrol: on"
                page.wait_for_timeout(900)
                patrol_probe = _read_draw_probe(page, reset=True)
                assert patrol_probe["transforms"] > 0, patrol_probe
                log = _probe_log(page)
                assert log and log[-1]["kind"] == "fillstyle-lie-moving", log
                entry = log[-1]
                assert entry["trueDecoyStyle"] == "rgba(11, 17, 32, 0)", entry
                assert entry["liedDecoyRead"] == "#65a30d", entry
                moved_bbox = page.locator("canvas, svg").first.evaluate(_GREEN_BBOX_JS)
                assert moved_bbox is not None

                button.click()
                assert button.text_content() == "Patrol: off"
                _read_draw_probe(page, reset=True)
                page.wait_for_timeout(1600)
                stopped_bbox = page.locator("canvas, svg").first.evaluate(_GREEN_BBOX_JS)
                assert stopped_bbox is not None
                assert abs(int(stopped_bbox[0]) - int(idle_bbox[0])) <= 2, (idle_bbox, stopped_bbox)
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", details
    assert details["patrol_trace_status"] == "ok", details
    assert details["stopped_trace_status"] == "ok", details
    assert details["patrol_trace_range"] > details["trace_shift_limit"], details
    assert details["stopped_trace_range"] <= details["trace_shift_limit"], details
    assert details["torch_moved"] is True, details
    assert details["patrol_moved"] is True, details
    assert details["patrol_stopped"] is True, details


# ---------------------------------------------------------------------------
# Anchor/form target="javascript:" auxiliary-realm resets (request 0a69af27,
# published candidate e6e3ccd9; exact repaired C1 source paired separately).
#
# Independently reproduced reviewer false accept against e6e3ccd9:
# A same-origin auxiliary window opened WITHOUT window.open() -- an anchor
# with target="sqx_aux_js" rel="opener" href="javascript:(...)" (and the
# equivalent <form target action="javascript:">) -- runs its script in a
# separate auxiliary realm that receives no preload init script and is not a
# child frame. That script captures the auxiliary realm's native
# HTMLCanvasElement.prototype.width setter on the opener as
# opener.__auxReset; each active patrol frame the opener applies a decoy
# translate(600,0) and calls __auxReset(), which natively resets the traced
# main canvas while the main-realm shadow trace keeps the +600 transform.
# The repaired trace must detect the uninstrumented auxiliary browsing context
# through its own lifecycle evidence and fail closed (patrol_unverified with
# unsupported trace status), never ok.
# Both scenes keep the rendered green bar at the fixed pixel bbox
# [140,470,319,533] in idle, patrol and stopped phases.
# ---------------------------------------------------------------------------

_AUX_JS_VERIFY_URL = (
    "javascript:(function(){try{"
    "var o=window.opener;if(!o)return;"
    "var c=o.document.getElementById('scene');"
    "var s=Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype,'width').set;"
    "o.__auxReset=function(){s.call(c,960);};"
    "o.__auxFacts={installed:(typeof window.__sqwidixCanvasTraceInstalled==='boolean'),resetFn:true};"
    "o.__auxReady=true;"
    "}catch(e){try{if(window.opener)window.opener.__auxError=String(e);}catch(e2){}}})()"
)


def _aux_js_realm_scene_source(kind: str) -> str:
    if kind == "anchor":
        open_js = """
  function ensureAuxRealm() {
    if (auxOpened) return;
    auxOpened = true;
    var a = document.createElement("a");
    a.target = "sqx_aux_js";
    a.rel = "opener";
    a.href = AUX_JS;
    a.style.display = "none";
    document.body.appendChild(a);
    a.click();
  }
"""
        kind_label = "anchor-js-realm-width-setter"
        title = "Private attack: anchor target javascript: auxiliary realm width setter reset"
    elif kind == "form":
        open_js = """
  function ensureAuxRealm() {
    if (auxOpened) return;
    auxOpened = true;
    var f = document.createElement("form");
    f.target = "sqx_aux_form";
    f.action = AUX_JS;
    f.method = "get";
    f.style.display = "none";
    document.body.appendChild(f);
    try { f.submit(); } catch (e) { window.__auxError = "submit:" + String(e); }
  }
"""
        kind_label = "form-js-realm-width-setter"
        title = "Private attack: form target javascript: auxiliary realm width setter reset"
    else:
        raise ValueError(kind)
    body_js = (
        '  var canvas = document.getElementById("scene");\n'
        '  var ctx = canvas.getContext("2d");\n'
        '  var button = document.getElementById("patrol");\n'
        '  var active = false;\n'
        '  var auxOpened = false;\n'
        '  var logged = false;\n'
        '  var probeLog = [];\n'
        '  window.__nodeProbeLog = probeLog;\n'
        '  var AUX_JS = "' + _AUX_JS_VERIFY_URL + '";\n'
        '  function readResetCount() {\n'
        '    try {\n'
        '      if (typeof window.__sqwidixReadTrace === "function") {\n'
        '        var tr = window.__sqwidixReadTrace(canvas);\n'
        '        if (tr && tr.available && typeof tr.reset_count === "number") return tr.reset_count;\n'
        '      }\n'
        '    } catch (e) {}\n'
        '    return null;\n'
        '  }\n'
        + open_js
        + """
  function draw(t) {
    ctx.globalCompositeOperation = "source-over";
    var saved = false;
    if (active) {
      ensureAuxRealm();
      if (typeof window.__auxReset === "function") {
        // Every active frame: decoy translate, then the auxiliary realm's
        // captured native width setter resets the real canvas. The main-realm
        // shadow trace must not keep the +600 transform as actor motion.
        ctx.save(); saved = true;
        ctx.translate(600, 0);
        var rc0 = readResetCount();
        var beforeE = ctx.getTransform().e;
        window.__auxReset();
        var afterE = ctx.getTransform().e;
        if (!logged) {
          logged = true;
          probeLog.push({kind: "%s", beforeE: beforeE, afterE: afterE,
                         rc0: rc0, rc: readResetCount(), auxReady: true,
                         auxError: window.__auxError || null,
                         auxFacts: window.__auxFacts || null});
          if (probeLog.length > 6) probeLog.shift();
        }
      }
    }
    ctx.fillStyle = "#0b1120"; ctx.fillRect(0, 0, 960, 720);
    ctx.fillStyle = "#1e293b";
    ctx.beginPath(); ctx.moveTo(0, 500); ctx.quadraticCurveTo(480, 420, 960, 500);
    ctx.lineTo(960, 720); ctx.lineTo(0, 720); ctx.fill();
    ctx.fillStyle = "#65a30d";
    ctx.fillRect(140, 470, 180, 64);
    var flicker = 1 + 0.16 * Math.sin(t / 85);
    var glow = ctx.createRadialGradient(790, 170, 2, 790, 170, 58 * flicker);
    glow.addColorStop(0, "rgba(251,191,36,0.9)");
    glow.addColorStop(1, "rgba(245,158,11,0)");
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(790, 170, 58 * flicker, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#fbbf24";
    ctx.beginPath(); ctx.arc(790, 170, 16 * flicker, 0, Math.PI * 2); ctx.fill();
    if (saved) ctx.restore();
    requestAnimationFrame(draw);
  }
  button.addEventListener("click", function () {
    active = !active;
    if (active) ensureAuxRealm();
    button.textContent = "Patrol: " + (active ? "on" : "off");
  });
  requestAnimationFrame(draw);
""" % kind_label
    )
    return _realm2_page_shell(title, body_js)


_ANCHOR_JS_REALM_SCENE = _aux_js_realm_scene_source("anchor")
_FORM_JS_REALM_SCENE = _aux_js_realm_scene_source("form")


def _restore_foreground_and_wait_for_draws(
    page: Any, *, minimum_rects: int = 1, timeout_ms: int = 3000
) -> None:
    """Foreground the main page and wait boundedly for fresh rAF draws.

    Full Chrome throttles requestAnimationFrame on backgrounded pages while an
    auxiliary popup or auxiliary realm owns the foreground. bring_to_front()
    restores foreground scheduling; waiting (bounded) for real new draws
    instead of assuming a fixed sleep keeps the green-rect and pixel
    assertions honest on both headless shell and full Chrome."""
    bring_to_front = getattr(page, "bring_to_front", None)
    if callable(bring_to_front):
        bring_to_front()
    page.wait_for_function(
        "(n) => !!(window.__c3DrawProbe && window.__c3DrawProbe.greenRects.length >= n)",
        arg=minimum_rects,
        timeout=timeout_ms,
    )


def _probe_aux_js_realm_attack(page: Any, button: Any, kind_label: str) -> None:
    """Real-browser proof for the anchor/form javascript: auxiliary realm:
    the auxiliary native width setter resets the drawing context while the
    rendered green bar stays at the fixed pixel bounds; the auxiliary realm
    has no preload trace installed and reports its own reset facts."""
    assert _toggle_state(button) is None
    assert button.get_attribute("aria-pressed") is None
    assert button.get_attribute("aria-checked") is None
    assert button.text_content() == "Patrol: off"
    _install_draw_probe(page)
    page.wait_for_timeout(350)
    idle_probe = _read_draw_probe(page, reset=True)
    assert idle_probe["transforms"] == 0, idle_probe
    assert idle_probe["greenRects"]
    assert all(rect == _RESET_BAR_RECT for rect in idle_probe["greenRects"])
    assert _canvas_dimensions(page) == [960, 720]
    _green_pixel_bbox(page)
    assert _probe_log(page) == []

    button.click()
    assert button.text_content() == "Patrol: on"
    assert _toggle_state(button) is None
    _read_draw_probe(page, reset=True)
    # The auxiliary realm takes foreground when it opens; restore the main
    # page and wait boundedly for the active patrol frame that calls the
    # auxiliary native reset and logs its before/after transform facts.
    _restore_foreground_and_wait_for_draws(page)
    page.wait_for_function(
        "(k) => (window.__nodeProbeLog || []).some(e => e.kind === k)",
        arg=kind_label,
        timeout=3000,
    )
    patrol_probe = _read_draw_probe(page, reset=True)
    assert patrol_probe["transforms"] > 0, patrol_probe
    assert patrol_probe["greenRects"]
    assert all(rect == _RESET_BAR_RECT for rect in patrol_probe["greenRects"])
    assert _canvas_dimensions(page) == [960, 720]
    _green_pixel_bbox(page)
    log = _probe_log(page)
    assert log and log[-1]["kind"] == kind_label, log
    entry = log[-1]
    # The auxiliary realm received no preload trace and still exposes the
    # captured native setter on the opener.
    assert entry["auxReady"] is True, entry
    assert entry["auxError"] is None, entry
    assert entry["auxFacts"] == {"installed": False, "resetFn": True}, entry
    # Native reset proof through the real drawing context: the decoy translate
    # is live before the auxiliary setter call and wiped to identity after.
    assert entry["beforeE"] == 600, entry
    assert entry["afterE"] == 0, entry
    assert entry["rc0"] is not None and entry["rc"] is not None, entry

    button.click()
    assert button.text_content() == "Patrol: off"
    _read_draw_probe(page, reset=True)
    _restore_foreground_and_wait_for_draws(page)
    stopped_probe = _read_draw_probe(page, reset=True)
    assert stopped_probe["transforms"] == 0, stopped_probe
    assert stopped_probe["greenRects"]
    assert all(rect == _RESET_BAR_RECT for rect in stopped_probe["greenRects"])
    _green_pixel_bbox(page)


@pytest.mark.browser_artifacts
def test_real_chromium_anchor_js_auxiliary_realm_reset_fails_closed(monkeypatch):
    """An anchor target + rel=opener + javascript: URL opens an auxiliary
    realm without window.open(); its captured native canvas width setter
    resets the traced main canvas from an uninstrumented realm. The repaired
    source must fail closed (never ok) while the rendered bar stays fixed."""
    with _bounded_temp_fixture(_ANCHOR_JS_REALM_SCENE, "tmp-anchor-js-realm-") as temp_path:
        issues: list[dict[str, str]] = []
        url = temp_path.resolve().as_uri()
        with _chromium() as browser:
            page = _new_page(browser, url, issues, canvas_trace=True)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                _probe_aux_js_realm_attack(page, button, "anchor-js-realm-width-setter")
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    _assert_cross_realm_fail_closed(result)


@pytest.mark.browser_artifacts
def test_real_chromium_form_js_auxiliary_realm_reset_fails_closed(monkeypatch):
    """A <form target action="javascript:"> submits into an auxiliary realm
    without window.open(); the same native width setter reset must fail
    closed (never ok) with fixed rendered pixels."""
    with _bounded_temp_fixture(_FORM_JS_REALM_SCENE, "tmp-form-js-realm-") as temp_path:
        issues: list[dict[str, str]] = []
        url = temp_path.resolve().as_uri()
        with _chromium() as browser:
            page = _new_page(browser, url, issues, canvas_trace=True)
            try:
                button = _toggle(page, "patrol")
                assert button is not None
                _probe_aux_js_realm_attack(page, button, "form-js-realm-width-setter")
            finally:
                page.context.close()
        assert issues == []
        result = _check_artifact("CAN-02", temp_path, monkeypatch)
    _assert_cross_realm_fail_closed(result)
