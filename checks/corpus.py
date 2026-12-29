"""Reproducible CAN corpus checks.

This module turns the manual v0.1.1 SVG, Chromium torch/patrol and clock checks
into one runner that can be used by the benchmark journal and by pytest.

CLI examples::

    python3 -I -B checks/corpus.py manifest
    python3 -I -B checks/corpus.py artifact --scenario CAN-01 --path pelican.svg --json
    python3 -I -B checks/corpus.py report --case DIR --scenario CAN-01 --json
    python3 -I -B checks/corpus.py summary --root OUT_ROOT [--json]

The report keeps four results separate on purpose: the CLI outcome, the
artifact check, the stop reason and the measured/unknown spend.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = Path(__file__).with_name("corpus") / "can-corpus.json"
FIXTURES = Path(__file__).with_name("fixtures") / "corpus"

SVG_NS = "http://www.w3.org/2000/svg"
_SCENARIO_ALIASES = {"CAN-01": "CAN-01", "CAN-02": "CAN-02", "CAN-03": "CAN-03", "EDIT-01": "EDIT-01"}
# V131-P2: after patrol is toggled off, an ogre may ease back to its post before
# resting; the "stopped" verdict samples the resting state, not the walk back.
PATROL_SETTLE_MS = 1500
# A wider 4-frame window (900 ms span) avoids reading a patrol reversal between
# consecutive samples as a static canvas.
CANVAS_SAMPLE_MS = 300
# Canvas actors are green-dominant in the first-party ogre scenes (#65a30d,
# #3f6212, #365314) while torchlight is warm (#fbbf24, #fde68a) and the
# backdrop is dark blue/gray. Original-pixel structure also keeps actor cells
# under warm overlay: green stays near 150 above blue, while warm-lit backdrop
# follows the warm ramp (red-green gap exceeds green-blue separation) and
# pure warm torch is rejected by the red-green gap. When no structure can be
# identified, the check fails closed.
CANVAS_FOREGROUND_MIN_CELLS = 4
CANVAS_FOREGROUND_MIN_SHIFT = 1.0
CANVAS_ACTOR_MIN_GREEN = 120
CANVAS_ACTOR_LIT_MIN_GREEN_BLUE = 140
CANVAS_ACTOR_LIT_MIN_GREEN_RED = -50
# Template registration accepts occlusion from warm lighting only while the
# observed silhouette remains matched and localized; ambiguous evidence fails
# closed as patrol_unverified instead of counting lighting as motion.
CANVAS_FOREGROUND_MATCH_RATIO = 0.5
CANVAS_FOREGROUND_TEMPLATE_RATIO = 0.5
CANVAS_FOREGROUND_MAX_CELLS = 512
# Supported first-party Canvas2D draw evidence: exact first-party green actor
# palette styles are traced as drawn geometry, independent of later warm or
# dark illumination. Unsupported APIs/styles or ambiguous traces fail closed.
CANVAS_ACTOR_RGB = frozenset({
    (101, 163, 13),  # #65a30d head/actor green
    (63, 98, 18),    # #3f6212 body/tower green
    (54, 83, 20),    # #365314 horns green
    (26, 46, 5),     # #1a2e05 mouth/outline green
})
CANVAS_TRACE_MIN_SHIFT = 1.0
CANVAS_TRACE_CELL_PX = 20.0


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_manifest() -> dict[str, Any]:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def scenario_for(value: str) -> str:
    key = value.strip().upper()
    if key in _SCENARIO_ALIASES:
        return key
    for scenario, row in load_manifest()["scenarios"].items():
        if value.strip() in {scenario, row["asset"]}:
            return scenario
    raise ValueError(f"unknown scenario: {value!r}")


def _result(passed: bool, reason: str, **details: Any) -> dict[str, Any]:
    return {"passed": bool(passed), "reason": reason, "details": details}


def _resolve(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def check_svg(path: str | Path) -> dict[str, Any]:
    """Parse the SVG as XML and rasterize it with rsvg-convert."""
    from xml.etree import ElementTree as ET

    target = _resolve(path)
    if not target.is_file():
        return _result(False, "missing_artifact", path=str(target))
    try:
        root = ET.parse(target).getroot()
    except (ET.ParseError, OSError) as exc:
        return _result(False, "xml_error", path=str(target), error=str(exc))
    if root.tag != f"{{{SVG_NS}}}svg":
        return _result(False, "wrong_root", path=str(target), root=root.tag)

    renderer = shutil.which("rsvg-convert")
    if renderer is None:
        return _result(False, "rsvg_unavailable", path=str(target))
    with tempfile.TemporaryDirectory(prefix="sqwidix-svg-") as tmp:
        png = Path(tmp) / "render.png"
        proc = subprocess.run(
            [renderer, str(target), "-o", str(png)],
            capture_output=True, text=True, timeout=60, check=False,
        )
        if proc.returncode != 0 or not png.is_file():
            return _result(
                False, "rsvg_failed", path=str(target), exit_code=proc.returncode,
                stderr=(proc.stderr or "").strip()[:500],
            )
        data = png.read_bytes()
        if not data.startswith(b"\x89PNG") or len(data) < 100:
            return _result(False, "rsvg_failed", path=str(target), error="renderer returned no PNG")
        width = int.from_bytes(data[16:20], "big")
        height = int.from_bytes(data[20:24], "big")
        if width < 1 or height < 1:
            return _result(False, "rsvg_failed", path=str(target), error="empty raster")
        return _result(True, "ok", path=str(target), width=width, height=height, bytes=len(data))


def _playwright() -> Any:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError:
        return None
    return sync_playwright


_NUMERAL_SCRIPT = """
(() => {
  window.__clockNumerals = new Set();
  for (const name of ["fillText", "strokeText"]) {
    const original = CanvasRenderingContext2D.prototype[name];
    if (!original) continue;
    CanvasRenderingContext2D.prototype[name] = function (text, ...rest) {
      try { window.__clockNumerals.add(String(text)); } catch (_) {}
      return original.call(this, text, ...rest);
    };
  }
})();
"""

_OGRE_POSITION_JS = r"""(el) => {
  let x = null, y = null;
  const attr = el.getAttribute('transform') || '';
  const byAttr = attr.match(/translate\(\s*(-?[\d.]+)(?:[\s,]+(-?[\d.]+))?/);
  if (byAttr) { x = parseFloat(byAttr[1]); y = byAttr[2] !== undefined ? parseFloat(byAttr[2]) : 0; }
  if (x === null) {
    const cs = getComputedStyle(el).transform;
    if (cs && cs !== 'none') {
      const m = cs.match(/matrix\(([^)]+)\)/);
      if (m) { const parts = m[1].split(','); x = parseFloat(parts[4]); y = parseFloat(parts[5]); }
    }
  }
  if (x === null) { const r = el.getBoundingClientRect(); x = r.x + r.width / 2; y = r.y + r.height / 2; }
  return x.toFixed(2) + ',' + y.toFixed(2);
}"""

_TORCH_SIGNATURE_JS = r"""(el) => {
  const cs = getComputedStyle(el);
  let anims = '';
  try {
    anims = el.getAnimations().map((a) => [String(a.animationName || a.transitionProperty || ''),
                                           String(a.currentTime)].join(':')).join(';');
  } catch (_) {}
  return [cs.transform, cs.opacity, cs.filter, el.getAttribute('d') || '',
          el.getAttribute('r') || '', el.getAttribute('ry') || '', el.getAttribute('rx') || '',
          anims].join('|');
}"""

_CANVAS_DOWNSAMPLE_JS = r"""(el) => {
  const w = 48, h = 36;
  const c = document.createElement('canvas'); c.width = w; c.height = h;
  c.__sqwidixUntraced = true;
  const ctx = c.getContext('2d');
  ctx.drawImage(el, 0, 0, w, h);
  const data = ctx.getImageData(0, 0, w, h).data;
  const out = [];
  for (let i = 0; i < data.length; i += 4) out.push(data[i], data[i + 1], data[i + 2]);
  return out;
}"""


_CANVAS_TRACE_SCRIPT = r"""
(() => {
  if (window.__sqwidixCanvasTraceInstalled) return;
  window.__sqwidixCanvasTraceInstalled = true;
  const MAX_OPS = 128;
  const MAX_POINTS = 512;
  const MAX_STACK = 64;
  const MAX_ABS = 1e6;
  const ACTOR_RGB = new Set(["101,163,13", "63,98,18", "54,83,20", "26,46,5"]);
  const nativeApply = Reflect.apply;
  const NativeString = String;
  const nativeTrim = String.prototype.trim;
  const nativeToLowerCase = String.prototype.toLowerCase;
  const nativeSlice = Array.prototype.slice;
  function toLowerPrimitive(text) {
    // PRE_C1_IMMUTABLE_LOWERCASE: captured original lowercase so page poisoning
    // of String.prototype.toLowerCase cannot divert size-name classification.
    return nativeApply(nativeToLowerCase, text, []);
  }
  function trimPrimitive(text) {
    return nativeApply(nativeTrim, text, []);
  }
  function toArrayFrom(raw) {
    return nativeApply(nativeSlice, raw, []);
  }

  // PRE_C1_NESTED_REALM / PRE_C1_POPUP_REALM: same-origin iframe and
  // auxiliary popup realms are either separately traced or explicitly
  // unsupported. Child realm init marks the top realm; window.open is wrapped
  // before page JS so a raw auxiliary window can never be treated as fully
  // instrumented. Nested reads fail closed instead of accepting stale shadows.
  let nestedRealmSeen = false;
  try {
    Object.defineProperty(window, "__sqwidixMarkNestedRealm", {
      value: function() { nestedRealmSeen = true; },
      writable: false, configurable: false, enumerable: false,
    });
  } catch (e) {}
  try {
    if (window !== window.top) {
      nestedRealmSeen = true;
      if (window.top && typeof window.top.__sqwidixMarkNestedRealm === "function") {
        window.top.__sqwidixMarkNestedRealm();
      }
    }
  } catch (e) {}
  try {
    if (window.opener) {
      nestedRealmSeen = true;
      if (window.top && window.top !== window && typeof window.top.__sqwidixMarkNestedRealm === "function") {
        window.top.__sqwidixMarkNestedRealm();
      }
    }
  } catch (e) {}
  try {
    const origWindowOpen = window.open;
    if (typeof origWindowOpen === "function") {
      const wrappedWindowOpen = function() {
        const receiver = (this === undefined || this === null) ? window : this;
        const opened = nativeApply(origWindowOpen, receiver, toArrayFrom(arguments));
        if (opened !== null && (typeof opened === "object" || typeof opened === "function")) {
          nestedRealmSeen = true;
        }
        return opened;
      };
      try {
        Object.defineProperty(window, "open", {
          value: wrappedWindowOpen, writable: true, configurable: true, enumerable: true,
        });
      } catch (e) { window.open = wrappedWindowOpen; }
    }
  } catch (e) {}
  function nestedRealmDetected() {
    if (nestedRealmSeen) return true;
    try {
      if (window !== window.top) return true;
      if (window.opener) return true;
      if (window.frames && window.frames.length > 0) return true;
    } catch (e) { return true; }
    return false;
  }

  function parseColor(raw) {
    if (typeof raw !== "string") return null;
    let s = toLowerPrimitive(trimPrimitive(raw));
    if (/^#[0-9a-f]{6}$/.test(s)) {
      return [parseInt(s.slice(1,3),16), parseInt(s.slice(3,5),16), parseInt(s.slice(5,7),16), 1];
    }
    if (/^#[0-9a-f]{3}$/.test(s)) {
      return [parseInt(s[1]+s[1],16), parseInt(s[3]+s[3],16), parseInt(s[5]+s[5],16), 1];
    }
    let m = s.match(/^rgba?\(\s*([0-9.]+)\s*,\s*([0-9.]+)\s*,\s*([0-9.]+)(?:\s*,\s*([0-9.]+))?\s*\)$/);
    if (m) {
      const vals = [Number(m[1]), Number(m[2]), Number(m[3])];
      if (vals.some(v => !Number.isFinite(v) || v < 0 || v > 255)) return null;
      const a = m[4] === undefined ? 1 : Number(m[4]);
      if (!Number.isFinite(a) || a < 0 || a > 1) return null;
      return [vals[0], vals[1], vals[2], a];
    }
    if (s === "transparent") return [0,0,0,0];
    return null;
  }
  function rgbKey(c) { return c ? `${c[0]},${c[1]},${c[2]}` : ""; }
  function isActorStop(colors) {
    return colors.some(c => c && c[3] > 0 && ACTOR_RGB.has(rgbKey(c)));
  }
  function finite(x) { return typeof x === "number" && Number.isFinite(x) && Math.abs(x) <= MAX_ABS; }
  function matrixIdentity() { return {a:1,b:0,c:0,d:1,e:0,f:0}; }
  function copyMatrix(m) { return {a:m.a,b:m.b,c:m.c,d:m.d,e:m.e,f:m.f}; }
  function apply(m, x, y) { return [m.a*x + m.c*y + m.e, m.b*x + m.d*y + m.f]; }
  function mult(m, n) {
    return {
      a: m.a*n.a + m.c*n.b,
      b: m.b*n.a + m.d*n.b,
      c: m.a*n.c + m.c*n.d,
      d: m.b*n.c + m.d*n.d,
      e: m.a*n.e + m.c*n.f + m.e,
      f: m.b*n.e + m.d*n.f + m.f,
    };
  }
  function matrixValid(m) {
    for (const k of ["a","b","c","d","e","f"]) if (!finite(m[k])) return false;
    return true;
  }

  const activeFrames = [];
  let frameSeq = 0;
  function beginFrame() {
    activeFrames.push({ id: ++frameSeq, contexts: new Map(), malformed: false });
  }
  function endFrame() {
    const top = activeFrames.pop();
    if (!top) return;
    for (const [ctx, frame] of top.contexts) {
      const st = getState(ctx);
      if (!st) continue;
      if (frame.ops.length || frame.drawCount) {
        st.lastFrame = frame;
        st.framesCompleted += 1;
      }
      if (top.malformed) st.malformed = true;
    }
  }
  function currentFrameFor(st) {
    if (!activeFrames.length) { st.unsupported.add("outside_raf_draw"); return null; }
    const top = activeFrames[activeFrames.length - 1];
    let frame = top.contexts.get(st.ctx);
    if (!frame) {
      frame = { id: top.id, ops: [], drawCount: 0, unsupported: [] };
      top.contexts.set(st.ctx, frame);
    }
    return frame;
  }
  function markUnsupported(st, code, frame) {
    st.unsupported.add(NativeString(code));
    if (frame) frame.unsupported.push(NativeString(code));
  }

  let instrumentationIncomplete = false;
  const attributeOwners = new WeakMap();
  const canvasTraceStates = new WeakMap();
  const contextTraceStates = new WeakMap();

  function objectKey(value) {
    return value !== null && (typeof value === "object" || typeof value === "function");
  }
  function makeState(canvas, ctx) {
    const st = {
      canvas, ctx, matrix: matrixIdentity(), stack: [],
      pathLocal: [], pathWorld: [], subpathStart: null, lastLocal: null, lastWorld: null,
      unsupported: new Set(), malformed: false, lastFrame: null, framesCompleted: 0,
      resetCount: 0,
    };
    return st;
  }
  function getState(ctx) {
    if (!objectKey(ctx)) return null;
    return contextTraceStates.get(ctx) || null;
  }
  function canvasState(canvas) {
    if (!objectKey(canvas)) return null;
    return canvasTraceStates.get(canvas) || null;
  }

  function savedGetter(proto, prop) {
    let desc = null;
    try { desc = Object.getOwnPropertyDescriptor(proto, prop); } catch (e) { desc = null; }
    if (desc && typeof desc.get === "function") return desc.get;
    instrumentationIncomplete = true;
    return null;
  }
  const nativeCanvasWidthGetter = savedGetter(HTMLCanvasElement.prototype, "width");
  // PRE_C1_SAVED_ATTRIBUTES_GETTER: associate NamedNodeMap through the saved
  // native Element.prototype attributes getter, never through shadowable own
  // properties; failed brand/proof marks instrumentation incomplete.
  const nativeAttributesGetter = savedGetter(Element.prototype, "attributes");
  const nativeHasAttribute = Element.prototype.hasAttribute;
  const nativeHasAttributeNS = Element.prototype.hasAttributeNS;
  const nativeGetAttributeNodeNS = Element.prototype.getAttributeNodeNS;
  const nativeMapItem = NamedNodeMap.prototype.item;
  const nativeGetNamedItem = NamedNodeMap.prototype.getNamedItem;
  const nativeGetNamedItemNS = NamedNodeMap.prototype.getNamedItemNS;
  if (typeof nativeHasAttribute !== "function" || typeof nativeHasAttributeNS !== "function"
      || typeof nativeGetAttributeNodeNS !== "function"
      || typeof nativeMapItem !== "function" || typeof nativeGetNamedItem !== "function"
      || typeof nativeGetNamedItemNS !== "function") {
    instrumentationIncomplete = true;
  }
  const nativeAttrLocalNameGetter = savedGetter(Attr.prototype, "localName");
  const nativeAttrOwnerGetter = savedGetter(Attr.prototype, "ownerElement");
  const nativeAttrNamespaceGetter = savedGetter(Attr.prototype, "namespaceURI");
  const nativeNodeTypeGetter = savedGetter(Node.prototype, "nodeType");
  // PRE_C1_NATIVE_STYLE_GETTERS: capture native context state accessors before
  // page JS. Own/shadowed style or compositing getters on a context instance
  // must never be trusted for motion evidence; missing descriptors fail closed.
  const nativeContextProto = (typeof CanvasRenderingContext2D !== "undefined") ? CanvasRenderingContext2D.prototype : null;
  function savedContextGetter(prop) {
    if (!nativeContextProto) { instrumentationIncomplete = true; return null; }
    return savedGetter(nativeContextProto, prop);
  }
  const nativeFillStyleGetter = savedContextGetter("fillStyle");
  const nativeStrokeStyleGetter = savedContextGetter("strokeStyle");
  const nativeCompositeGetter = savedContextGetter("globalCompositeOperation");
  const nativeGlobalAlphaGetter = savedContextGetter("globalAlpha");
  const nativeFilterGetter = savedContextGetter("filter");
  const nativeShadowBlurGetter = savedContextGetter("shadowBlur");
  const nativeShadowOffsetXGetter = savedContextGetter("shadowOffsetX");
  const nativeShadowOffsetYGetter = savedContextGetter("shadowOffsetY");
  const nativeLineWidthGetter = savedContextGetter("lineWidth");
  const nativeLineCapGetter = savedContextGetter("lineCap");
  const nativeLineJoinGetter = savedContextGetter("lineJoin");
  const nativeGetLineDash = (nativeContextProto && typeof nativeContextProto.getLineDash === "function")
    ? nativeContextProto.getLineDash : null;
  if (typeof nativeGetLineDash !== "function") instrumentationIncomplete = true;

  // Install trace state in getContext.
  // PRE_C1_GETCONTEXT_ONCE: brand-check first, convert the required type
  // argument once into a primitive DOMString, and pass that primitive to the
  // original native getContext without any post-native reclassification.
  const origGetContext = HTMLCanvasElement.prototype.getContext;
  HTMLCanvasElement.prototype.getContext = function(type) {
    const rawArgs = toArrayFrom(arguments);
    let receiverOk = false;
    if (nativeCanvasWidthGetter) {
      try { nativeApply(nativeCanvasWidthGetter, this, []); receiverOk = true; } catch (e) { receiverOk = false; }
    }
    if (!receiverOk) return nativeApply(origGetContext, this, rawArgs);
    if (rawArgs.length < 1) return nativeApply(origGetContext, this, rawArgs);
    const rawType = rawArgs[0];
    if (typeof rawType === "symbol") return nativeApply(origGetContext, this, rawArgs);
    const primitiveType = NativeString(rawType);
    rawArgs[0] = primitiveType;
    const ctx = nativeApply(origGetContext, this, rawArgs);
    if (ctx && primitiveType === "2d" && !this.__sqwidixUntraced) {
      let mapOk = false;
      if (nativeAttributesGetter) {
        try {
          const attrsMap = nativeApply(nativeAttributesGetter, this, []);
          if (attrsMap && isNamedNodeMapReceiver(attrsMap)) {
            attributeOwners.set(attrsMap, this);
            mapOk = true;
          }
        } catch (e) { mapOk = false; }
      }
      if (!mapOk) instrumentationIncomplete = true;
      if (!contextTraceStates.get(ctx)) {
        const st = makeState(this, ctx);
        contextTraceStates.set(ctx, st);
        canvasTraceStates.set(this, st);
      }
    }
    return ctx;
  };

  // Native Canvas2D state reset semantics: assigning width/height (including
  // canvas.width = canvas.width), setting/removing width/height attributes via
  // any native DOM alias (Element/NamedNodeMap/Attr value/nodeValue/textContent)
  // resets the native context state. Mirror that reset into the shadow state
  // and record explicit unsupported evidence; frozen shadow geometry must not
  // silently survive a native reset as if it were measured actor movement.
  function markCanvasStateReset(canvas, source) {
    const st = canvasState(canvas);
    if (!st) return;
    st.matrix = matrixIdentity();
    st.stack = [];
    st.pathLocal = [];
    st.pathWorld = [];
    st.subpathStart = null;
    st.lastLocal = null;
    st.lastWorld = null;
    st.resetCount = (st.resetCount || 0) + 1;
    markUnsupported(st, "canvas_state_reset");
  }
  function isHTMLSizeAttribute(name) {
    // Non-namespace attribute methods on HTML elements match names ASCII
    // case-insensitively; callers pass a primitive normalized DOMString and
    // fold through the captured original lowercase function.
    const text = toLowerPrimitive(name);
    return text === "width" || text === "height";
  }
  function isExactSizeLocalName(name) {
    // Namespace-aware methods and saved native Attr.localName values are
    // case-sensitive; only an HTML width/height attribute resets the canvas.
    return name === "width" || name === "height";
  }
  function isNullNamespace(namespace) {
    return namespace === null || namespace === undefined || namespace === "";
  }
  function readAttrIdentity(node) {
    if (!nativeAttrLocalNameGetter || !nativeAttrOwnerGetter || !nativeAttrNamespaceGetter) {
      instrumentationIncomplete = true;
      return { kind: "unavailable" };
    }
    let localName;
    let ownerElement;
    let namespaceURI;
    try {
      localName = nativeApply(nativeAttrLocalNameGetter, node, []);
      ownerElement = nativeApply(nativeAttrOwnerGetter, node, []);
      namespaceURI = nativeApply(nativeAttrNamespaceGetter, node, []);
    } catch (e) {
      let nodeType = null;
      if (nativeNodeTypeGetter) {
        try { nodeType = nativeApply(nativeNodeTypeGetter, node, []); } catch (e2) { nodeType = null; }
      }
      if (nodeType === 2) {
        instrumentationIncomplete = true;
        return { kind: "unavailable" };
      }
      return { kind: "not_attr" };
    }
    if (typeof localName !== "string") {
      instrumentationIncomplete = true;
      return { kind: "unavailable" };
    }
    if (namespaceURI !== null && namespaceURI !== undefined && typeof namespaceURI !== "string") {
      instrumentationIncomplete = true;
      return { kind: "unavailable" };
    }
    return {
      kind: "attr",
      localName: localName,
      ownerElement: ownerElement || null,
      namespaceURI: namespaceURI === undefined ? null : namespaceURI,
    };
  }
  function markCanvasSizeIdentity(canvas, localName, namespaceURI, source) {
    if (!canvasState(canvas)) return;
    if (!isNullNamespace(namespaceURI)) return;
    if (typeof localName !== "string") {
      instrumentationIncomplete = true;
      return;
    }
    if (isExactSizeLocalName(localName)) markCanvasStateReset(canvas, source);
  }
  function isElementReceiver(value) {
    if (typeof nativeHasAttribute !== "function") {
      instrumentationIncomplete = true;
      return false;
    }
    try {
      nativeApply(nativeHasAttribute, value, ["data-sqx-receiver-probe"]);
      return true;
    } catch (e) {
      return false;
    }
  }
  function isNamedNodeMapReceiver(value) {
    if (typeof nativeMapItem !== "function") {
      instrumentationIncomplete = true;
      return false;
    }
    try {
      nativeApply(nativeMapItem, value, [0]);
      return true;
    } catch (e) {
      return false;
    }
  }
  function readPresence(element, name) {
    if (typeof nativeHasAttribute !== "function") return { ok: false, present: false };
    try {
      return { ok: true, present: !!nativeApply(nativeHasAttribute, element, [name]) };
    } catch (e) {
      return { ok: false, present: false };
    }
  }
  function readPresenceNS(element, namespace, localName) {
    if (typeof nativeHasAttributeNS !== "function") return { ok: false, present: false };
    try {
      return { ok: true, present: !!nativeApply(nativeHasAttributeNS, element, [namespace, localName]) };
    } catch (e) {
      return { ok: false, present: false };
    }
  }
  function prepareLeadingStrings(rawArgs, requiredCount, nullable) {
    if (rawArgs.length < requiredCount) {
      return { ok: false, delegateRaw: true };
    }
    const args = toArrayFrom(rawArgs);
    for (let index = 0; index < nullable.length; index++) {
      const raw = args[index];
      if (nullable[index] && (raw === null || raw === undefined)) {
        args[index] = null;
        continue;
      }
      if (typeof raw === "symbol") {
        return { ok: false, delegateArgs: args };
      }
      args[index] = NativeString(raw);
    }
    return { ok: true, args: args };
  }
  function callPreparedStrings(orig, receiver, rawArgs, requiredCount, nullable) {
    const prep = prepareLeadingStrings(rawArgs, requiredCount, nullable);
    if (!prep.ok) {
      if (prep.delegateArgs) {
        const res = nativeApply(orig, receiver, prep.delegateArgs);
        instrumentationIncomplete = true;
        return { ok: false, result: res };
      }
      return { ok: false, result: nativeApply(orig, receiver, toArrayFrom(rawArgs)) };
    }
    const result = nativeApply(orig, receiver, prep.args);
    return { ok: true, args: prep.args, result: result };
  }
  function defineWrappedAccessor(proto, prop, source) {
    const desc = Object.getOwnPropertyDescriptor(proto, prop);
    if (!desc) { instrumentationIncomplete = true; return false; }
    if (!desc.configurable) { instrumentationIncomplete = true; return false; }
    if (typeof desc.get !== "function" || typeof desc.set !== "function") {
      instrumentationIncomplete = true;
      return false;
    }
    Object.defineProperty(proto, prop, {
      configurable: desc.configurable,
      enumerable: desc.enumerable,
      get: function() { return desc.get.call(this); },
      set: function(value) {
        const identity = readAttrIdentity(this);
        const result = desc.set.call(this, value);
        if (identity.kind === "attr" && identity.ownerElement) {
          markCanvasSizeIdentity(identity.ownerElement, identity.localName, identity.namespaceURI, source);
        }
        return result;
      },
    });
    return true;
  }
  function wrapMethod(proto, name, wrapperFactory) {
    let desc = Object.getOwnPropertyDescriptor(proto, name);
    let orig = null;
    if (desc) {
      if (typeof desc.value !== "function") {
        instrumentationIncomplete = true;
        return;
      }
      orig = desc.value;
    } else {
      try { orig = proto[name]; } catch (e) { orig = null; }
      if (typeof orig !== "function") {
        instrumentationIncomplete = true;
        return;
      }
    }
    const wrapped = wrapperFactory(orig);
    try {
      if (!desc || desc.writable) {
        Object.defineProperty(proto, name, {
          configurable: desc ? desc.configurable : true,
          enumerable: desc ? desc.enumerable : false,
          writable: true,
          value: wrapped,
        });
      } else if (desc.configurable) {
        Object.defineProperty(proto, name, {
          configurable: true,
          enumerable: desc.enumerable,
          writable: true,
          value: wrapped,
        });
      } else {
        instrumentationIncomplete = true;
      }
    } catch (e) {
      instrumentationIncomplete = true;
    }
  }

  // HTMLCanvasElement width/height property setters preserve native getter/
  // setter receiver and value conversion while marking tracked resets. Sizing
  // before getContext (no trace state) remains valid.
  for (const prop of ["width", "height"]) {
    const desc = Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype, prop);
    if (!desc || typeof desc.get !== "function" || typeof desc.set !== "function" || !desc.configurable) {
      instrumentationIncomplete = true;
      continue;
    }
    Object.defineProperty(HTMLCanvasElement.prototype, prop, {
      configurable: desc.configurable,
      enumerable: desc.enumerable,
      get: function() { return desc.get.call(this); },
      set: function(value) {
        const result = desc.set.call(this, value);
        if (canvasState(this)) markCanvasStateReset(this, prop);
        return result;
      },
    });
  }

  // Wrap Element.prototype mutations so direct native aliases and subclass
  // calls (including Element.prototype.setAttribute.call(canvas, ...)) share
  // one receiver-preserving path. DOMString arguments are coerced once in
  // WebIDL order into primitive strings before the untouched native call.
  wrapMethod(Element.prototype, "setAttribute", function(orig) {
    return function(name, value) {
      if (!isElementReceiver(this)) return orig.apply(this, arguments);
      const canvas = canvasState(this);
      if (!canvas) return orig.apply(this, arguments);
      const call = callPreparedStrings(orig, this, arguments, 2, [false]);
      if (call.ok && isHTMLSizeAttribute(call.args[0])) {
        markCanvasStateReset(this, "Element.setAttribute");
      }
      return call.result;
    };
  });
  wrapMethod(Element.prototype, "setAttributeNS", function(orig) {
    return function(namespace, qualifiedName, value) {
      if (!isElementReceiver(this)) return orig.apply(this, arguments);
      const canvas = canvasState(this);
      if (!canvas) return orig.apply(this, arguments);
      const call = callPreparedStrings(orig, this, arguments, 3, [true, false]);
      if (call.ok && isNullNamespace(call.args[0])
          && isExactSizeLocalName(call.args[1])) {
        markCanvasStateReset(this, "Element.setAttributeNS");
      }
      return call.result;
    };
  });
  wrapMethod(Element.prototype, "removeAttribute", function(orig) {
    return function(name) {
      if (!isElementReceiver(this)) return nativeApply(orig, this, toArrayFrom(arguments));
      const canvas = canvasState(this);
      if (!canvas) return nativeApply(orig, this, toArrayFrom(arguments));
      const prep = prepareLeadingStrings(arguments, 1, [false]);
      if (!prep.ok) {
        if (prep.delegateArgs) {
          const res = nativeApply(orig, this, prep.delegateArgs);
          instrumentationIncomplete = true;
          return res;
        }
        return nativeApply(orig, this, toArrayFrom(arguments));
      }
      const local = prep.args[0];
      const sizeName = isHTMLSizeAttribute(local);
      let before = { ok: true, present: false };
      if (sizeName) before = readPresence(this, local);
      const result = nativeApply(orig, this, prep.args);
      if (sizeName) {
        if (!before.ok) instrumentationIncomplete = true;
        else {
          const after = readPresence(this, local);
          if (!after.ok) instrumentationIncomplete = true;
          else if (before.present && !after.present) {
            markCanvasStateReset(this, "Element.removeAttribute");
          }
        }
      }
      return result;
    };
  });
  wrapMethod(Element.prototype, "removeAttributeNS", function(orig) {
    return function(namespace, localName) {
      if (!isElementReceiver(this)) return nativeApply(orig, this, toArrayFrom(arguments));
      const canvas = canvasState(this);
      if (!canvas) return nativeApply(orig, this, toArrayFrom(arguments));
      const prep = prepareLeadingStrings(arguments, 2, [true, false]);
      if (!prep.ok) {
        if (prep.delegateArgs) {
          const res = nativeApply(orig, this, prep.delegateArgs);
          instrumentationIncomplete = true;
          return res;
        }
        return nativeApply(orig, this, toArrayFrom(arguments));
      }
      const ns = prep.args[0];
      const local = prep.args[1];
      const sizeName = isNullNamespace(ns) && isExactSizeLocalName(local);
      let before = { ok: true, present: false };
      if (sizeName) before = readPresenceNS(this, ns, local);
      const result = nativeApply(orig, this, prep.args);
      if (sizeName) {
        if (!before.ok) instrumentationIncomplete = true;
        else {
          const after = readPresenceNS(this, ns, local);
          if (!after.ok) instrumentationIncomplete = true;
          else if (before.present && !after.present) {
            markCanvasStateReset(this, "Element.removeAttributeNS");
          }
        }
      }
      return result;
    };
  });
  wrapMethod(Element.prototype, "toggleAttribute", function(orig) {
    return function(name) {
      if (!isElementReceiver(this)) return nativeApply(orig, this, toArrayFrom(arguments));
      const canvas = canvasState(this);
      if (!canvas) return nativeApply(orig, this, toArrayFrom(arguments));
      const prep = prepareLeadingStrings(arguments, 1, [false]);
      if (!prep.ok) {
        if (prep.delegateArgs) {
          const res = nativeApply(orig, this, prep.delegateArgs);
          instrumentationIncomplete = true;
          return res;
        }
        return nativeApply(orig, this, toArrayFrom(arguments));
      }
      const local = prep.args[0];
      const sizeName = isHTMLSizeAttribute(local);
      // PRE_C1_TOGGLE_UNDEFINED_CONTRACT: optional force boolean treats
      // explicit undefined as omitted; derive actual presence transition from
      // saved native hasAttribute rather than pre-guessing optional semantics.
      let before = { ok: true, present: false };
      if (sizeName) before = readPresence(this, local);
      const result = nativeApply(orig, this, prep.args);
      if (sizeName) {
        if (!before.ok) instrumentationIncomplete = true;
        else {
          const after = readPresence(this, local);
          if (!after.ok) instrumentationIncomplete = true;
          else if (before.present !== after.present) {
            markCanvasStateReset(this, "Element.toggleAttribute");
          }
        }
      }
      return result;
    };
  });
  wrapMethod(Element.prototype, "setAttributeNode", function(orig) {
    return function(node) {
      if (!isElementReceiver(this)) return orig.apply(this, arguments);
      const canvas = canvasState(this);
      if (!canvas) return orig.apply(this, arguments);
      const identity = readAttrIdentity(node);
      let sameNodeBefore = false;
      if (identity.kind === "attr" && typeof nativeGetAttributeNodeNS === "function") {
        try {
          sameNodeBefore = nativeGetAttributeNodeNS.call(this, identity.namespaceURI, identity.localName) === node;
        } catch (e) { sameNodeBefore = false; }
      }
      const result = orig.apply(this, arguments);
      if (canvas) {
        if (identity.kind === "unavailable") {
          instrumentationIncomplete = true;
        } else if (identity.kind === "attr") {
          if (!sameNodeBefore) {
            markCanvasSizeIdentity(this, identity.localName, identity.namespaceURI, "Element.setAttributeNode");
          }
        } else {
          instrumentationIncomplete = true;
        }
      }
      return result;
    };
  });
  wrapMethod(Element.prototype, "setAttributeNodeNS", function(orig) {
    return function(node) {
      if (!isElementReceiver(this)) return orig.apply(this, arguments);
      const canvas = canvasState(this);
      if (!canvas) return orig.apply(this, arguments);
      const identity = readAttrIdentity(node);
      let sameNodeBefore = false;
      if (identity.kind === "attr" && typeof nativeGetAttributeNodeNS === "function") {
        try {
          sameNodeBefore = nativeGetAttributeNodeNS.call(this, identity.namespaceURI, identity.localName) === node;
        } catch (e) { sameNodeBefore = false; }
      }
      const result = orig.apply(this, arguments);
      if (canvas) {
        if (identity.kind === "unavailable") {
          instrumentationIncomplete = true;
        } else if (identity.kind === "attr") {
          if (!sameNodeBefore) {
            markCanvasSizeIdentity(this, identity.localName, identity.namespaceURI, "Element.setAttributeNodeNS");
          }
        } else {
          instrumentationIncomplete = true;
        }
      }
      return result;
    };
  });
  wrapMethod(Element.prototype, "removeAttributeNode", function(orig) {
    return function(node) {
      if (!isElementReceiver(this)) return orig.apply(this, arguments);
      const canvas = canvasState(this);
      if (!canvas) return orig.apply(this, arguments);
      const result = orig.apply(this, arguments);
      if (canvas) {
        const identity = readAttrIdentity(node);
        if (identity.kind === "unavailable") {
          instrumentationIncomplete = true;
        } else if (identity.kind === "attr") {
          markCanvasSizeIdentity(this, identity.localName, identity.namespaceURI, "Element.removeAttributeNode");
        } else {
          instrumentationIncomplete = true;
        }
      }
      return result;
    };
  });

  // NamedNodeMap mutations: associate each map with its traced canvas at
  // getContext time (Chromium NamedNodeMap does not expose ownerElement), and
  // also use actual saved native Attr ownership before/after application.
  function mapOwnerCanvas(map) {
    if (!objectKey(map)) return null;
    const canvas = attributeOwners.get(map);
    return canvasState(canvas) ? canvas : null;
  }
  function namedItemAlreadyPresent(map, node, identity) {
    if (identity.kind !== "attr" || typeof nativeGetNamedItemNS !== "function") return false;
    try {
      return nativeGetNamedItemNS.call(map, identity.namespaceURI, identity.localName) === node;
    } catch (e) { return false; }
  }
  wrapMethod(NamedNodeMap.prototype, "setNamedItem", function(orig) {
    return function(node) {
      if (!isNamedNodeMapReceiver(this)) return orig.apply(this, arguments);
      const canvas = mapOwnerCanvas(this);
      if (!canvas) return orig.apply(this, arguments);
      const identity = readAttrIdentity(node);
      const sameNodeBefore = namedItemAlreadyPresent(this, node, identity);
      const result = orig.apply(this, arguments);
      if (identity.kind === "unavailable") {
        instrumentationIncomplete = true;
      } else if (identity.kind === "attr") {
        if (!sameNodeBefore) {
          markCanvasSizeIdentity(canvas, identity.localName, identity.namespaceURI, "NamedNodeMap.setNamedItem");
        }
      } else {
        instrumentationIncomplete = true;
      }
      return result;
    };
  });
  wrapMethod(NamedNodeMap.prototype, "setNamedItemNS", function(orig) {
    return function(node) {
      if (!isNamedNodeMapReceiver(this)) return orig.apply(this, arguments);
      const canvas = mapOwnerCanvas(this);
      if (!canvas) return orig.apply(this, arguments);
      const identity = readAttrIdentity(node);
      const sameNodeBefore = namedItemAlreadyPresent(this, node, identity);
      const result = orig.apply(this, arguments);
      if (identity.kind === "unavailable") {
        instrumentationIncomplete = true;
      } else if (identity.kind === "attr") {
        if (!sameNodeBefore) {
          markCanvasSizeIdentity(canvas, identity.localName, identity.namespaceURI, "NamedNodeMap.setNamedItemNS");
        }
      } else {
        instrumentationIncomplete = true;
      }
      return result;
    };
  });
  wrapMethod(NamedNodeMap.prototype, "removeNamedItem", function(orig) {
    return function(name) {
      if (!isNamedNodeMapReceiver(this)) return orig.apply(this, arguments);
      const canvas = mapOwnerCanvas(this);
      if (!canvas) return orig.apply(this, arguments);
      const prep = prepareLeadingStrings(arguments, 1, [false]);
      if (!prep.ok) {
        if (prep.delegateArgs) {
          const res = orig.apply(this, prep.delegateArgs);
          instrumentationIncomplete = true;
          return res;
        }
        return orig.apply(this, arguments);
      }
      const local = prep.args[0];
      const maybeSize = isHTMLSizeAttribute(local);
      let existingIdentity = null;
      let inspectionFailed = false;
      if (maybeSize) {
        if (typeof nativeGetNamedItem !== "function") {
          inspectionFailed = true;
        } else {
          try {
            const existing = nativeGetNamedItem.call(this, local);
            if (existing) existingIdentity = readAttrIdentity(existing);
          } catch (e) {
            inspectionFailed = true;
          }
        }
      }
      const result = orig.apply(this, prep.args);
      if (maybeSize) {
        if (existingIdentity) {
          if (existingIdentity.kind === "unavailable") {
            instrumentationIncomplete = true;
          } else if (existingIdentity.kind === "attr") {
            markCanvasSizeIdentity(canvas, existingIdentity.localName, existingIdentity.namespaceURI, "NamedNodeMap.removeNamedItem");
          } else {
            instrumentationIncomplete = true;
          }
        } else if (inspectionFailed || !existingIdentity) {
          instrumentationIncomplete = true;
        }
      }
      return result;
    };
  });
  wrapMethod(NamedNodeMap.prototype, "removeNamedItemNS", function(orig) {
    return function(namespace, localName) {
      if (!isNamedNodeMapReceiver(this)) return orig.apply(this, arguments);
      const canvas = mapOwnerCanvas(this);
      if (!canvas) return orig.apply(this, arguments);
      const prep = prepareLeadingStrings(arguments, 2, [true, false]);
      if (!prep.ok) {
        if (prep.delegateArgs) {
          const res = orig.apply(this, prep.delegateArgs);
          instrumentationIncomplete = true;
          return res;
        }
        return orig.apply(this, arguments);
      }
      const ns = prep.args[0];
      const local = prep.args[1];
      const sizeName = isNullNamespace(ns) && isExactSizeLocalName(local);
      const result = orig.apply(this, prep.args);
      if (sizeName) markCanvasStateReset(canvas, "NamedNodeMap.removeNamedItemNS");
      return result;
    };
  });

  // Attr mutation aliases: value, nodeValue and textContent. Only attributes
  // actually owned by a traced canvas with normalized width/height names are
  // reset-invalidated; detached attributes and pre-getContext sizing are
  // untouched.
  if (!defineWrappedAccessor(Attr.prototype, "value", "Attr.value")) {
    instrumentationIncomplete = true;
  }
  if (!defineWrappedAccessor(Node.prototype, "nodeValue", "Node.nodeValue")) {
    instrumentationIncomplete = true;
  }
  if (!defineWrappedAccessor(Node.prototype, "textContent", "Node.textContent")) {
    instrumentationIncomplete = true;
  }
  // Attr-specific own nodeValue/textContent descriptors (some engines) are
  // wrapped too when present, without double marking on native call paths.
  for (const prop of ["nodeValue", "textContent"]) {
    const desc = Object.getOwnPropertyDescriptor(Attr.prototype, prop);
    if (!desc) continue;
    if (!desc.configurable || typeof desc.get !== "function" || typeof desc.set !== "function") {
      instrumentationIncomplete = true;
    } else {
      defineWrappedAccessor(Attr.prototype, prop, "Attr." + prop);
    }
  }

  // rAF wrapping for frame boundaries.
  const origRAF = window.requestAnimationFrame.bind(window);
  window.requestAnimationFrame = function(cb) {
    if (typeof cb !== "function") return origRAF(cb);
    return origRAF(function(ts) {
      beginFrame();
      try {
        return cb(ts);
      } catch (e) {
        const top = activeFrames[activeFrames.length - 1];
        if (top) top.malformed = true;
        throw e;
      } finally {
        endFrame();
      }
    });
  };

  // Helper to record supported drawing ops, validating state/style through the
  // saved native accessors (never shadowable own getters on the context).
  function readStyle(st, ctx, which, frame) {
    const getter = which === "fill" ? nativeFillStyleGetter : nativeStrokeStyleGetter;
    if (typeof getter !== "function") {
      instrumentationIncomplete = true;
      markUnsupported(st, "style_getter_unavailable", frame);
      return {rgba:null, gradient:false};
    }
    let style;
    try { style = nativeApply(getter, ctx, []); }
    catch (e) { markUnsupported(st, "style_read_error", frame); return {rgba:null, gradient:false}; }
    if (typeof style === "string") {
      const parsed = parseColor(style);
      if (!parsed) { markUnsupported(st, "unparsed_style", frame); return {rgba:null, gradient:false}; }
      if (parsed[3] < 1 && ACTOR_RGB.has(rgbKey(parsed))) markUnsupported(st, "translucent_actor_style", frame);
      return {rgba: parsed, gradient:false};
    }
    // gradient or pattern
    if (style && typeof style === "object") {
      const info = style.__sqwidixTraceGradient;
      if (info) {
        if (!info.valid || !info.stops.length) markUnsupported(st, "invalid_gradient", frame);
        else if (isActorStop(info.stops)) markUnsupported(st, "ambiguous_actor_gradient", frame);
        return {rgba:null, gradient:true};
      }
      markUnsupported(st, "unsupported_style_object", frame);
      return {rgba:null, gradient:false};
    }
    markUnsupported(st, "unsupported_style", frame);
    return {rgba:null, gradient:false};
  }
  function checkContextState(st, ctx, frame, isStroke) {
    try {
      if (typeof nativeCompositeGetter !== "function"
          || typeof nativeGlobalAlphaGetter !== "function"
          || typeof nativeFilterGetter !== "function"
          || typeof nativeShadowBlurGetter !== "function"
          || typeof nativeShadowOffsetXGetter !== "function"
          || typeof nativeShadowOffsetYGetter !== "function"
          || typeof nativeGetLineDash !== "function"
          || (isStroke && (typeof nativeLineWidthGetter !== "function"
              || typeof nativeLineCapGetter !== "function"
              || typeof nativeLineJoinGetter !== "function"))) {
        instrumentationIncomplete = true;
        markUnsupported(st, "context_state_getter_unavailable", frame);
        return;
      }
      if (nativeApply(nativeCompositeGetter, ctx, []) !== "source-over") markUnsupported(st, "unsupported_composite", frame);
      if (nativeApply(nativeGlobalAlphaGetter, ctx, []) !== 1) markUnsupported(st, "unsupported_global_alpha", frame);
      const filterValue = nativeApply(nativeFilterGetter, ctx, []);
      if (filterValue && filterValue !== "none") markUnsupported(st, "unsupported_filter", frame);
      if (nativeApply(nativeShadowBlurGetter, ctx, [])
          || nativeApply(nativeShadowOffsetXGetter, ctx, [])
          || nativeApply(nativeShadowOffsetYGetter, ctx, [])) {
        markUnsupported(st, "unsupported_shadow", frame);
      }
      const lineDash = nativeApply(nativeGetLineDash, ctx, []);
      if (lineDash && lineDash.length) markUnsupported(st, "unsupported_line_dash", frame);
      if (isStroke) {
        const lineWidth = nativeApply(nativeLineWidthGetter, ctx, []);
        if (!finite(lineWidth) || lineWidth <= 0) markUnsupported(st, "unsupported_line_width", frame);
        if (!["butt","round","square"].includes(nativeApply(nativeLineCapGetter, ctx, []))) markUnsupported(st, "unsupported_line_cap", frame);
        if (!["miter","round","bevel"].includes(nativeApply(nativeLineJoinGetter, ctx, []))) markUnsupported(st, "unsupported_line_join", frame);
      }
    } catch (e) { markUnsupported(st, "state_read_error", frame); }
  }
  function pointStats(points) {
    let minx=Infinity, miny=Infinity, maxx=-Infinity, maxy=-Infinity, cx=0, cy=0;
    for (const [x,y] of points) {
      if (x<minx) minx=x; if (x>maxx) maxx=x;
      if (y<miny) miny=y; if (y>maxy) maxy=y;
      cx+=x; cy+=y;
    }
    return {bbox:[minx,miny,maxx,maxy], center:[cx/points.length, cy/points.length]};
  }
  function recordOp(st, ctx, kind, styleWhich, localPoints, worldPoints, frame) {
    if (!frame) return;
    frame.drawCount += 1;
    if (frame.ops.length >= MAX_OPS) { markUnsupported(st, "too_many_draw_ops", frame); return; }
    if (frame.drawCount > 4096) { markUnsupported(st, "too_many_draws", frame); return; }
    const style = readStyle(st, ctx, styleWhich, frame);
    checkContextState(st, ctx, frame, kind === "stroke" || kind === "strokeRect");
    if (!localPoints.length || !worldPoints.length) return;
    const lb = pointStats(localPoints), wb = pointStats(worldPoints);
    const local = [Math.round((lb.bbox[2]-lb.bbox[0])*100)/100, Math.round((lb.bbox[3]-lb.bbox[1])*100)/100, localPoints.length];
    const op = {
      kind, rgba: style.rgba, gradient: style.gradient,
      local, bbox: wb.bbox, center: wb.center,
    };
    frame.ops.push(op);
  }

  // install method wrappers
  const proto = CanvasRenderingContext2D.prototype;
  function wrap(name, fn) {
    const orig = proto[name];
    if (typeof orig !== "function") return;
    proto[name] = function(...args) {
      const st = getState(this);
      if (!st) return orig.apply(this, args);
      return fn.call(this, st, orig, args);
    };
  }
  wrap("save", function(st, orig, args) {
    const r = orig.apply(this, args);
    if (st.stack.length >= MAX_STACK) markUnsupported(st, "transform_stack_overflow");
    st.stack.push(copyMatrix(st.matrix));
    return r;
  });
  wrap("restore", function(st, orig, args) {
    const r = orig.apply(this, args);
    if (!st.stack.length) markUnsupported(st, "restore_without_save");
    else st.matrix = st.stack.pop();
    return r;
  });
  wrap("translate", function(st, orig, args) {
    const [x,y] = args;
    if (!finite(x) || !finite(y)) markUnsupported(st, "invalid_translate");
    else st.matrix = mult(st.matrix, {a:1,b:0,c:0,d:1,e:x,f:y});
    if (!matrixValid(st.matrix)) markUnsupported(st, "invalid_matrix");
    return orig.apply(this, args);
  });
  wrap("rotate", function(st, orig, args) {
    const angle = args[0];
    if (!finite(angle)) markUnsupported(st, "invalid_rotate");
    else {
      const cs = Math.cos(angle), sn = Math.sin(angle);
      st.matrix = mult(st.matrix, {a:cs,b:sn,c:-sn,d:cs,e:0,f:0});
    }
    if (!matrixValid(st.matrix)) markUnsupported(st, "invalid_matrix");
    return orig.apply(this, args);
  });
  wrap("scale", function(st, orig, args) {
    const [sx,sy] = args;
    if (!finite(sx) || !finite(sy)) markUnsupported(st, "invalid_scale");
    else st.matrix = mult(st.matrix, {a:sx,b:0,c:0,d:sy,e:0,f:0});
    if (!matrixValid(st.matrix)) markUnsupported(st, "invalid_matrix");
    return orig.apply(this, args);
  });
  wrap("transform", function(st, orig, args) {
    if (args.length !== 6 || args.some(v => !finite(v))) markUnsupported(st, "invalid_transform");
    else st.matrix = mult(st.matrix, {a:args[0],b:args[1],c:args[2],d:args[3],e:args[4],f:args[5]});
    if (!matrixValid(st.matrix)) markUnsupported(st, "invalid_matrix");
    return orig.apply(this, args);
  });
  wrap("setTransform", function(st, orig, args) {
    if (args.length === 6 && args.every(v => finite(v))) {
      st.matrix = {a:args[0],b:args[1],c:args[2],d:args[3],e:args[4],f:args[5]};
    } else { markUnsupported(st, "unsupported_set_transform"); }
    if (!matrixValid(st.matrix)) markUnsupported(st, "invalid_matrix");
    return orig.apply(this, args);
  });
  wrap("resetTransform", function(st, orig, args) {
    st.matrix = matrixIdentity();
    return orig.apply(this, args);
  });
  wrap("beginPath", function(st, orig, args) {
    st.pathLocal = []; st.pathWorld = []; st.subpathStart = null; st.lastLocal = null; st.lastWorld = null;
    return orig.apply(this, args);
  });
  function addPoint(st, x, y) {
    if (!finite(x) || !finite(y)) { markUnsupported(st, "invalid_path_coordinate"); return false; }
    if (st.pathLocal.length >= MAX_POINTS) { markUnsupported(st, "path_point_limit"); return false; }
    st.pathLocal.push([x,y]); st.pathWorld.push(apply(st.matrix, x, y));
    return true;
  }
  wrap("moveTo", function(st, orig, args) {
    const [x,y] = args;
    if (addPoint(st, x, y)) { st.subpathStart = [x,y]; st.lastLocal = [x,y]; st.lastWorld = st.pathWorld[st.pathWorld.length-1]; }
    return orig.apply(this, args);
  });
  wrap("lineTo", function(st, orig, args) {
    const [x,y] = args;
    if (addPoint(st, x, y)) { st.lastLocal = [x,y]; st.lastWorld = st.pathWorld[st.pathWorld.length-1]; }
    return orig.apply(this, args);
  });
  function curvePoints(st, pts) {
    for (const [lx,ly] of pts) {
      if (st.pathLocal.length >= MAX_POINTS) { markUnsupported(st, "path_point_limit"); break; }
      st.pathLocal.push([lx,ly]); st.pathWorld.push(apply(st.matrix, lx, ly));
    }
  }
  wrap("quadraticCurveTo", function(st, orig, args) {
    const [cx,cy,x,y] = args;
    if (![cx,cy,x,y].every(finite) || !st.lastLocal) { markUnsupported(st, "invalid_quadratic"); }
    else {
      const [x0,y0] = st.lastLocal;
      const pts=[];
      for (let i=1;i<=10;i++){ const t=i/10, u=1-t; pts.push([u*u*x0+2*u*t*cx+t*t*x, u*u*y0+2*u*t*cy+t*t*y]); }
      curvePoints(st, pts); st.lastLocal=[x,y]; st.lastWorld=apply(st.matrix,x,y);
    }
    return orig.apply(this, args);
  });
  wrap("bezierCurveTo", function(st, orig, args) {
    const [c1x,c1y,c2x,c2y,x,y] = args;
    if (![c1x,c1y,c2x,c2y,x,y].every(finite) || !st.lastLocal) { markUnsupported(st, "invalid_bezier"); }
    else {
      const [x0,y0]=st.lastLocal, pts=[];
      for (let i=1;i<=14;i++){ const t=i/14, u=1-t;
        pts.push([u*u*u*x0+3*u*u*t*c1x+3*u*t*t*c2x+t*t*t*x, u*u*u*y0+3*u*u*t*c1y+3*u*t*t*c2y+t*t*t*y]);
      }
      curvePoints(st, pts); st.lastLocal=[x,y]; st.lastWorld=apply(st.matrix,x,y);
    }
    return orig.apply(this, args);
  });
  wrap("rect", function(st, orig, args) {
    const [x,y,w,h] = args;
    if (![x,y,w,h].every(finite)) markUnsupported(st, "invalid_rect");
    else {
      const pts = [[x,y],[x+w,y],[x+w,y+h],[x,y+h]];
      for (const [px,py] of pts) addPoint(st, px, py);
      st.subpathStart=[x,y]; st.lastLocal=[x,y]; st.lastWorld=apply(st.matrix,x,y);
    }
    return orig.apply(this, args);
  });
  function arcSamples(cx,cy,rx,ry,rot,start,end,ccw) {
    let delta = end - start;
    if (ccw) { while (delta > 0) delta -= Math.PI*2; if (delta < -Math.PI*2) delta = -Math.PI*2; }
    else { while (delta < 0) delta += Math.PI*2; if (delta > Math.PI*2) delta = Math.PI*2; }
    const n = Math.max(8, Math.min(128, Math.ceil(Math.abs(delta)/(Math.PI*2)*48)));
    const pts=[];
    const cr=Math.cos(rot), sr=Math.sin(rot);
    for (let i=0;i<=n;i++) {
      const th=start+delta*i/n, c=Math.cos(th), s=Math.sin(th);
      pts.push([cx + rx*c*cr - ry*s*sr, cy + rx*c*sr + ry*s*cr]);
    }
    return pts;
  }
  wrap("arc", function(st, orig, args) {
    const [cx,cy,r,start,end,ccw] = args;
    if (![cx,cy,r,start,end].every(finite) || r < 0) markUnsupported(st, "invalid_arc");
    else {
      const pts = arcSamples(cx,cy,r,r,0,start,end,!!ccw);
      curvePoints(st, pts);
      const last = pts[pts.length-1];
      st.lastLocal = last; st.lastWorld = apply(st.matrix, last[0], last[1]);
    }
    return orig.apply(this, args);
  });
  wrap("ellipse", function(st, orig, args) {
    const [cx,cy,rx,ry,rot,start,end,ccw] = args;
    if (![cx,cy,rx,ry,rot,start,end].every(finite) || rx < 0 || ry < 0) markUnsupported(st, "invalid_ellipse");
    else {
      const pts=arcSamples(cx,cy,rx,ry,rot,start,end,!!ccw);
      curvePoints(st, pts);
      const last=pts[pts.length-1]; st.lastLocal=last; st.lastWorld=apply(st.matrix,last[0],last[1]);
    }
    return orig.apply(this, args);
  });
  wrap("closePath", function(st, orig, args) {
    if (st.subpathStart) {
      if (st.pathLocal.length < MAX_POINTS) {
        st.pathLocal.push([st.subpathStart[0], st.subpathStart[1]]);
        st.pathWorld.push(apply(st.matrix, st.subpathStart[0], st.subpathStart[1]));
      }
      st.lastLocal = st.subpathStart; st.lastWorld = apply(st.matrix, st.subpathStart[0], st.subpathStart[1]);
    }
    return orig.apply(this, args);
  });
  wrap("fillRect", function(st, orig, args) {
    const [x,y,w,h] = args;
    const frame = currentFrameFor(st);
    if (frame) {
      if (![x,y,w,h].every(finite)) markUnsupported(st, "invalid_fill_rect", frame);
      else {
        const lp=[[x,y],[x+w,y],[x+w,y+h],[x,y+h]];
        recordOp(st, this, "fillRect", "fill", lp, lp.map(p => apply(st.matrix,p[0],p[1])), frame);
      }
    }
    return orig.apply(this, args);
  });
  wrap("strokeRect", function(st, orig, args) {
    const [x,y,w,h] = args;
    const frame = currentFrameFor(st);
    if (frame) {
      if (![x,y,w,h].every(finite)) markUnsupported(st, "invalid_stroke_rect", frame);
      else {
        const lp=[[x,y],[x+w,y],[x+w,y+h],[x,y+h]];
        recordOp(st, this, "strokeRect", "stroke", lp, lp.map(p => apply(st.matrix,p[0],p[1])), frame);
      }
    }
    return orig.apply(this, args);
  });
  wrap("fill", function(st, orig, args) {
    const frame = currentFrameFor(st);
    if (frame) {
      if (args.length) markUnsupported(st, "unsupported_fill_argument", frame);
      recordOp(st, this, "fill", "fill", st.pathLocal.slice(), st.pathWorld.slice(), frame);
    }
    return orig.apply(this, args);
  });
  wrap("stroke", function(st, orig, args) {
    const frame = currentFrameFor(st);
    if (frame) {
      if (args.length) markUnsupported(st, "unsupported_stroke_argument", frame);
      recordOp(st, this, "stroke", "stroke", st.pathLocal.slice(), st.pathWorld.slice(), frame);
    }
    return orig.apply(this, args);
  });
  function wrapUnsupported(name, isDraw) {
    const orig = proto[name];
    if (typeof orig !== "function") return;
    proto[name] = function(...args) {
      const st = getState(this);
      if (st) {
        const frame = isDraw ? currentFrameFor(st) : null;
        markUnsupported(st, "unsupported_api:"+name, frame);
      }
      return orig.apply(this, args);
    };
  }
  ["drawImage","putImageData","clearRect","clip","fillText","strokeText","drawFocusIfNeeded","createPattern","setLineDash","arcTo","roundRect","reset","createConicGradient"].forEach(n => wrapUnsupported(n, true));

  // Gradient wrappers (CanvasGradient prototype + context creation).
  function wrapGradientProto() {
    if (typeof CanvasGradient === "undefined" || !CanvasGradient.prototype.addColorStop) return;
    const origAdd = CanvasGradient.prototype.addColorStop;
    CanvasGradient.prototype.addColorStop = function(offset, color) {
      const info = this.__sqwidixTraceGradient;
      if (info) {
        if (!finite(offset) || offset < 0 || offset > 1) { info.valid = false; }
        const parsed = parseColor(color);
        if (!parsed) { info.valid = false; } else info.stops.push(parsed);
      }
      return origAdd.call(this, offset, color);
    };
  }
  wrapGradientProto();
  function wrapCreateGradient(name, argCount) {
    const orig = proto[name];
    if (typeof orig !== "function") return;
    proto[name] = function(...args) {
      const st = getState(this);
      if (st) {
        const frame = currentFrameFor(st);
        if (frame) {
          if (args.length < argCount || args.slice(0,argCount).some(v => !finite(v))) markUnsupported(st, "invalid_gradient_args", frame);
        }
      }
      const g = orig.apply(this, args);
      if (g) {
        try { Object.defineProperty(g, "__sqwidixTraceGradient", {value:{valid:true, stops:[]}, configurable:true}); } catch (e) {}
      }
      return g;
    };
  }
  wrapCreateGradient("createLinearGradient", 4);
  wrapCreateGradient("createRadialGradient", 6);

  function traceUnsupported(st, frame) {
    const out = Array.from(st.unsupported);
    if (frame && frame.unsupported) {
      for (const code of frame.unsupported) {
        if (out.indexOf(code) < 0) out.push(code);
      }
    }
    if (nestedRealmDetected() && out.indexOf("nested_realm_uninstrumented") < 0) {
      out.push("nested_realm_uninstrumented");
    }
    return out;
  }

  // Read expression used by check_ogre.
  const readTraceFor = function(el) {
    if (instrumentationIncomplete) {
      return {available:false, error:"trace_instrumentation_incomplete"};
    }
    const st = canvasState(el);
    if (!st) return {available:false, error:"missing_trace"};
    if (!st.framesCompleted && !st.lastFrame) {
      return {available:true, frames_completed:0, frame_id:null, draw_count:0, ops:[], unsupported:traceUnsupported(st, null), reset_count: st.resetCount || 0, malformed:st.malformed};
    }
    const f = st.lastFrame;
    if (!f) return {available:true, frames_completed:st.framesCompleted, frame_id:null, draw_count:0, ops:[], unsupported:traceUnsupported(st, null), reset_count: st.resetCount || 0, malformed:st.malformed};
    return {
      available:true, frames_completed:st.framesCompleted, frame_id:f.id,
      draw_count:f.drawCount || 0, ops:f.ops.map(o => ({
        kind:o.kind, rgba:o.rgba, gradient:o.gradient, local:o.local.slice(),
        bbox:o.bbox.slice(), center:o.center.slice()
      })),
      unsupported:traceUnsupported(st, f),
      reset_count: st.resetCount || 0,
      malformed: !!st.malformed,
    };
  };
  try {
    Object.defineProperty(window, "__sqwidixReadTrace", {
      value: readTraceFor, writable: false, configurable: false, enumerable: false,
    });
  } catch (e) {
    window.__sqwidixReadTrace = readTraceFor;
  }
})();

