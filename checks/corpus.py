"""Reproducible CAN corpus checks.

This module turns the manual v0.1.1 SVG, Chromium torch/patrol and clock checks
into one runner that can be used by the benchmark journal and by pytest.

CLI examples::

    python3 -I -B checks/corpus.py manifest
    python3 -I -B checks/corpus.py artifact --scenario CAN-01 --path pelican.svg --json
    python3 -I -B checks/corpus.py report --case DIR --scenario CAN-01 --json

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
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = Path(__file__).with_name("corpus") / "can-corpus.json"
FIXTURES = Path(__file__).with_name("fixtures") / "corpus"

SVG_NS = "http://www.w3.org/2000/svg"
CLOCK_START = 1_768_000_000_000
_SCENARIO_ALIASES = {"CAN-01": "CAN-01", "CAN-02": "CAN-02", "CAN-03": "CAN-03"}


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


_SEED_SCRIPT = """
(() => {
  let state = 0x5eed1234;
  Math.random = function () {
    state = (state * 1664525 + 1013904223) >>> 0;
    return state / 0x100000000;
  };
})();
"""

_RAF_SCRIPT = """
(() => {
  window.__sqwidixRaf = 0;
  const original = window.requestAnimationFrame.bind(window);
  window.requestAnimationFrame = function (callback) {
    return original(function (timestamp) {
      window.__sqwidixRaf = timestamp;
      return callback(timestamp);
    });
  };
})();
"""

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


def _page_issues(page: Any, issues: list[dict[str, str]], allowed: str) -> None:
    page.on("pageerror", lambda error: issues.append({"kind": "js", "text": str(error)[:500]}))
    page.on(
        "console",
        lambda message: issues.append({"kind": "console", "text": message.text[:500]})
        if message.type == "error" else None,
    )

    def route_request(route: Any) -> None:
        parsed = urllib.parse.urlparse(route.request.url)
        if route.request.url == allowed or parsed.scheme in {"data", "blob"}:
            route.continue_()
            return
        issues.append({"kind": "external_resource", "text": route.request.url[:500]})
        route.abort()

    page.route("**/*", route_request)


def _new_page(browser: Any, url: str, issues: list[dict[str, str]], *,
              numerals: bool = False) -> Any:
    context = browser.new_context(viewport={"width": 960, "height": 720})
    page = context.new_page()
    _page_issues(page, issues, url)
    page.clock.install(time=CLOCK_START)
    page.clock.pause_at(CLOCK_START + 1_000)
    page.add_init_script(_SEED_SCRIPT)
    page.add_init_script(_RAF_SCRIPT)
    if numerals:
        page.add_init_script(_NUMERAL_SCRIPT)
    page.goto(url, wait_until="load")
    page.bring_to_front()
    _warm_frames(page)
    return page


def _warm_frames(page: Any, *, limit: int = 10) -> None:
    """Let the first animation frame run before sampling an initial state."""
    for _ in range(limit):
        if page.evaluate("() => window.__sqwidixRaf || 0"):
            return
        page.clock.run_for(16)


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


def _toggle(page: Any, label: str) -> Any | None:
    pattern = re.compile(label, re.IGNORECASE)
    for role in ("button", "checkbox", "switch"):
        locator = page.get_by_role(role, name=pattern)
        if locator.count():
            return locator.first
    return None


def _ogre_svg(page: Any, issues: list[dict[str, str]]) -> dict[str, Any]:
    ogre = page.locator("#ogre, #o, [data-ogre]").first
    flame = page.locator("#flame, #fl, [data-torch]").first
    if not ogre.count() or not flame.count():
        return {"supported": False}
    button = _toggle(page, "patrol")
    if button is None:
        return {"supported": True, "passed": False, "reason": "patrol_control_missing"}

    def position() -> str:
        return ogre.evaluate(
            """(el) => {
              const attr = el.getAttribute('transform');
              if (attr) return 'attr:' + attr;
              const style = getComputedStyle(el).transform;
              if (style && style !== 'none') return 'style:' + style;
              const r = el.getBoundingClientRect();
              return 'box:' + [r.x, r.y, r.width, r.height].join(',');
            }"""
        )

    def torch() -> str:
        return flame.evaluate("(el) => el.outerHTML")

    page.clock.run_for(100)
    idle, first_flame = position(), torch()
    page.clock.run_for(200)
    if position() != idle:
        return {"supported": True, "passed": False, "reason": "patrol_moves_without_toggle"}
    if torch() == first_flame:
        return {"supported": True, "passed": False, "reason": "torch_static"}
    button.click()
    page.clock.run_for(500)
    first_patrol = position()
    if first_patrol == idle:
        return {"supported": True, "passed": False, "reason": "patrol_static"}
    page.clock.run_for(500)
    if position() == first_patrol:
        return {"supported": True, "passed": False, "reason": "patrol_static"}
    button.click()
    page.clock.run_for(500)
    stopped = position()
    page.clock.run_for(500)
    if position() != stopped:
        return {"supported": True, "passed": False, "reason": "patrol_not_stopped"}
    if issues:
        return {"supported": True, "passed": False, "reason": "page_errors", "issues": list(issues)}
    return {"supported": True, "passed": True, "reason": "ok", "mode": "svg-transform",
            "torch_moved": True, "patrol_moved": True, "patrol_stopped": True}


def _sync_frames(page_a: Any, page_b: Any, *, limit: int = 12) -> None:
    """Align the last rendered animation frame of two independently loaded pages."""
    for _ in range(limit):
        left = page_a.evaluate("() => window.__sqwidixRaf || 0")
        right = page_b.evaluate("() => window.__sqwidixRaf || 0")
        if not left or not right or left == right:
            return
        if left < right:
            page_a.clock.run_for(min(100, right - left))
        else:
            page_b.clock.run_for(min(100, left - right))


def _frame_hash(frame: bytes | None) -> str | None:
    return None if frame is None else hashlib.sha256(frame).hexdigest()[:12]


def _ogre_pixels(browser: Any, url: str, issues_a: list[dict[str, str]],
                 issues_b: list[dict[str, str]]) -> dict[str, Any]:
    page_a = _new_page(browser, url, issues_a)
    page_b = _new_page(browser, url, issues_b)
    toggle_a = _toggle(page_a, "patrol")
    if toggle_a is None:
        return {"supported": True, "passed": False, "reason": "patrol_control_missing"}

    def advance(ms: int) -> None:
        page_a.bring_to_front()
        page_a.clock.run_for(ms)
        page_b.bring_to_front()
        page_b.clock.run_for(ms)
        _sync_frames(page_a, page_b)
        page_a.bring_to_front()

    def pair() -> tuple[bytes | None, bytes | None]:
        return _visual_shot(page_a), _visual_shot(page_b)

    advance(100)
    a0, b0 = pair()
    if a0 is None or b0 is None:
        return {"supported": True, "passed": False, "reason": "no_visual"}
    if a0 != b0:
        return {"supported": True, "passed": False, "reason": "nondeterministic",
                "frames": [_frame_hash(a0), _frame_hash(b0)]}
    advance(200)
    a1, b1 = pair()
    if a1 != b1 or a0 == a1:
        return {"supported": True, "passed": False, "reason": "torch_static",
                "frames": [_frame_hash(a0), _frame_hash(a1), _frame_hash(b1)]}
    toggle_a.click()
    advance(500)
    a2, b2 = pair()
    if a2 == b2:
        return {"supported": True, "passed": False, "reason": "patrol_static"}
    advance(500)
    a3, _b3 = pair()
    if a3 == a2:
        return {"supported": True, "passed": False, "reason": "patrol_static"}
    toggle_a.click()
    advance(500)
    a4, b4 = pair()
    if a4 != b4:
        return {"supported": True, "passed": False, "reason": "patrol_not_stopped"}
    return {"supported": True, "passed": True, "reason": "ok", "mode": "pixels",
            "torch_moved": True, "patrol_moved": True, "patrol_stopped": True}


def check_ogre(path: str | Path) -> dict[str, Any]:
    """Check a self-contained ogre scene: torch animation and toggleable patrol."""
    target = _resolve(path)
    if not target.is_file():
        return _result(False, "missing_artifact", path=str(target))
    sync_playwright = _playwright()
    if sync_playwright is None:
        return _result(False, "browser_unavailable", path=str(target))
    url = target.as_uri()
    issues: list[dict[str, str]] = []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = _new_page(browser, url, issues)
            button = _toggle(page, "patrol")
            if button is None:
                return _result(False, "patrol_control_missing", path=str(target))
            button.wait_for(state="visible", timeout=2_500)
            visual = page.locator("canvas, svg").first
            if not visual.count():
                return _result(False, "no_visual", path=str(target))
            visual.wait_for(state="visible", timeout=2_500)
            specific = _ogre_svg(page, issues)
            if specific.get("supported"):
                details = {"path": str(target),
                           **{key: value for key, value in specific.items() if key not in ("passed", "reason")},
                           "issues": issues}
                return _result(bool(specific.get("passed")), str(specific.get("reason")), **details)
            result = _ogre_pixels(browser, url, issues, [])
            details = {"path": str(target),
                       **{key: value for key, value in result.items() if key not in ("passed", "reason")},
                       "issues": issues}
            passed = bool(result.get("passed")) and not issues
            reason = "page_errors" if issues and result.get("passed") else str(result.get("reason"))
            return _result(passed, reason, **details)
    except Exception as exc:  # noqa: BLE001 - browser/runtime failure is an environment result
        return _result(False, "browser_error", path=str(target), error=f"{type(exc).__name__}: {exc}")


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


def check_clock(path: str | Path) -> dict[str, Any]:
    """Check a Canvas clock: numerals 1-12, sub-second movement and theme toggle."""
    target = _resolve(path)
    if not target.is_file():
        return _result(False, "missing_artifact", path=str(target))
    sync_playwright = _playwright()
    if sync_playwright is None:
        return _result(False, "browser_unavailable", path=str(target))
    url = target.as_uri()
    issues: list[dict[str, str]] = []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = _new_page(browser, url, issues, numerals=True)
            canvas = page.locator("canvas").first
            if not canvas.count():
                return _result(False, "no_visual", path=str(target))
            canvas.wait_for(state="visible", timeout=2_500)
            button = _toggle(page, "theme|dark|light|mode")
            if button is None:
                return _result(False, "theme_control_missing", path=str(target))

            def image() -> str:
                return canvas.evaluate("(el) => el.toDataURL()")

            page.clock.run_for(13)
            before = image()
            page.clock.run_for(235)
            if image() == before:
                return _result(False, "movement_static", path=str(target))
            numerals = page.evaluate("Array.from(window.__clockNumerals || [])")
            if not {str(number) for number in range(1, 13)}.issubset(set(numerals)):
                return _result(False, "numerals_missing", path=str(target), numerals=numerals)
            old_theme = _theme_state(page)
            button.click()
            page.clock.run_for(235)
            page.wait_for_timeout(450)
            changed = _theme_changed(old_theme, _theme_state(page))
            if not changed:
                return _result(False, "theme_static", path=str(target), numerals=numerals)
            if issues:
                return _result(False, "page_errors", path=str(target), issues=issues)
            return _result(True, "ok", path=str(target), numerals=numerals,
                           movement=True, theme=True)
    except Exception as exc:  # noqa: BLE001
        return _result(False, "browser_error", path=str(target), error=f"{type(exc).__name__}: {exc}")


def check_artifact(scenario: str, path: str | Path) -> dict[str, Any]:
    key = scenario_for(scenario)
    if key == "CAN-01":
        return check_svg(path)
    if key == "CAN-02":
        return check_ogre(path)
    if key == "CAN-03":
        return check_clock(path)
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


def collect_case(case: str | Path, scenario: str | None = None,
                 artifact: str | Path | None = None) -> dict[str, Any]:
    """Collect CLI, stop reason, artifact check and spend from one run directory."""
    case_dir = _resolve(case)
    meta = _case_metadata(case_dir)
    key = scenario_for(scenario or str(meta.get("scenario") or ""))
    events = _read_jsonl(case_dir / "events.jsonl")
    journal = [row for path in sorted(case_dir.glob("sessions/*/session.jsonl"))
               for row in _read_jsonl(path)]

    final = next((row.get("item", {}) for row in reversed(events)
                  if isinstance(row.get("item"), dict) and row["item"].get("id") == "final"), {})
    usage: dict[str, Any] = {}
    for row in reversed(events):
        if row.get("type") in {"turn.completed", "turn.failed"} and isinstance(row.get("usage"), dict):
            usage = row["usage"]
            break
    protocol_errors = [
        {"step": row.get("step"), "error": str(row.get("error", ""))[:500]}
        for row in journal if row.get("kind") == "protocol_error"
    ]
    successful_tools = sorted({str(row["tool"]) for row in journal
                               if row.get("ok") and row.get("tool")})
    work = case_dir / "work"
    artifact_path = _resolve(artifact) if artifact else work / _default_asset(key)
    artifact_sha = sha256_file(artifact_path) if artifact_path.is_file() else None
    check = check_artifact(key, artifact_path) if artifact_path.is_file() else _result(
        False, "missing_artifact", path=str(artifact_path))

    cli = {
        "exit_code": final.get("exit_code"),
        "stop_reason": final.get("stop_reason"),
        "partial": final.get("partial"),
        "summary": final.get("summary") or final.get("text"),
        "limitations": final.get("limitations"),
        "protocol_errors": len(protocol_errors),
        "protocol_details": protocol_errors,
        "successful_tools": successful_tools,
        "resume_command": final.get("resume_command"),
    }
    spend = {
        "steps": usage.get("steps"),
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "unknown_usage_calls": usage.get("unknown_usage_calls"),
        "usage_known": usage.get("usage_known"),
        "usd": usage.get("usd"),
    }
    return {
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
            "bytes": artifact_path.stat().st_size if artifact_path.is_file() else None,
        },
        "artifact_check": check,
        "spend": spend,
    }


def render_report(result: dict[str, Any]) -> str:
    cli = result["cli"]
    check = result["artifact_check"]
    spend = result["spend"]
    return (
        f"{result['scenario']} profile={result.get('profile')} variant={result.get('variant')} "
        f"sha={result.get('sha')} cli_exit={cli['exit_code']} stop={cli['stop_reason']} "
        f"protocol_errors={cli['protocol_errors']} artifact={'ok' if check['passed'] else check['reason']} "
        f"steps={spend['steps']} tokens={spend['input_tokens']}/{spend['output_tokens']} "
        f"unknown={spend['unknown_usage_calls']} usd={spend['usd']}"
    )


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
    artifact.add_argument("--json", action="store_true")
    report = sub.add_parser("report", help="collect one run directory")
    report.add_argument("--case", required=True)
    report.add_argument("--scenario")
    report.add_argument("--artifact")
    report.add_argument("--json", action="store_true")
    selftest = sub.add_parser("selftest", help="run positive and negative fixtures")
    selftest.add_argument("--browser", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "manifest":
        print(json.dumps(load_manifest(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "artifact":
        result = check_artifact(args.scenario, args.path)
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else
              f"{result['passed']} {result['reason']}")
        return 0 if result["passed"] else 1
    if args.command == "report":
        try:
            result = collect_case(args.case, args.scenario, args.artifact)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else render_report(result))
        return 0
    return _selftest(args.browser)


if __name__ == "__main__":
    raise SystemExit(main())