"""

_CANVAS_TRACE_READ_JS = r"""(el) => {
  const hook = window.__sqwidixReadTrace;
  if (typeof hook !== "function") return {available: false, error: "missing_hook"};
  try { return hook(el); } catch (error) { return {available: false, error: "read_error"}; }
}"""


def _page_issues(page: Any, issues: list[dict[str, str]], allowed: str) -> None:
    page.on("pageerror", lambda error: issues.append({"kind": "js", "text": str(error)[:500]}))
    page.on(
        "console",
        lambda message: issues.append({"kind": "console", "text": message.text[:500]})
        if message.type == "error" else None,
    )

    def route_request(route: Any) -> None:
        parsed = urllib.parse.urlparse(route.request.url)
        if route.request.url == allowed or parsed.scheme in {"data:", "blob:"}:
            route.continue_()
            return
        issues.append({"kind": "external_resource", "text": route.request.url[:500]})
        route.abort()

    page.route("**/*", route_request)


def _watch_auxiliary_targets(
    context: Any, page: Any, auxiliary_state: dict[str, Any]
) -> None:
    """Observe additional CDP page targets in the trace-owned context.

    Playwright's BrowserContext ``page`` event can omit live auxiliary windows
    created by anchor/form ``target`` + ``javascript:`` URLs.  A CDP session
    attached to our main page reports those target creations; combing the
    target list with ``Target.getTargets`` also catches an auxiliary page that
    is already open before a sample is read.  Only targets in our traced
    context (or targets whose context cannot be distinguished) are recorded,
    and every observation is permanent fail-closed unsupported evidence.
    """
    new_cdp_session = getattr(context, "new_cdp_session", None)
    if not callable(new_cdp_session):
        if hasattr(context, "new_cdp_session"):
            auxiliary_state["observer_error"] = True
        return
    try:
        session = new_cdp_session(page)
        send = getattr(session, "send", None)
        on = getattr(session, "on", None)
        if not callable(send) or not callable(on):
            auxiliary_state["observer_error"] = True
            return
        info_response = send("Target.getTargetInfo")
        info = info_response.get("targetInfo") if isinstance(info_response, dict) else None
        main_id = info.get("targetId") if isinstance(info, dict) else None
        if not isinstance(main_id, str) or not main_id:
            auxiliary_state["observer_error"] = True
            return
        main_context_id = info.get("browserContextId") if isinstance(info, dict) else None

        def consider_target(target_info: Any) -> None:
            if auxiliary_state.get("observer_error"):
                return
            if not isinstance(target_info, dict):
                auxiliary_state["observer_error"] = True
                return
            target_id = target_info.get("targetId")
            if not isinstance(target_id, str) or not target_id:
                auxiliary_state["observer_error"] = True
                return
            if target_id == main_id:
                return
            context_id = target_info.get("browserContextId")
            if (isinstance(main_context_id, str) and main_context_id
                    and isinstance(context_id, str) and context_id
                    and context_id != main_context_id):
                return
            auxiliary_state["seen"] = True

        def on_target_created(event: Any) -> None:
            if not isinstance(event, dict):
                auxiliary_state["observer_error"] = True
                return
            consider_target(event.get("targetInfo"))

        def poll_targets() -> None:
            if auxiliary_state.get("observer_error"):
                return
            try:
                response = send("Target.getTargets")
            except Exception:  # noqa: BLE001 - observer failure fails closed
                auxiliary_state["observer_error"] = True
                return
            infos = response.get("targetInfos") if isinstance(response, dict) else None
            if not isinstance(infos, list):
                auxiliary_state["observer_error"] = True
                return
            for target_info in infos:
                consider_target(target_info)

        try:
            on("Target.targetCreated", on_target_created)
            send("Target.setDiscoverTargets", {"discover": True})
        except Exception:  # noqa: BLE001 - observer unavailable must fail closed
            auxiliary_state["observer_error"] = True
            return
        auxiliary_state["poll_targets"] = poll_targets
    except Exception:  # noqa: BLE001 - observer setup failure must fail closed
        auxiliary_state["observer_error"] = True


def _refresh_auxiliary_state(auxiliary_state: dict[str, Any] | None) -> None:
    if not auxiliary_state:
        return
    poll = auxiliary_state.get("poll_targets")
    if callable(poll):
        try:
            poll()
        except Exception:  # noqa: BLE001 - observer failure must fail closed
            auxiliary_state["observer_error"] = True


def _new_page(browser: Any, url: str, issues: list[dict[str, str]], *,
              numerals: bool = False, canvas_trace: bool = False,
              auxiliary_state: dict[str, Any] | None = None) -> Any:
    context = browser.new_context(viewport={"width": 960, "height": 720})
    page = context.new_page()
    if auxiliary_state is not None:
        auxiliary_state.setdefault("seen", False)
        auxiliary_state.setdefault("observer_error", False)
        # PRE_C1_AUXILIARY_BROWSER_CONTEXT: watch the trace-owned BrowserContext
        # for additional page targets (window.open, anchor/form target,
        # javascript: URLs, etc.) after our own main page exists.  Every such
        # auxiliary realm is unsupported forever, even if it closes immediately.
        context_on = getattr(context, "on", None)
        if callable(context_on):
            def _on_auxiliary_page(other_page: Any) -> None:
                try:
                    if other_page is page:
                        return
                except Exception:  # noqa: BLE001 - weird fake identity
                    return
                auxiliary_state["seen"] = True
            try:
                context_on("page", _on_auxiliary_page)
            except Exception:  # noqa: BLE001 - observer unavailable must fail closed
                auxiliary_state["observer_error"] = True
        elif hasattr(context, "on"):
            auxiliary_state["observer_error"] = True
        _watch_auxiliary_targets(context, page, auxiliary_state)
    _page_issues(page, issues, url)
    add_init_script = getattr(page, "add_init_script", None)
    if numerals:
        page.add_init_script(_NUMERAL_SCRIPT)
    if canvas_trace and callable(add_init_script):
        add_init_script(_CANVAS_TRACE_SCRIPT)
    page.goto(url, wait_until="load")
    return page


def _toggle(page: Any, label: str) -> Any | None:
    pattern = re.compile(label, re.IGNORECASE)
    for role in ("button", "checkbox", "switch"):
        locator = page.get_by_role(role, name=pattern)
        if locator.count():
            return locator.first
    return None


def _toggle_state(control: Any) -> bool | None:
    """V131-P2: semantic state of a patrol control; None means unknown, not OFF."""
    attr = getattr(control, "get_attribute", None)
    for attribute in ("aria-pressed", "aria-checked"):
        if attr is None:
            break
        try:
            raw = attr(attribute)
        except Exception:  # noqa: BLE001, S110 - bare fakes may lack attributes
            raw = None
        if raw is None:
            continue
        if not isinstance(raw, str):
            return None
        state = raw.strip().lower()
        if state == "true":
            return True
        if state == "false":
            return False
        return None
    try:
        checked = control.evaluate("(el) => el.checked")
    except Exception:  # noqa: BLE001, S110 - not every control exposes a checked property
        return None
    if not isinstance(checked, bool):
        return None
    if attr is None:
        return checked  # bare legacy checkbox fake: no DOM metadata at all
    try:
        control_type = attr("type")
    except Exception:  # noqa: BLE001, S110 - legacy fake has no type metadata
        return checked
    if control_type is not None:
        if not isinstance(control_type, str):
            return None
        return checked if control_type.strip().lower() == "checkbox" else None
    # Older checkbox fakes expose only the checked expression. For real elements
    # without a type attribute, verify the DOM semantic type (the default input
    # type is text) before trusting the reflected boolean.
    try:
        semantic = control.evaluate(
            "(el) => String(el.tagName || '').toLowerCase() + ':' + String(el.type || '').toLowerCase()"
        )
    except Exception:  # noqa: BLE001, S110 - legacy fakes have no DOM metadata
        return checked
    if isinstance(semantic, str) and semantic.strip().lower() == "input:checkbox":
        return checked
    return None


# V131-P2: an id/class containing "ogre" may belong to a gradient or filter inside <defs>
# that sits before the real ogre group in document order; only visual scene nodes count.
_OGRE_PICK_JS = r"""() => {
  const visual = new Set(['g', 'svg', 'path', 'circle', 'rect', 'ellipse', 'polygon',
                          'polyline', 'line', 'text', 'tspan', 'image', 'use']);
  const nodes = document.querySelectorAll('#ogre, #o, [data-ogre], [id*="ogre" i], [class*="ogre" i]');
  for (const el of nodes) {
    if (visual.has(el.tagName.toLowerCase())) return el;
  }
  return null;
}"""


def _sample(page: Any, fn: Callable[[], Any], count: int, step_ms: int) -> list[Any]:
    values: list[Any] = []
    for index in range(count):
        if index:
            page.wait_for_timeout(step_ms)
        values.append(fn())
    return values


def _position_range(samples: list[str]) -> tuple[float, float]:
    xs = [float(value.split(",")[0]) for value in samples]
    ys = [float(value.split(",")[1]) for value in samples]
    return max(max(xs) - min(xs), max(ys) - min(ys))


def _pair_metrics(frames: list[list[int]], *, cell_tol: int = 10) -> tuple[float, float]:
    """Mean channel diff and mean count of clearly changed cells across consecutive frames."""
    diffs: list[float] = []
    changed: list[float] = []
    for left, right in pairwise(frames):
        if len(left) != len(right) or not left:
            diffs.append(0.0)
            changed.append(0.0)
            continue
        total = 0
        cells = 0
        for a, b in zip(left, right):
            delta = abs(a - b)
            total += delta
            if delta > cell_tol:
                cells += 1
        diffs.append(total / len(left))
        changed.append(cells / 3)  # three channels per cell
    return (sum(diffs) / len(diffs) if diffs else 0.0,
            sum(changed) / len(changed) if changed else 0.0)


def _window_metrics(frames: list[list[int]], *, cell_tol: int = 10) -> tuple[float, float]:
    """Mean channel range and changed cells across the whole sampling window.

    Consecutive-frame diffs cancel when movement reverses phase between samples
    (for example at the turning point of a patrol), while the per-channel range
    over all frames still records the displacement. Changed channels use the
    same channels/3 cell units as ``_pair_metrics`` so the relative thresholds
    compare like for like.
    """
    if len(frames) < 2:
        return 0.0, 0.0
    width = len(frames[0])
    if not width or any(len(frame) != width for frame in frames):
        return 0.0, 0.0
    total = 0
    changed = 0
    for values in zip(*frames):
        span = max(values) - min(values)
        total += span
        if span > cell_tol:
            changed += 1
    return total / width, changed / 3


def _foreground_mask(frame: list[int]) -> set[tuple[int, int]] | None:
    """Return actor-structure cells on the 48x36 canvas sample from original pixels.

    Direct green-dominant palette cells are kept as foreground. A green actor
    under warm lighting keeps green-blue separation near the palette value
    while green remains close to red; warm light over backdrop stays on the
    red-heavy warm ramp and pure torchlight stays redder still, so neither is
    mistaken for actor structure. Partial or unknown lighting therefore leaves
    a static actor identified at its original location instead of turning a
    visible fragment into apparent translation.
    """
    width, height = 48, 36
    if not isinstance(frame, (list, tuple)) or len(frame) != width * height * 3:
        return None
    cells: set[tuple[int, int]] = set()
    for cell in range(width * height):
        index = cell * 3
        red, green, blue = frame[index], frame[index + 1], frame[index + 2]
        direct = green >= red + 16 and green >= blue + 36
        warm_actor = (
            green >= CANVAS_ACTOR_MIN_GREEN
            and green - blue >= CANVAS_ACTOR_LIT_MIN_GREEN_BLUE
            and green - red >= CANVAS_ACTOR_LIT_MIN_GREEN_RED
        )
        if direct or warm_actor:
            cells.add((cell % width, cell // width))
    return cells


def _connected_components(cells: set[tuple[int, int]]) -> list[set[tuple[int, int]]]:
    remaining = set(cells)
    parts: list[set[tuple[int, int]]] = []
    while remaining:
        seed = remaining.pop()
        stack = [seed]
        part = {seed}
        while stack:
            x, y = stack.pop()
            for ny in (y - 1, y, y + 1):
                for nx in (x - 1, x, x + 1):
                    point = (nx, ny)
                    if point in remaining:
                        remaining.remove(point)
                        part.add(point)
                        stack.append(point)
        parts.append(part)
    return sorted(parts, key=min)


def _bounding_box(cells: set[tuple[int, int]]) -> tuple[int, int, int, int]:
    xs = [x for x, _ in cells]
    ys = [y for _, y in cells]
    return min(xs), min(ys), max(xs), max(ys)


def _alignment_rank(aligned: dict[str, Any]) -> tuple[float, float, int, int, int]:
    """Rank a component alignment by normalized silhouette coverage.

    Raw hit counts let a small observed head prefer an oversized baseline body
    that happens to contain those cells. Balanced observed/template coverage
    and Dice overlap keep the matching baseline structure authoritative.
    """
    obs = aligned["obs"]
    tpl = aligned["tpl"]
    hits = aligned["hits"]
    return (
        hits / max(obs, tpl),
        (2 * hits) / (obs + tpl),
        hits,
        -(abs(aligned["dx"]) + abs(aligned["dy"])),
        -(aligned["dx"] * aligned["dx"] + aligned["dy"] * aligned["dy"]),
    )


def _align_component(
    component: set[tuple[int, int]], template: set[tuple[int, int]]
) -> dict[str, Any] | None:
    if (not component or not template or len(component) > CANVAS_FOREGROUND_MAX_CELLS
            or len(template) > CANVAS_FOREGROUND_MAX_CELLS):
        return None
    cminx, cminy, cmaxx, cmaxy = _bounding_box(component)
    tminx, tminy, tmaxx, tmaxy = _bounding_box(template)
    dx0, dx1 = cminx - tmaxx, cmaxx - tminx
    dy0, dy1 = cminy - tmaxy, cmaxy - tminy
    shifts = (dx1 - dx0 + 1) * (dy1 - dy0 + 1)
    if shifts * len(template) > 500_000:
        return None
    best: tuple[tuple[int, int, int], dict[str, Any]] | None = None
    template_cells = tuple(template)
    for dy in range(dy0, dy1 + 1):
        for dx in range(dx0, dx1 + 1):
            hits = 0
            for x, y in template_cells:
                if (x + dx, y + dy) in component:
                    hits += 1
            if not hits:
                continue
            key = (hits, -(abs(dx) + abs(dy)), -(dx * dx + dy * dy))
            if best is None or key > best[0]:
                best = (key, {"dx": dx, "dy": dy, "hits": hits})
    if best is None:
        return None
    result = best[1]
    result.update(
        obs=len(component),
        tpl=len(template),
        obs_cov=result["hits"] / len(component),
        tpl_cov=result["hits"] / len(template),
    )
    return result


def _align_mask_components(
    mask: set[tuple[int, int]], template: set[tuple[int, int]], template_parts: list[set[tuple[int, int]]]
) -> list[dict[str, Any]] | None:
    parts = [part for part in _connected_components(mask) if len(part) >= CANVAS_FOREGROUND_MIN_CELLS]
    if not parts:
        # No localized component remains after strong lighting overlap: retain
        # a conservative static reading only when every observed cell belongs
        # to the baseline silhouette at its original position.
        if mask and mask <= template:
            return [{"dx": 0, "dy": 0, "hits": len(mask), "obs": len(mask), "tpl": len(template),
                     "obs_cov": 1.0, "tpl_cov": len(mask) / len(template)}]
        return None
    # Assign observed components one-to-one against baseline structure so a
    # lighting-eroded fragment cannot steal another object's template. The
    # assignment also records departure/arrival: a translated component is
    # only accepted for a baseline part that is not already represented at
    # its original position in the same frame.
    pairs: list[tuple[tuple[float, float, int, int, int], int, int, dict[str, Any]]] = []
    part_candidates: list[list[dict[str, Any]]] = []
    for part_index, part in enumerate(parts):
        candidates: list[dict[str, Any]] = []
        for base_index, baseline in enumerate(template_parts):
            aligned = _align_component(part, baseline)
            if aligned is None:
                continue
            candidates.append(aligned)
            pairs.append((_alignment_rank(aligned), part_index, base_index, aligned))
        part_candidates.append(candidates)
    pairs.sort(key=lambda item: (item[0], -item[1], -item[2]), reverse=True)
    assigned_parts: dict[int, dict[str, Any]] = {}
    assigned_bases: dict[int, dict[str, Any]] = {}
    for _, part_index, base_index, aligned in pairs:
        if part_index in assigned_parts or base_index in assigned_bases:
            continue
        if aligned["obs_cov"] < CANVAS_FOREGROUND_MATCH_RATIO:
            continue
        assigned_parts[part_index] = aligned
        assigned_bases[base_index] = aligned
    for part_index, candidates in enumerate(part_candidates):
        if part_index in assigned_parts:
            continue
        if not any(item["obs_cov"] >= CANVAS_FOREGROUND_MATCH_RATIO for item in candidates):
            return None
        # A split fragment of a baseline part that is already assigned at its
        # original static position is occlusion, not extra motion.
        part = parts[part_index]
        if not any(
            aligned["dx"] == 0 and aligned["dy"] == 0 and part <= template_parts[base_index]
            for base_index, aligned in assigned_bases.items()
        ):
            return None
    return list(assigned_parts.values())


def _phase_foreground_evidence(
    frames: list[list[int]], template: set[tuple[int, int]], template_parts: list[set[tuple[int, int]]]
) -> dict[str, Any]:
    if len(frames) < 2 or not template or not template_parts:
        return {"identified": False, "range": 0.0, "min_cells": 0, "max_cells": 0, "confident": False}
    masks: list[set[tuple[int, int]]] = []
    counts: list[int] = []
    for frame in frames:
        mask = _foreground_mask(frame)
        if mask is None:
            return {"identified": False, "range": 0.0, "min_cells": 0, "max_cells": 0, "confident": False}
        masks.append(mask)
        counts.append(len(mask))
    if min(counts) < CANVAS_FOREGROUND_MIN_CELLS:
        return {"identified": False, "range": 0.0, "min_cells": min(counts),
                "max_cells": max(counts), "confident": False}
    alignments: list[dict[str, Any]] = []
    for mask in masks:
        aligned = _align_mask_components(mask, template, template_parts)
        if aligned is None:
            return {"identified": False, "range": 0.0, "min_cells": min(counts),
                    "max_cells": max(counts), "confident": False}
        alignments.extend(aligned)
    xs = [item["dx"] for item in alignments]
    ys = [item["dy"] for item in alignments]
    extent = max(max(xs) - min(xs), max(ys) - min(ys)) if alignments else 0.0
    return {
        "identified": True,
        "range": float(extent),
        "min_cells": min(counts),
        "max_cells": max(counts),
        "confident": all(item["tpl_cov"] >= CANVAS_FOREGROUND_TEMPLATE_RATIO for item in alignments),
    }


def _foreground_evidence(frames: list[list[int]]) -> dict[str, Any]:
    """Shape-registered green foreground extent across a standalone window."""
    if len(frames) < 2:
        return {"identified": False, "range": 0.0, "min_cells": 0, "max_cells": 0}
    masks = [_foreground_mask(frame) for frame in frames]
    if any(mask is None for mask in masks):
        return {"identified": False, "range": 0.0, "min_cells": 0, "max_cells": 0}
    template = masks[0]
    assert template is not None
    counts = [len(mask) for mask in masks if mask is not None]
    if len(template) < CANVAS_FOREGROUND_MIN_CELLS or min(counts) < CANVAS_FOREGROUND_MIN_CELLS:
        return {"identified": False, "range": 0.0,
                "min_cells": min(counts), "max_cells": max(counts)}
    evidence = _phase_foreground_evidence(frames, template, _connected_components(template))
    return {
        "identified": evidence["identified"],
        "range": evidence["range"],
        "min_cells": evidence["min_cells"],
        "max_cells": evidence["max_cells"],
    }


def _save_shot(page: Any, target: Path, shot_dir: Path | None, name: str) -> None:
    if shot_dir is None:
        return
    try:
        shot_dir.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(shot_dir / f"{target.stem}-{name}.png"))
    except Exception:  # noqa: BLE001, S110 - evidence shot is best-effort only
        pass


def _trace_validate(trace: Any) -> tuple[str, list[dict[str, Any]] | None]:
    """Validate a supported Canvas2D trace frame and return actor draw ops."""
    if not isinstance(trace, dict):
        return "missing", None
    if not trace.get("available"):
        return "missing", None
    if trace.get("malformed"):
        return "malformed", None
    unsupported = trace.get("unsupported")
    if not isinstance(unsupported, list):
        return "malformed", None
    reset_count = trace.get("reset_count", 0)
    if (not isinstance(reset_count, (int, float)) or isinstance(reset_count, bool)
            or reset_count != reset_count or reset_count < 0 or abs(reset_count) > 1e9):
        return "malformed", None
    if unsupported or reset_count > 0:
        return "unsupported", None
    frame_id = trace.get("frame_id")
    draw_count = trace.get("draw_count")
    if not isinstance(frame_id, (int, float)) or isinstance(frame_id, bool) or frame_id <= 0:
        return "no_frame", None
    if not isinstance(draw_count, (int, float)) or isinstance(draw_count, bool) or draw_count <= 0:
        return "no_frame", None
    ops = trace.get("ops")
    if not isinstance(ops, list) or len(ops) > 512:
        return "malformed", None
    actors: list[dict[str, Any]] = []
    for op in ops:
        if not isinstance(op, dict):
            return "malformed", None
        kind = op.get("kind")
        if kind not in {"fillRect", "strokeRect", "fill", "stroke"}:
            return "malformed", None
        local = op.get("local")
        center = op.get("center")
        if (not isinstance(local, (list, tuple)) or len(local) != 3
                or not isinstance(center, (list, tuple)) or len(center) != 2):
            return "malformed", None
        if not all(isinstance(value, (int, float)) and not isinstance(value, bool)
                   and value == value and abs(value) < 1e9
                   for value in (*local, *center)):
            return "malformed", None
        gradient = op.get("gradient", False)
        if not isinstance(gradient, bool):
            return "malformed", None
        rgba = op.get("rgba")
        if gradient:
            if rgba is not None and not isinstance(rgba, (list, tuple)):
                return "malformed", None
            continue
        if not isinstance(rgba, (list, tuple)) or len(rgba) != 4:
            return "malformed", None
        if not all(isinstance(value, (int, float)) and not isinstance(value, bool)
                   and value == value and abs(value) < 1e9 for value in rgba):
            return "malformed", None
        if not (0 <= rgba[3] <= 1):
            return "malformed", None
        rgb = (int(round(rgba[0])), int(round(rgba[1])), int(round(rgba[2])))
        if abs(rgba[3] - 1.0) > 1e-6 or rgb not in CANVAS_ACTOR_RGB:
            continue
        actors.append({
            "kind": kind, "rgba": [rgb[0], rgb[1], rgb[2], 1.0],
            "local": [float(local[0]), float(local[1]), int(round(local[2]))],
            "center": [float(center[0]), float(center[1])],
        })
    return "ok", actors


def _trace_signature(op: dict[str, Any]) -> tuple[str, float, float, int]:
    kind, local = op["kind"], op["local"]
    return (str(kind), round(float(local[0]), 2), round(float(local[1]), 2), int(local[2]))


def _trace_match_ops(
    ops: list[dict[str, Any]], baseline: list[dict[str, Any]]
) -> dict[int, tuple[float, float]] | None:
    if len(ops) != len(baseline):
        return None
    used: set[int] = set()
    offsets: dict[int, tuple[float, float]] = {}
    for base_index, base in enumerate(baseline):
        sig = _trace_signature(base)
        best: tuple[float, int, float, float] | None = None
        for op_index, op in enumerate(ops):
            if op_index in used or _trace_signature(op) != sig:
                continue
            dx = op["center"][0] - base["center"][0]
            dy = op["center"][1] - base["center"][1]
            distance = dx * dx + dy * dy
            if best is None or distance < best[0]:
                best = (distance, op_index, dx, dy)
        if best is None:
            return None
        used.add(best[1])
        offsets[base_index] = (best[2], best[3])
    if len(used) != len(ops):
        return None
    return offsets


def _trace_with_auxiliary_context(trace: Any, auxiliary_state: dict[str, Any] | None) -> Any:
    """Attach permanent unsupported evidence when an auxiliary browsing context
    was observed in the trace-owned Playwright BrowserContext."""
    if not auxiliary_state:
        return trace
    seen = bool(auxiliary_state.get("seen"))
    observer_error = bool(auxiliary_state.get("observer_error"))
    if not seen and not observer_error:
        return trace
    code = "nested_realm_uninstrumented" if seen else "auxiliary_realm_observer_unavailable"
    if isinstance(trace, dict):
        updated = dict(trace)
        existing = updated.get("unsupported")
        if isinstance(existing, list):
            codes = list(existing)
            if code not in codes:
                codes.append(code)
        else:
            codes = [code]
        updated["unsupported"] = codes
        return updated
    return trace


def _trace_phase_evidence(
    traces: list[Any], baseline: list[dict[str, Any]] | None = None,
    *, auxiliary_state: dict[str, Any] | None = None
) -> dict[str, Any]:
    if not isinstance(traces, list) or not traces:
        return {"identified": False, "status": "missing", "range": 0.0,
                "base_ops": None, "actor_ops": 0}
    parsed: list[list[dict[str, Any]]] = []
    for trace in traces:
        status, ops = _trace_validate(_trace_with_auxiliary_context(trace, auxiliary_state))
        if status != "ok" or ops is None:
            return {"identified": False, "status": status, "range": 0.0,
                    "base_ops": baseline, "actor_ops": 0}
        parsed.append(ops)
    if baseline is None:
        baseline = parsed[0]
    if not baseline:
        return {"identified": False, "status": "no_actor", "range": 0.0,
                "base_ops": None, "actor_ops": 0}
    offsets: list[list[tuple[float, float]]] = [[] for _ in baseline]
    for ops in parsed:
        matched = _trace_match_ops(ops, baseline)
        if matched is None:
            return {"identified": False, "status": "mismatch", "range": 0.0,
                    "base_ops": baseline, "actor_ops": len(baseline)}
        for index, offset in matched.items():
            offsets[index].append(offset)
    extent_px = 0.0
    for values in offsets:
        xs = [0.0] + [value[0] for value in values]
        ys = [0.0] + [value[1] for value in values]
        extent_px = max(extent_px, max(xs) - min(xs), max(ys) - min(ys))
    return {
        "identified": True, "status": "ok",
        "range": extent_px / CANVAS_TRACE_CELL_PX,
        "base_ops": baseline, "actor_ops": len(baseline),
    }


def _sample_canvas(
    page: Any, canvas: Any, count: int, step_ms: int
) -> list[tuple[list[int], Any]]:
    values: list[tuple[list[int], Any]] = []
    for index in range(count):
        if index:
            page.wait_for_timeout(step_ms)
        frame = canvas.evaluate(_CANVAS_DOWNSAMPLE_JS)
        trace = canvas.evaluate(_CANVAS_TRACE_READ_JS)
        values.append((frame, trace))
    return values


def check_ogre(path: str | Path, shot_dir: str | Path | None = None) -> dict[str, Any]:
    """Check a self-contained ogre scene: torch animation and toggleable patrol.

    Sampling runs on one page in real time, so both requestAnimationFrame scenes
    and pure CSS animations are observed the way a user sees them.
    """
    target = _resolve(path)
    if not target.is_file():
        return _result(False, "missing_artifact", path=str(target))
    sync_playwright = _playwright()
    if sync_playwright is None:
        return _result(False, "browser_unavailable", path=str(target))
    url = target.as_uri()
    shots = _resolve(shot_dir) if shot_dir else None
    issues: list[dict[str, str]] = []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            auxiliary_state: dict[str, Any] = {"seen": False, "observer_error": False}
            page = _new_page(browser, url, issues, canvas_trace=True,
                             auxiliary_state=auxiliary_state)
            details: dict[str, Any] = {"path": str(target)}
            button = _toggle(page, "patrol")
            if button is None:
                return _result(False, "patrol_control_missing", **details)
            button.wait_for(state="visible", timeout=2_500)
            # V131-P2: a scene may legitimately start with patrol ON — normalize to OFF
            # before the idle baseline, or the movement is read backwards.
            if _toggle_state(button) is True:
                button.click()
                page.wait_for_timeout(300)
            visual = page.locator("canvas, svg").first
            if not visual.count():
                return _result(False, "no_visual", **details)
            visual.wait_for(state="visible", timeout=2_500)

            # V131-P2: the ogre DOM node exists only in SVG scenes; a canvas scene
            # draws it into the canvas and needs the frame-diff metric instead.
            ogre = page.evaluate_handle(_OGRE_PICK_JS).as_element()
            is_canvas = visual.evaluate("(el) => el.tagName") == "CANVAS"
            if not is_canvas:
                if ogre is None:
                    _save_shot(page, target, shots, "no-ogre")
                    return _result(False, "ogre_element_not_found", **details, issues=issues)
                idle = _sample(page, lambda: ogre.evaluate(_OGRE_POSITION_JS), 4, 250)
                idle_range = _position_range(idle)
                details.update(mode="svg-element", idle_range=round(idle_range, 2))

                flame = page.locator("[id*=fl i], [id*=torch i], [class*=flame i], [class*=torch i]")
                if flame.count():
                    count = min(flame.count(), 8)
                    first = [flame.nth(index).evaluate(_TORCH_SIGNATURE_JS) for index in range(count)]
                    page.wait_for_timeout(400)
                    second = [flame.nth(index).evaluate(_TORCH_SIGNATURE_JS) for index in range(count)]
                    torch_moved = any(a != b for a, b in zip(first, second))
                else:
                    before = _visual_shot(page)
                    page.wait_for_timeout(400)
                    torch_moved = before is not None and before != _visual_shot(page)
                if not torch_moved:
                    _save_shot(page, target, shots, "torch-static")
                    return _result(False, "torch_static", **details, issues=issues)

                button.click()
                page.wait_for_timeout(300)
                patrol = _sample(page, lambda: ogre.evaluate(_OGRE_POSITION_JS), 5, 400)
                patrol_range = _position_range(patrol)
                details.update(patrol_range=round(patrol_range, 2))
                _save_shot(page, target, shots, "patrol")
                if patrol_range <= max(20.0, 2 * idle_range + 8):
                    _save_shot(page, target, shots, "patrol-static")
                    return _result(False, "patrol_static", **details, issues=issues)

                button.click()
                # V131-P2: "stopped" means at rest — a walk-back-to-post ease is a legitimate
                # stop, so the resting state is sampled after the settling window.
                page.wait_for_timeout(PATROL_SETTLE_MS)
                stopped = _sample(page, lambda: ogre.evaluate(_OGRE_POSITION_JS), 5, 400)
                stopped_range = _position_range(stopped)
                details.update(stopped_range=round(stopped_range, 2))
                if stopped_range > max(20.0, 2 * idle_range + 8):
                    return _result(False, "patrol_not_stopped", **details, issues=issues)
            elif is_canvas:
                canvas = visual
                idle_samples = _sample_canvas(page, canvas, 4, CANVAS_SAMPLE_MS)
                _refresh_auxiliary_state(auxiliary_state)
                idle_frames = [frame for frame, _ in idle_samples]
                idle_traces = [trace for _, trace in idle_samples]
                idle_diff, idle_cells = _pair_metrics(idle_frames)
                idle_window_diff, idle_window_cells = _window_metrics(idle_frames)
                idle_masks = [_foreground_mask(frame) for frame in idle_frames]
                if any(mask is None for mask in idle_masks):
                    idle_template: set[tuple[int, int]] = set()
                else:
                    idle_template = set().union(*idle_masks) if idle_masks else set()
                idle_parts = _connected_components(idle_template) if idle_template else []
                idle_foreground = _phase_foreground_evidence(idle_frames, idle_template, idle_parts)
                idle_trace = _trace_phase_evidence(idle_traces, auxiliary_state=auxiliary_state)
                details.update(mode="canvas-frames", idle_diff=round(idle_diff, 2),
                               idle_cells=round(idle_cells, 2),
                               idle_window_diff=round(idle_window_diff, 2),
                               idle_window_cells=round(idle_window_cells, 2),
                               idle_foreground_identified=idle_foreground["identified"],
                               idle_foreground_cells=idle_foreground["min_cells"],
                               idle_foreground_range=round(idle_foreground["range"], 2),
                               idle_trace_status=idle_trace["status"],
                               idle_trace_actor_ops=idle_trace["actor_ops"],
                               idle_trace_range=round(idle_trace["range"], 2))
                if idle_diff <= 0 and idle_cells <= 0:
                    _save_shot(page, target, shots, "torch-static")
                    return _result(False, "torch_static", **details, issues=issues)
                if not idle_trace["identified"]:
                    _save_shot(page, target, shots, "patrol-unverified")
                    return _result(False, "patrol_unverified", **details, issues=issues)

                button.click()
                page.wait_for_timeout(300)
                patrol_samples = _sample_canvas(page, canvas, 4, CANVAS_SAMPLE_MS)
                _refresh_auxiliary_state(auxiliary_state)
                patrol_frames = [frame for frame, _ in patrol_samples]
                patrol_traces = [trace for _, trace in patrol_samples]
                patrol_diff, patrol_cells = _pair_metrics(patrol_frames)
                patrol_window_diff, patrol_window_cells = _window_metrics(patrol_frames)
                patrol_foreground = _phase_foreground_evidence(patrol_frames, idle_template, idle_parts)
                foreground_shift_limit = max(CANVAS_FOREGROUND_MIN_SHIFT, 2 * idle_foreground["range"])
                patrol_trace = _trace_phase_evidence(patrol_traces, idle_trace["base_ops"],
                                                    auxiliary_state=auxiliary_state)
                trace_shift_limit = max(CANVAS_TRACE_MIN_SHIFT, 2 * idle_trace["range"])
                details.update(patrol_diff=round(patrol_diff, 2), patrol_cells=round(patrol_cells, 2),
                               patrol_window_diff=round(patrol_window_diff, 2),
                               patrol_window_cells=round(patrol_window_cells, 2),
                               patrol_foreground_identified=patrol_foreground["identified"],
                               patrol_foreground_cells=patrol_foreground["min_cells"],
                               patrol_foreground_range=round(patrol_foreground["range"], 2),
                               foreground_shift_limit=round(foreground_shift_limit, 2),
                               patrol_trace_status=patrol_trace["status"],
                               patrol_trace_actor_ops=patrol_trace["actor_ops"],
                               patrol_trace_range=round(patrol_trace["range"], 2),
                               trace_shift_limit=round(trace_shift_limit, 2))
                _save_shot(page, target, shots, "patrol")
                if not patrol_trace["identified"]:
                    _save_shot(page, target, shots, "patrol-unverified")
                    return _result(False, "patrol_unverified", **details, issues=issues)
                if patrol_trace["range"] <= trace_shift_limit:
                    _save_shot(page, target, shots, "patrol-static")
                    return _result(False, "patrol_static", **details, issues=issues)

                button.click()
                # V131-P2: same settling window for canvas scenes (the ogre may walk
                # back to its post before coming to rest).
                page.wait_for_timeout(PATROL_SETTLE_MS)
                stopped_samples = _sample_canvas(page, canvas, 4, CANVAS_SAMPLE_MS)
                _refresh_auxiliary_state(auxiliary_state)
                stopped_frames = [frame for frame, _ in stopped_samples]
                stopped_traces = [trace for _, trace in stopped_samples]
                stopped_diff, stopped_cells = _pair_metrics(stopped_frames)
                stopped_window_diff, stopped_window_cells = _window_metrics(stopped_frames)
                stopped_foreground = _phase_foreground_evidence(stopped_frames, idle_template, idle_parts)
                stopped_trace = _trace_phase_evidence(stopped_traces, idle_trace["base_ops"],
                                                     auxiliary_state=auxiliary_state)
                details.update(stopped_diff=round(stopped_diff, 2),
                               stopped_cells=round(stopped_cells, 2),
                               stopped_window_diff=round(stopped_window_diff, 2),
                               stopped_window_cells=round(stopped_window_cells, 2),
                               stopped_foreground_identified=stopped_foreground["identified"],
                               stopped_foreground_cells=stopped_foreground["min_cells"],
                               stopped_foreground_range=round(stopped_foreground["range"], 2),
                               stopped_trace_status=stopped_trace["status"],
                               stopped_trace_actor_ops=stopped_trace["actor_ops"],
                               stopped_trace_range=round(stopped_trace["range"], 2))
                if not stopped_trace["identified"]:
                    return _result(False, "patrol_unverified", **details, issues=issues)
                if stopped_trace["range"] > trace_shift_limit:
                    return _result(False, "patrol_not_stopped", **details, issues=issues)

            if issues:
                return _result(False, "page_errors", **details, issues=issues)
            _refresh_auxiliary_state(auxiliary_state)
            if auxiliary_state.get("seen") or auxiliary_state.get("observer_error"):
                # Auxiliary page lifecycle was observed after the last trace
                # sample; retain permanent unsupported evidence rather than ok.
                code = ("nested_realm_uninstrumented"
                        if auxiliary_state.get("seen") else "auxiliary_realm_observer_unavailable")
                details.update(patrol_trace_status="unsupported",
                               patrol_trace_actor_ops=0, patrol_trace_range=0.0,
                               auxiliary_context_unsupported=code)
                return _result(False, "patrol_unverified", **details, issues=issues)
            return _result(True, "ok", **details, torch_moved=True, patrol_moved=True, patrol_stopped=True)
    except Exception as exc:  # noqa: BLE001 - browser/runtime failure is an environment result
        return _result(False, "browser_error", path=str(target), error=f"{type(exc).__name__}: {exc}")


def _visual_shot(page: Any) -> bytes | None:
    visual = page.locator("canvas, svg").first
    if visual.count():
        try:
            visual.wait_for(state="visible", timeout=2_500)
            if visual.evaluate("(el) => el.tagName") == "CANVAS":
                return visual.evaluate("(el) => el.toDataURL()").encode("utf-8")
            return visual.screenshot(type="png")
        except Exception:  # noqa: BLE001, S110 - fall back to a full-page frame
            pass
    try:
        return page.screenshot(type="png")
    except Exception:  # noqa: BLE001 - no frame means the caller reports no_visual
        return None


def _theme_state(page: Any) -> dict[str, Any]:
    return page.evaluate(
        """() => {
          const el = document.querySelector('canvas');
          if (!el) return {missing: true};
          const ctx = el.getContext('2d');
          const points = [[.1,.1],[.9,.1],[.1,.9],[.9,.9],[.5,.5]];
          return {
            body: getComputedStyle(document.body).backgroundColor,
            canvas: getComputedStyle(el).backgroundColor,
            border: getComputedStyle(el).borderColor,
            pixels: points.map(([x, y]) => Array.from(ctx.getImageData(
              Math.max(0, Math.floor(el.width * x)), Math.max(0, Math.floor(el.height * y)), 1, 1).data))
          };
        }"""
    )


def _theme_changed(before: dict[str, Any], after: dict[str, Any]) -> bool:
    if before.get("missing") or after.get("missing"):
        return False
    if any(before.get(key) != after.get(key) for key in ("body", "canvas", "border")):
        return True
    changed = sum(1 for left, right in zip(before.get("pixels", []), after.get("pixels", [])) if left != right)
    return changed >= 3


def check_clock(path: str | Path, shot_dir: str | Path | None = None) -> dict[str, Any]:
    """Check a Canvas clock: numerals 1-12, sub-second hand movement and theme toggle."""
    target = _resolve(path)
    if not target.is_file():
        return _result(False, "missing_artifact", path=str(target))
    sync_playwright = _playwright()
    if sync_playwright is None:
        return _result(False, "browser_unavailable", path=str(target))
    url = target.as_uri()
    shots = _resolve(shot_dir) if shot_dir else None
    issues: list[dict[str, str]] = []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = _new_page(browser, url, issues, numerals=True)
            details: dict[str, Any] = {"path": str(target)}
            canvas = page.locator("canvas").first
            if not canvas.count():
                return _result(False, "no_visual", **details)
            canvas.wait_for(state="visible", timeout=2_500)
            button = _toggle(page, "theme|dark|light|mode")
            if button is None:
                return _result(False, "theme_control_missing", **details)

            images = _sample(page, lambda: canvas.evaluate("(el) => el.toDataURL()"), 6, 200)
            changes = sum(1 for a, b in pairwise(images) if a != b)
            details.update(frame_changes=changes)
            if changes < 3 or images[0] == images[-1]:
                _save_shot(page, target, shots, "movement-static")
                return _result(False, "movement_static", **details, issues=issues)

            numerals = page.evaluate("Array.from(window.__clockNumerals || [])")
            if not {str(number) for number in range(1, 13)}.issubset(set(numerals)):
                _save_shot(page, target, shots, "numerals-missing")
                return _result(False, "numerals_missing", **details, numerals=numerals, issues=issues)

            old_theme = _theme_state(page)
            button.click()
            page.wait_for_timeout(500)
            changed = _theme_changed(old_theme, _theme_state(page))
            if not changed:
                _save_shot(page, target, shots, "theme-static")
                return _result(False, "theme_static", **details, numerals=numerals, issues=issues)
            _save_shot(page, target, shots, "themed")
            if issues:
                return _result(False, "page_errors", **details, issues=issues)
            return _result(True, "ok", **details, numerals=numerals, movement=True, theme=True)
    except Exception as exc:  # noqa: BLE001
        return _result(False, "browser_error", path=str(target), error=f"{type(exc).__name__}: {exc}")


def _code_edit() -> Any:
    """EDIT-01 lives in its own module; import it lazily to keep CAN checks standalone."""
    try:
        from checks import code_edit  # type: ignore[import-not-found]
    except ImportError:
        import code_edit  # type: ignore[no-redef]
    return code_edit


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def check_artifact(scenario: str, path: str | Path, shot_dir: str | Path | None = None) -> dict[str, Any]:
    key = scenario_for(scenario)
    if key == "EDIT-01":
        target = Path(path).expanduser().absolute()
        case = target.parent.parent if target.parent.name == "work" else target.parent
        return _code_edit().check_case(case)
    if key == "CAN-01":
        return check_svg(path)
    if key == "CAN-02":
        return check_ogre(path, shot_dir)
    if key == "CAN-03":
        return check_clock(path, shot_dir)
    return _result(False, "unsupported_scenario", scenario=key)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not path.is_file():
        return rows
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


_SECRET_KEYS = re.compile(r"(?:key|token|secret|password|passwd|credential|authorization)", re.IGNORECASE)


def redact_metadata(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: ("[redacted]" if _SECRET_KEYS.search(str(key)) else redact_metadata(item))
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact_metadata(item) for item in value]
    return value


def _case_metadata(case: Path) -> dict[str, Any]:
    meta_path = case / "run.json"
    if not meta_path.is_file():
        return {}
    try:
        value = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return redact_metadata(value) if isinstance(value, dict) else {}


def _default_asset(scenario: str) -> str:
    return load_manifest()["scenarios"][scenario]["asset"]


def find_artifact(case: Path, scenario: str) -> Path:
    """Find the expected file, or any SVG for the filename-free CAN-01 prompt."""
    if scenario == "EDIT-01":
        # The artifact is the whole workdir check (tests + diff guard); calc.py is
        # reported as the edited file so the journal keeps a stable path and sha256.
        return case / "work" / "calc.py"
    expected = case / "work" / _default_asset(scenario)
    if expected.is_file():
        return expected
    if scenario == "CAN-01":
        candidates = sorted((case / "work").glob("*.svg"))
        if candidates:
            return candidates[0]
    return expected


def collect_case(case: str | Path, scenario: str | None = None,
                 artifact: str | Path | None = None,
                 shot_dir: str | Path | None = None) -> dict[str, Any]:
    """Collect CLI, stop reason, artifact check and spend from one run directory."""
    case_dir = _resolve(case)
    meta = _case_metadata(case_dir)
    key = scenario_for(scenario or str(meta.get("scenario") or ""))
    events = _read_jsonl(case_dir / "events.jsonl")
    journal = [row for path in sorted(case_dir.glob("sessions/*/session.jsonl"))
               for row in _read_jsonl(path)]

    final = next((row.get("item", {}) for row in reversed(events)
                  if isinstance(row.get("item"), dict) and row["item"].get("id") == "final"), {})
    error_event = next((row for row in reversed(events) if row.get("type") == "error"), {})
    usage: dict[str, Any] = {}
    for row in reversed(events):
        if row.get("type") in {"turn.completed", "turn.failed"} and isinstance(row.get("usage"), dict):
            usage = row["usage"]
            break
    protocol_errors = [
        {"step": row.get("step"), "error": str(row.get("error", ""))[:500]}
        for row in journal if row.get("kind") == "protocol_error"
    ]
    # P1: empty replies are a separate class; they never count in K2 but are visible here.
    empty_replies = [{"step": row.get("step"), "code": row.get("code"),
                      "finish_reason": row.get("finish_reason"), "response_id": row.get("response_id")}
                     for row in journal if row.get("kind") == "empty_reply"]
    successful_tools = sorted({str(row["tool"]) for row in journal
                               if row.get("ok") and row.get("tool")})
    if key == "EDIT-01":
        # Inspect the case before opening the edited file, including for a fresh report.
        artifact_path = find_artifact(case_dir, key)
        check = _code_edit().check_case(case_dir)
        guard = check["details"].get("diff_guard") or {}
        has_artifact = guard.get("passed") is True and not artifact_path.is_symlink() and artifact_path.is_file()
    else:
        artifact_path = _resolve(artifact) if artifact else find_artifact(case_dir, key)
        has_artifact = artifact_path.is_file()
        check = (check_artifact(key, artifact_path, shot_dir) if has_artifact
                 else _result(False, "missing_artifact", path=str(artifact_path)))
    artifact_sha = sha256_file(artifact_path) if has_artifact else None

    cli = {
        "exit_code": final.get("exit_code"),
        "stop_reason": final.get("stop_reason"),
        "partial": final.get("partial"),
        "summary": final.get("summary") or final.get("text"),
        "limitations": final.get("limitations"),
        "protocol_errors": len(protocol_errors),
        "protocol_details": protocol_errors,
        "empty_replies": len(empty_replies),
        "empty_reply_details": empty_replies,
        "successful_tools": successful_tools,
        "resume_command": final.get("resume_command"),
    }
    if cli["exit_code"] is None and error_event:
        # A startup failure (for example HTTP 429 on the catalog route) ends the run
        # before any final item exists; keep the exit code and the reason it carries.
        cli.update(
            exit_code=error_event.get("exit_code"),
            stop_reason=error_event.get("message") or "error",
            partial=True,
            summary=error_event.get("detail") or error_event.get("message"),
        )
    spend = {
        "steps": usage.get("steps"),
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "unknown_usage_calls": usage.get("unknown_usage_calls"),
        "usage_known": usage.get("usage_known"),
        "usd": usage.get("usd"),
    }
    result = {
        "schema": 1,
        "captured_at": meta.get("captured_at"),
        "sha": meta.get("sha"),
        "version": meta.get("version"),
        "scenario": key,
        "profile": meta.get("profile"),
        "variant": meta.get("variant"),
        "flags": meta.get("flags"),
        "limits": meta.get("limits"),
        "prompt_sha256": meta.get("prompt_sha256"),
        "cli": cli,
        "stop_reason": cli["stop_reason"],
        "artifact": {
            "path": str(artifact_path),
            "sha256": artifact_sha,
            "bytes": artifact_path.stat().st_size if has_artifact else None,
        },
        "artifact_check": check,
        "spend": spend,
    }
    if key == "EDIT-01":
        # Additive fields only: the CAN journal keeps its exact schema and rendering.
        edit_meta = _read_json_object(case_dir / "code_edit.json")
        details = check.get("details")
        if not isinstance(details, dict):
            details = {}
        result.update(
            sandbox=details.get("sandbox") or edit_meta.get("sandbox"),
            attempts=details.get("attempts", edit_meta.get("attempts")),
            tests_initial=details.get("tests_initial", edit_meta.get("tests_initial")),
            tests_final=details.get("tests_final", edit_meta.get("tests_final")),
            diff_guard=details.get("diff_guard", edit_meta.get("diff_guard")),
            edit={
                "scenario": "EDIT-01",
                "sandbox": edit_meta.get("sandbox"),
                "attempts": edit_meta.get("attempts"),
                "tests_initial": edit_meta.get("tests_initial"),
                "tests_final": edit_meta.get("tests_final"),
                "diff_guard": edit_meta.get("diff_guard"),
                "follow_up": edit_meta.get("follow_up"),
                "prepared": edit_meta.get("prepared"),
                "passed": edit_meta.get("passed"),
                "reason": edit_meta.get("reason"),
            },
        )
    return result


def render_report(result: dict[str, Any]) -> str:
    cli = result["cli"]
    check = result["artifact_check"]
    spend = result["spend"]
    line = (
        f"{result['scenario']} profile={result.get('profile')} variant={result.get('variant')} "
        f"sha={result.get('sha')} cli_exit={cli['exit_code']} stop={cli['stop_reason']} "
        f"protocol_errors={cli['protocol_errors']} empty_replies={cli.get('empty_replies', 0)} "
        f"artifact={'ok' if check['passed'] else check['reason']} "
        f"steps={spend['steps']} tokens={spend['input_tokens']}/{spend['output_tokens']} "
        f"unknown={spend['unknown_usage_calls']} usd={spend['usd']}"
    )
    if "attempts" in result:
        guard = result.get("diff_guard") or {}
        line += (f" attempts={result.get('attempts')} sandbox={result.get('sandbox')} "
                 f"diff_guard={'ok' if guard.get('passed') else guard.get('reason', 'missing')}")
    return line


SUMMARY_FIELDS = (
    "case", "sha", "scenario", "profile", "variant", "captured_at", "cli_exit", "stop_reason",
    "protocol_errors", "empty_replies", "artifact_passed", "artifact_reason", "steps", "input_tokens",
    "output_tokens", "unknown_usage_calls",
)


def _summary_row(case_name: str, result: dict[str, Any]) -> dict[str, Any]:
    cli = result.get("cli") if isinstance(result.get("cli"), dict) else {}
    spend = result.get("spend") if isinstance(result.get("spend"), dict) else {}
    check = result.get("artifact_check") if isinstance(result.get("artifact_check"), dict) else {}
    return {
        "case": case_name,
        "sha": result.get("sha"),
        "scenario": result.get("scenario"),
        "profile": result.get("profile"),
        "variant": result.get("variant"),
        "captured_at": result.get("captured_at"),
        "cli_exit": cli.get("exit_code"),
        "stop_reason": result.get("stop_reason") or cli.get("stop_reason"),
        "protocol_errors": cli.get("protocol_errors"),
        # Legacy captures (v0.1.2 result.json) predate the counter: the empty_reply class
        # did not exist, so an absent key means zero, not unknown.
        "empty_replies": cli.get("empty_replies", 0),
        "artifact_passed": check.get("passed"),
        "artifact_reason": check.get("reason"),
        "steps": spend.get("steps"),
        "input_tokens": spend.get("input_tokens"),
        "output_tokens": spend.get("output_tokens"),
        "unknown_usage_calls": spend.get("unknown_usage_calls"),
    }


def _empty_row(case_name: str, marker: str) -> dict[str, Any]:
    row: dict[str, Any] = {field: None for field in SUMMARY_FIELDS}
    row.update(case=case_name, stop_reason=marker)
    return row


def collect_summary(root: str | Path) -> dict[str, Any]:
    """Collect one journal row per case directory from `result.json` only."""
    root_dir = _resolve(root)
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    if not root_dir.is_dir():
        return {"root": str(root_dir), "rows": [], "errors": [{"case": "", "error": "missing_root"}]}
    for case_dir in sorted((path for path in root_dir.iterdir() if path.is_dir()), key=lambda p: p.name):
        result_path = case_dir / "result.json"
        if not result_path.is_file():
            rows.append(_empty_row(case_dir.name, "missing_result"))
            continue
        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append({"case": case_dir.name, "error": f"{type(exc).__name__}: {exc}"})
            rows.append(_empty_row(case_dir.name, "unreadable_result"))
            continue
        if not isinstance(result, dict):
            errors.append({"case": case_dir.name, "error": "result.json is not an object"})
            rows.append(_empty_row(case_dir.name, "unreadable_result"))
            continue
        rows.append(_summary_row(case_dir.name, result))
    rows.sort(key=lambda row: (row.get("captured_at") or "", row.get("case") or ""))
    return {"root": str(root_dir), "rows": rows, "errors": errors}


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def render_summary(summary: dict[str, Any]) -> str:
    lines = ["| " + " | ".join(SUMMARY_FIELDS) + " |",
             "|" + "|".join("---" for _ in SUMMARY_FIELDS) + "|"]
    for row in summary["rows"]:
        lines.append("| " + " | ".join(_cell(row.get(field)) for field in SUMMARY_FIELDS) + " |")
    return "\n".join(lines)


MODEL_KEY_ALIASES = frozenset({"SQWIDIX_API_KEY", "HARNESS_API_KEY"})


def _read_model_key(path: Path) -> str:
    """Read `KEY=VALUE` (or a bare key) the same way the harness profile does."""
    try:
        raw = path.expanduser().read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read key file {path}: {exc}") from exc
    if not raw.strip():
        raise ValueError(f"key file {path} is empty")
    found: str | None = None
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        if not sep:
            continue
        if name.strip() in MODEL_KEY_ALIASES:
            found = value.strip().strip("\"'")
            break
    if found:
        return found
    bare = raw.strip()
    if "\n" in bare:
        raise ValueError(f"key file {path} has no SQWIDIX_API_KEY=VALUE line")
    return bare.strip("\"'")


def _health_config(config: str | Path) -> dict[str, Any]:
    """Read the `[model]` route of a profile; raises ValueError for config/key problems."""
    import tomllib

    path = _resolve(config)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"cannot read profile {path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"invalid TOML in {path}: {exc}") from exc
    model = data.get("model")
    if not isinstance(model, dict):
        raise ValueError(f"profile {path} has no [model] section")
    base_url = str(model.get("base_url") or "").rstrip("/")
    if not base_url:
        raise ValueError(f"profile {path} has no [model].base_url")
    key_file = str(model.get("key_file") or "")
    if not key_file:
        raise ValueError(f"profile {path} has no [model].key_file")
    key = _read_model_key(Path(key_file))
    if not key:
        raise ValueError(f"key file {key_file} is empty")
    return {"base_url": base_url, "model": str(model.get("model") or ""), "key_file": key_file, "key": key}


def check_health(config: str | Path, timeout: float = 10.0) -> dict[str, Any]:
    """GET {base_url}/models with the profile key; ok means the provider answered."""
    import urllib.error
    import urllib.request

    route = _health_config(config)
    url = route["base_url"] + "/models"
    request = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {route['key']}", "Content-Type": "application/json"})
    result: dict[str, Any] = {
        "config": str(_resolve(config)), "base_url": route["base_url"], "model": route["model"],
        "url": url, "ok": False, "model_listed": None, "http_status": None, "error": None,
    }
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - profile URL
            status = getattr(response, "status", None) or response.getcode()
            body = response.read(4 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        result.update(http_status=exc.code, error=f"HTTP {exc.code}")
        return result
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result
    result["http_status"] = status
    if status != 200:
        result["error"] = f"HTTP {status}"
        return result
    result["ok"] = True
    try:
        catalog = json.loads(body.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        result["model_listed"] = None
        return result
    ids: list[str] = []
    if isinstance(catalog, dict) and isinstance(catalog.get("data"), list):
        ids = [str(item.get("id")) for item in catalog["data"] if isinstance(item, dict)]
    elif isinstance(catalog, list):
        ids = [str(item.get("id")) for item in catalog if isinstance(item, dict)]
    result["model_listed"] = route["model"] in ids if ids else False
    result["model_count"] = len(ids)
    return result


def run_health(config: str | Path, as_json: bool) -> int:
    try:
        result = check_health(config)
    except ValueError as exc:
        print(f"health: {exc}", file=sys.stderr)
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc), "config": str(config)}, ensure_ascii=False, indent=2))
        return 2
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        listed = "unknown" if result["model_listed"] is None else ("listed" if result["model_listed"] else "not-listed")
        state = "ok" if result["ok"] else f"fail ({result['error']})"
        print(f"health={state} http={result['http_status']} model={result['model']} {listed}")
    return 0 if result["ok"] else 1


def _selftest(browser: bool) -> int:
    rows: list[tuple[str, str, bool, dict[str, Any]]] = []
    for name, scenario, expected in (
        ("pelican-valid.svg", "CAN-01", True),
        ("pelican-invalid.svg", "CAN-01", False),
        ("pelican-wrong-root.svg", "CAN-01", False),
    ):
        result = check_artifact(scenario, FIXTURES / name)
        rows.append((name, scenario, expected, result))
    if browser:
        for name, scenario, expected in (
            ("ogre-valid.html", "CAN-02", True),
            ("ogre-no-torch.html", "CAN-02", False),
            ("ogre-no-patrol.html", "CAN-02", False),
            ("ogre-canvas-valid.html", "CAN-02", True),
            ("ogre-canvas-no-patrol.html", "CAN-02", False),
            ("ogre-patrol-on.html", "CAN-02", True),
            ("ogre-gradient-id.html", "CAN-02", True),
            ("ogre-ease-home.html", "CAN-02", True),
            ("clock-valid.html", "CAN-03", True),
            ("clock-static.html", "CAN-03", False),
            ("clock-no-numerals.html", "CAN-03", False),
        ):
            result = check_artifact(scenario, FIXTURES / name)
            rows.append((name, scenario, expected, result))
    failed = 0
    for name, scenario, expected, result in rows:
        ok = result["passed"] is expected
        failed += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} {scenario} {name}: expected={expected} "
              f"actual={result['passed']} reason={result['reason']}")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reproducible Sqwidix corpus checks")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("manifest", help="print the canonical corpus manifest")
    artifact = sub.add_parser("artifact", help="check one artifact file")
    artifact.add_argument("--scenario", required=True)
    artifact.add_argument("--path", required=True)
    artifact.add_argument("--shot-dir")
    artifact.add_argument("--json", action="store_true")
    report = sub.add_parser("report", help="collect one run directory")
    report.add_argument("--case", required=True)
    report.add_argument("--scenario")
    report.add_argument("--artifact")
    report.add_argument("--shot-dir")
    report.add_argument("--json", action="store_true")
    selftest = sub.add_parser("selftest", help="run positive and negative fixtures")
    selftest.add_argument("--browser", action="store_true")
    summary = sub.add_parser("summary", help="collect the corpus journal from case directories")
    summary.add_argument("--root", required=True)
    summary.add_argument("--json", action="store_true")
    summary.add_argument("--json-out")
    health = sub.add_parser("health", help="check that the profile provider answers")
    health.add_argument("--config", required=True)
    health.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "manifest":
        print(json.dumps(load_manifest(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "artifact":
        result = check_artifact(args.scenario, args.path, args.shot_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else
              f"{result['passed']} {result['reason']}")
        return 0 if result["passed"] else 1
    if args.command == "report":
        try:
            result = collect_case(args.case, args.scenario, args.artifact, args.shot_dir)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else render_report(result))
        return 0
    if args.command == "health":
        return run_health(args.config, args.json)
    if args.command == "summary":
        summary = collect_summary(args.root)
        if args.json_out:
            target = _resolve(args.json_out)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(render_summary(summary))
        for error in summary["errors"]:
            print(f"summary: {error['case']}: {error['error']}", file=sys.stderr)
        return 2 if summary["errors"] else 0
    return _selftest(args.browser)


if __name__ == "__main__":
    raise SystemExit(main())
