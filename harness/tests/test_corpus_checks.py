from __future__ import annotations

import json
import math
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

import checks.corpus as corpus
from checks.corpus import (
    FIXTURES,
    check_artifact,
    check_svg,
    collect_case,
    load_manifest,
    sha256_text,
)

ROOT = Path(__file__).resolve().parents[2]
_ACTOR_TRACE_RGBA = [101, 163, 13, 1]
_TOWER_TRACE_RGBA = [63, 98, 18, 1]


def _trace_read_script() -> str | None:
    return getattr(corpus, "_CANVAS_TRACE_READ_JS", None)


def _missing_trace() -> dict:
    return {"available": False, "error": "missing_trace"}


def _record_init_script(page_target: object, scripts: list[str], script: str) -> None:
    scripts.append(script)


def test_canonical_prompts_are_exact_and_hashed():
    manifest = load_manifest()
    expected = {
        "CAN-01": "Generate an SVG of a pelican riding a bicycle",
        "CAN-02": (
            "Create a self-contained HTML file ogre.html with an interactive SVG or Canvas scene of an ogre "
            "guarding a stone bridge at dusk, including animated torchlight and a toggleable patrol mode."
        ),
        "CAN-03": (
            "Create analog_clock.html — a single-file analog clock using HTML5 Canvas with smooth second hand, "
            "hour numerals 1-12, and dark/light theme toggle."
        ),
    }
    for scenario, prompt in expected.items():
        row = manifest["scenarios"][scenario]
        assert row["prompt"] == prompt
        assert sha256_text(row["prompt"]) == sha256_text(prompt)
        assert row["asset"].endswith((".svg", ".html"))
    assert manifest["limits"] == {"seconds": 240, "steps": 8}


def test_svg_check_accepts_valid_fixture_and_rejects_broken_xml():
    good = check_svg(FIXTURES / "pelican-valid.svg")
    assert good["passed"] is True and good["reason"] == "ok"
    assert good["details"]["width"] > 0 and good["details"]["height"] > 0

    broken = check_svg(FIXTURES / "pelican-invalid.svg")
    assert broken["passed"] is False and broken["reason"] == "xml_error"

    wrong = check_svg(FIXTURES / "pelican-wrong-root.svg")
    assert wrong["passed"] is False and wrong["reason"] == "wrong_root"

    missing = check_svg(FIXTURES / "missing.svg")
    assert missing["passed"] is False and missing["reason"] == "missing_artifact"


def _write_case(tmp_path: Path, *, exit_code: int, stop_reason: str, protocol_errors: int) -> Path:
    case = tmp_path / "case"
    (case / "work").mkdir(parents=True)
    (case / "sessions" / "s1").mkdir(parents=True)
    shutil.copy(FIXTURES / "pelican-valid.svg", case / "work" / "pelican.svg")
    (case / "run.json").write_text(json.dumps({
        "captured_at": "2026-12-09T16:00:00Z",
        "sha": "a" * 40,
        "version": "0.1.1",
        "scenario": "CAN-01",
        "profile": "model",
        "variant": "canonical",
        "flags": ["run", "--non-interactive"],
        "limits": {"seconds": 240, "steps": 8},
        "prompt_sha256": sha256_text("prompt"),
        "api_key": "must-not-leak",
    }), encoding="utf-8")
    events = [
        {"type": "thread.started", "thread_id": "s1"},
        {"type": "item.completed", "item": {
            "id": "final", "exit_code": exit_code, "stop_reason": stop_reason,
            "partial": exit_code != 0, "summary": "result", "limitations": "",
        }},
        {"type": "turn.completed", "usage": {
            "steps": 4, "input_tokens": 120, "output_tokens": 30,
            "unknown_usage_calls": 0, "usage_known": True, "usd": 0.0,
        }},
    ]
    (case / "events.jsonl").write_text("\n".join(json.dumps(row) for row in events) + "\n", encoding="utf-8")
    journal = [{"agent": "root", "step": 1, "tool": "write", "ok": True}]
    journal += [{"agent": "root", "step": index + 2, "kind": "protocol_error", "error": "bad final"}
                for index in range(protocol_errors)]
    (case / "sessions" / "s1" / "session.jsonl").write_text(
        "\n".join(json.dumps(row) for row in journal) + "\n", encoding="utf-8")
    return case


def test_report_separates_cli_from_valid_artifact(tmp_path):
    case = _write_case(tmp_path, exit_code=1, stop_reason="seconds_exhausted", protocol_errors=2)
    result = collect_case(case, "CAN-01")
    assert result["cli"]["exit_code"] == 1
    assert result["stop_reason"] == "seconds_exhausted"
    assert result["cli"]["protocol_errors"] == 2
    assert result["artifact_check"]["passed"] is True
    assert result["artifact"]["sha256"]
    assert result["spend"]["input_tokens"] == 120


def test_report_records_full_success(tmp_path):
    case = _write_case(tmp_path, exit_code=0, stop_reason="finish", protocol_errors=0)
    result = collect_case(case, "CAN-01")
    assert result["cli"]["exit_code"] == 0
    assert result["cli"]["stop_reason"] == "finish"
    assert result["cli"]["protocol_errors"] == 0
    assert result["artifact_check"]["reason"] == "ok"


def test_report_redacts_metadata_secrets(tmp_path):
    case = _write_case(tmp_path, exit_code=0, stop_reason="finish", protocol_errors=0)
    result = collect_case(case, "CAN-01")
    assert "must-not-leak" not in json.dumps(result)


@pytest.mark.browser_artifacts
def test_browser_fixtures_cover_torch_patrol_and_clock():
    from playwright.sync_api import sync_playwright  # noqa: F401 - required, not optional (V13-B04)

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
        assert result["passed"] is expected, (name, result)


def test_report_keeps_a_startup_failure_without_a_final_item(tmp_path):
    case = _write_case(tmp_path, exit_code=0, stop_reason="finish", protocol_errors=0)
    (case / "events.jsonl").write_text(json.dumps({
        "type": "error", "message": "model_unavailable", "exit_code": 2,
    }) + "\n", encoding="utf-8")
    result = collect_case(case, "CAN-01")
    assert result["cli"]["exit_code"] == 2
    assert result["stop_reason"] == "model_unavailable"
    assert result["cli"]["partial"] is True


# Real C2 canvas evidence from local Chrome 1208 (not CI v1260): synthetic RGB
# frames below reproduce those exact consecutive-frame pair metrics. No real
# browser is launched by these deterministic regressions.
_CANVAS_CHANNELS = 48 * 36 * 3

_CASE1_IDLE_PAIRS = ((1611, 44), (1610, 44), (1610, 43))
_CASE1_PATROL_PAIRS = ((5592, 95), (6309, 84), (4238, 73))
_CASE2_IDLE_PAIRS = ((1641, 44), (1641, 44), (1640, 43))
_CASE2_PATROL_PAIRS = ((5676, 92), (5677, 92), (5677, 91))
_CASE3_IDLE_PAIRS = ((1339, 41), (1339, 41), (1338, 40))
_CASE3_PATROL_PAIRS = ((6179, 100), (6179, 100), (6180, 99))


_CANVAS_BACKGROUND = (60, 40, 70)
_CANVAS_ACTOR_COLOR = (101, 163, 13)
_CANVAS_ACTOR_ORIGIN = (8, 17)
_CANVAS_CELL_TOL = 10


def _canvas_actor_cells(origin_x: int, origin_y: int = _CANVAS_ACTOR_ORIGIN[1]) -> set[tuple[int, int]]:
    return {
        (origin_x, origin_y),
        (origin_x + 1, origin_y),
        (origin_x, origin_y + 1),
        (origin_x + 1, origin_y + 1),
    }


def _canvas_stage(
    pairs: tuple[tuple[int, int], ...],
    actor_positions: tuple[int, ...],
) -> list[list[int]]:
    """Build four RGB frames with the requested pair delta/channels and a green actor."""
    assert len(actor_positions) == len(pairs) + 1
    union_actor: set[tuple[int, int]] = set()
    for origin_x in actor_positions:
        union_actor |= _canvas_actor_cells(origin_x)
    available_channels: list[int] = []
    for y in range(36):
        for x in range(48):
            if (x, y) in union_actor:
                continue
            index = (y * 48 + x) * 3
            available_channels.extend((index, index + 2))
    cursor = 0
    changes: dict[int, int] = {}

    def frame_for(cells: set[tuple[int, int]]) -> list[int]:
        frame: list[int] = []
        for y in range(36):
            for x in range(48):
                red, green, blue = (
                    _CANVAS_ACTOR_COLOR if (x, y) in cells else _CANVAS_BACKGROUND
                )
                frame.extend((red, green, blue))
        for index, delta in changes.items():
            frame[index] += delta
        return frame

    frames = [frame_for(_canvas_actor_cells(actor_positions[0]))]
    actor_delta = sum(
        abs(_CANVAS_ACTOR_COLOR[channel] - _CANVAS_BACKGROUND[channel])
        for channel in range(3)
    )
    for index, (total_delta, changed) in enumerate(pairs):
        old_cells = _canvas_actor_cells(actor_positions[index])
        new_cells = _canvas_actor_cells(actor_positions[index + 1])
        changed_actor_cells = len(old_cells - new_cells) + len(new_cells - old_cells)
        actor_channels = changed_actor_cells * 3
        actor_total = changed_actor_cells * actor_delta
        background_channels = changed - actor_channels
        background_total = total_delta - actor_total
        assert background_channels >= 0 and background_total >= 0
        if background_channels:
            assert (
                (_CANVAS_CELL_TOL + 1) * background_channels
                <= background_total
                <= 170 * background_channels
            )
            share, extra = divmod(
                background_total - (_CANVAS_CELL_TOL + 1) * background_channels,
                background_channels,
            )
            for offset in range(background_channels):
                channel_index = available_channels[cursor]
                cursor += 1
                changes[channel_index] = changes.get(channel_index, 0) + (
                    _CANVAS_CELL_TOL + 1 + share + (1 if offset < extra else 0)
                )
        else:
            assert background_total == 0
        frames.append(frame_for(new_cells))
    return frames


def _canvas_case_frames(
    idle_pairs: tuple[tuple[int, int], ...],
    patrol_pairs: tuple[tuple[int, int], ...],
    *,
    patrol_moves_actor: bool = True,
    moving_stopped: bool = False,
) -> list[list[int]]:
    origin = _CANVAS_ACTOR_ORIGIN[0]
    idle = _canvas_stage(idle_pairs, (origin,) * 4)
    patrol_positions = (origin, origin + 2, origin + 2, origin + 2) if patrol_moves_actor else (origin,) * 4
    patrol = _canvas_stage(patrol_pairs, patrol_positions)
    if moving_stopped:
        stopped: list[list[int]] = []
        for index, origin_x in enumerate((origin, origin + 4, origin, origin + 4)):
            background = (10, 10, 10) if index % 2 == 0 else (200, 30, 200)
            actor = _canvas_actor_cells(origin_x)
            frame: list[int] = []
            for y in range(36):
                for x in range(48):
                    frame.extend(
                        _CANVAS_ACTOR_COLOR if (x, y) in actor else background
                    )
            stopped.append(frame)
    else:
        stopped = _canvas_stage(idle_pairs, (origin,) * 4)
    return idle + patrol + stopped


class _FakeControl:
    def __init__(
        self,
        *,
        aria_pressed: str | None = None,
        aria_checked: str | None = None,
        checked: bool | None = None,
        raise_on_checked: bool = False,
        page: _FakePage | None = None,
        tag_name: str = "INPUT",
        input_type: str = "checkbox",
    ) -> None:
        self.aria_pressed = aria_pressed
        self.aria_checked = aria_checked
        self.checked = checked
        self.raise_on_checked = raise_on_checked
        self.page = page
        self.tag_name = tag_name
        self.input_type = input_type
        self.clicks = 0

    @property
    def first(self) -> _FakeControl:
        return self

    def count(self) -> int:
        return 1

    def wait_for(self, **kwargs: object) -> None:
        return None

    def get_attribute(self, name: str) -> str | None:
        if name == "aria-pressed":
            return self.aria_pressed
        if name == "aria-checked":
            return self.aria_checked
        if name == "type":
            return self.input_type
        return None

    def evaluate(self, expression: str) -> object:
        if self.raise_on_checked:
            raise RuntimeError("control does not expose a checked property")
        if expression == "(el) => el.checked":
            return self.checked
        if "tag" in expression and "checked" in expression:
            return {
                "tag": self.tag_name.lower(),
                "tagName": self.tag_name,
                "type": self.input_type.lower(),
                "checked": self.checked,
            }
        if expression == "(el) => el.tagName":
            return self.tag_name
        if expression == "(el) => el.type":
            return self.input_type
        raise AssertionError(f"unexpected control expression: {expression[:80]!r}")

    def click(self) -> None:
        self.clicks += 1
        if self.page is not None:
            self.page._record("click", self.clicks)
        if self.aria_pressed is not None:
            self.aria_pressed = "false" if self.aria_pressed == "true" else "true"
        elif self.checked is not None:
            self.checked = not self.checked


class _EmptyLocator:
    def count(self) -> int:
        return 0


class _FakeHandle:
    def __init__(self, element: object) -> None:
        self._element = element

    def as_element(self) -> object:
        return self._element


class _FakeCanvas:
    def __init__(self, page: _FakePage) -> None:
        self.page = page

    @property
    def first(self) -> _FakeCanvas:
        return self

    def count(self) -> int:
        return 1

    def wait_for(self, **kwargs: object) -> None:
        return None

    def evaluate(self, script: str) -> object:
        if script == "(el) => el.tagName":
            return "CANVAS"
        if script == corpus._CANVAS_DOWNSAMPLE_JS:
            try:
                frame = next(self.page._frames)
            except StopIteration:
                raise AssertionError("synthetic canvas frames exhausted") from None
            self.page.frames_consumed += 1
            self.page.current_trace_frame = frame
            self.page._record("frame", self.page.frames_consumed)
            return frame
        trace_read = _trace_read_script()
        if trace_read is not None and script == trace_read:
            self.page.trace_reads += 1
            return self.page.trace_for_current_frame()
        raise AssertionError(f"unexpected canvas script: {script[:60]!r}")


class _FakePage:
    def __init__(self, frames: list[list[int]], *, initial_state: str = "unknown") -> None:
        self._frames = iter(frames)
        self.frames_consumed = 0
        self.trace_reads = 0
        self.current_trace_frame: list[int] | None = None
        self.events: list[tuple[str, object]] = []
        self.init_scripts: list[str] = []
        aria = "true" if initial_state == "true" else ("false" if initial_state == "false" else None)
        self.button = _FakeControl(aria_pressed=aria, page=self)
        self.canvas = _FakeCanvas(self)

    def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)

    def _record(self, kind: str, value: object) -> None:
        self.events.append((kind, value))

    def trace_for_current_frame(self) -> dict:
        frame = self.current_trace_frame
        if frame is None:
            return _missing_trace()
        green_cells: list[tuple[int, int]] = []
        for y in range(36):
            for x in range(48):
                index = (y * 48 + x) * 3
                if tuple(frame[index:index + 3]) == _CANVAS_ACTOR_COLOR:
                    green_cells.append((x, y))
        ops: list[dict] = []
        if green_cells:
            xs = [x for x, _ in green_cells]
            ys = [y for _, y in green_cells]
            left, right = min(xs) * 20, (max(xs) + 1) * 20
            top, bottom = min(ys) * 20, (max(ys) + 1) * 20
            ops.append({
                "kind": "fillRect", "rgba": list(_ACTOR_TRACE_RGBA), "gradient": False,
                "local": [right - left, bottom - top, 4],
                "bbox": [left, top, right, bottom],
                "center": [(left + right) / 2.0, (top + bottom) / 2.0],
            })
        return {"available": True, "frames_completed": max(1, self.frames_consumed),
                "frame_id": max(1, self.frames_consumed),
                "draw_count": max(1, len(ops)), "ops": ops,
                "unsupported": [], "malformed": False}

    def on(self, event: str, handler: object) -> None:
        return None

    def route(self, pattern: str, handler: object) -> None:
        return None

    def goto(self, url: str, **kwargs: object) -> None:
        return None

    def get_by_role(self, role: str, name: object = None) -> object:
        return self.button if role == "button" else _EmptyLocator()

    def locator(self, selector: str) -> object:
        assert selector == "canvas, svg"
        return self.canvas

    def evaluate_handle(self, script: str) -> _FakeHandle:
        assert script == corpus._OGRE_PICK_JS
        return _FakeHandle(None)

    def wait_for_timeout(self, ms: int) -> None:
        self._record("wait", ms)


class _FakeContext:
    def __init__(self, page: _FakePage) -> None:
        self._page = page

    def new_page(self) -> _FakePage:
        return self._page


class _FakeBrowser:
    def __init__(self, page: _FakePage) -> None:
        self._page = page

    def new_context(self, **kwargs: object) -> _FakeContext:
        return _FakeContext(self._page)


class _FakeSyncPlaywright:
    def __init__(self, page: _FakePage) -> None:
        self._page = page

    def __call__(self) -> _FakeSyncPlaywright:
        return self

    def __enter__(self) -> SimpleNamespace:
        chromium = SimpleNamespace(launch=lambda: _FakeBrowser(self._page))
        return SimpleNamespace(chromium=chromium)

    def __exit__(self, *exc: object) -> bool:
        return False


def _run_canvas_check(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    frames: list[list[int]],
    *,
    initial_state: str = "unknown",
) -> tuple[dict, _FakePage]:
    target = tmp_path / "synthetic-canvas.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    page = _FakePage(frames, initial_state=initial_state)
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    return corpus.check_artifact("CAN-02", target), page


def test_pair_metrics_keeps_existing_signature_and_channel_tolerance():
    left = [0, 0, 0, 0, 0, 0]
    right = [10, 0, 11, 5, 5, 5]
    diff, cells = corpus._pair_metrics([left, right])
    assert diff == pytest.approx(36 / 6)
    assert cells == pytest.approx(1 / 3)
    diff, cells = corpus._pair_metrics([left, right], cell_tol=4)
    assert diff == pytest.approx(36 / 6)
    assert cells == pytest.approx(5 / 3)


@pytest.mark.parametrize(
    ("aria_pressed", "checked", "raise_on_checked", "expected"),
    [
        ("true", None, False, True),
        ("false", None, False, False),
        (None, True, False, True),
        (None, False, False, False),
        (None, None, False, None),
        (None, None, True, None),
    ],
    ids=["aria-true", "aria-false", "checkbox-true", "checkbox-false",
         "undefined-checked-is-unknown", "evaluate-error-is-unknown"],
)
def test_toggle_state_preserves_aria_checkbox_and_unknown_semantics(
    aria_pressed: str | None,
    checked: bool | None,
    raise_on_checked: bool,
    expected: bool | None,
):
    control = _FakeControl(
        aria_pressed=aria_pressed,
        checked=checked,
        raise_on_checked=raise_on_checked,
    )
    assert corpus._toggle_state(control) is expected


@pytest.mark.parametrize(
    ("input_type", "reflected_checked"),
    [
        ("button", False),
        ("button", True),
        ("text", False),
        ("text", True),
        ("radio", False),
        ("radio", True),
    ],
    ids=["button-false-reflection", "button-true-reflection",
         "text-false-reflection", "text-true-reflection",
         "radio-false-reflection", "radio-true-reflection"],
)
def test_toggle_state_rejects_non_checkbox_boolean_reflection(
    input_type: str,
    reflected_checked: bool,
):
    control = _FakeControl(
        aria_pressed=None,
        checked=reflected_checked,
        tag_name="INPUT",
        input_type=input_type,
    )
    assert corpus._toggle_state(control) is None


def test_toggle_state_rejects_unsupported_control_checked_boolean():
    control = _FakeControl(
        aria_pressed=None,
        checked=True,
        tag_name="DIV",
        input_type="button",
    )
    assert corpus._toggle_state(control) is None


class _LegacyFakeCheckbox:
    """Minimal older fake: only the checked expression, no DOM metadata."""

    def __init__(self, checked: bool) -> None:
        self.checked = checked

    def get_attribute(self, name: str) -> None:
        return None

    def evaluate(self, expression: str) -> bool:
        if expression == "(el) => el.checked":
            return self.checked
        raise RuntimeError("legacy fake checkbox has no DOM metadata")


@pytest.mark.parametrize(
    ("checked", "expected"),
    [(True, True), (False, False)],
    ids=["legacy-checkbox-true", "legacy-checkbox-false"],
)
def test_toggle_state_accepts_legacy_checkbox_without_dom_metadata(
    checked: bool,
    expected: bool,
):
    assert corpus._toggle_state(_LegacyFakeCheckbox(checked)) is expected


class _BareLegacyCheckbox:
    """Older minimal fake with no get_attribute method at all."""

    def __init__(self, checked: bool) -> None:
        self.checked = checked

    def evaluate(self, expression: str) -> bool:
        if expression == "(el) => el.checked":
            return self.checked
        raise RuntimeError("bare fake checkbox has no DOM metadata")


@pytest.mark.parametrize(
    ("checked", "expected"),
    [(True, True), (False, False)],
    ids=["bare-checkbox-true", "bare-checkbox-false"],
)
def test_toggle_state_accepts_bare_legacy_checkbox_without_get_attribute(
    checked: bool,
    expected: bool,
):
    assert corpus._toggle_state(_BareLegacyCheckbox(checked)) is expected


@pytest.mark.parametrize(
    ("case", "idle_pairs", "patrol_pairs", "expected_idle", "expected_patrol"),
    [
        ("case1-local-chrome", _CASE1_IDLE_PAIRS, _CASE1_PATROL_PAIRS,
         (0.310635, 14.555), (1.037744, 28.0)),
        ("case2-valid", _CASE2_IDLE_PAIRS, _CASE2_PATROL_PAIRS,
         (0.316486, 14.555), (1.095036, 30.555)),
        ("case3-valid", _CASE3_IDLE_PAIRS, _CASE3_PATROL_PAIRS,
         (0.258230, 13.555), (1.192001, 33.222)),
    ],
    ids=["case1-local-chrome", "case2-valid", "case3-valid"],
)
def test_canvas_patrol_guard_accepts_observed_cases(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: str,
    idle_pairs: tuple[tuple[int, int], ...],
    patrol_pairs: tuple[tuple[int, int], ...],
    expected_idle: tuple[float, float],
    expected_patrol: tuple[float, float],
):
    frames = _canvas_case_frames(idle_pairs, patrol_pairs)
    idle_diff, idle_cells = corpus._pair_metrics(frames[:4])
    patrol_diff, patrol_cells = corpus._pair_metrics(frames[4:8])
    assert (idle_diff, idle_cells) == pytest.approx(expected_idle, abs=1e-3)
    assert (patrol_diff, patrol_cells) == pytest.approx(expected_patrol, abs=1e-3)

    result, page = _run_canvas_check(monkeypatch, tmp_path, frames)
    assert result["passed"] is True, (case, result)
    assert result["reason"] == "ok", (case, result)
    assert result["details"]["mode"] == "canvas-frames"
    assert result["details"]["idle_cells"] == round(idle_cells, 2)
    assert result["details"]["patrol_cells"] == round(patrol_cells, 2)
    assert page.button.clicks == 2
    assert page.frames_consumed == 12


@pytest.mark.parametrize(
    ("idle_pairs", "patrol_pairs", "patrol_moves_actor", "moving_stopped", "reason"),
    [
        (((0, 0),) * 3, ((0, 0),) * 3, False, False, "torch_static"),
        (_CASE1_IDLE_PAIRS, _CASE1_IDLE_PAIRS, False, False, "patrol_static"),
        (_CASE2_IDLE_PAIRS, _CASE2_PATROL_PAIRS, True, True, "patrol_not_stopped"),
    ],
    ids=["no-movement", "torch-only-no-patrol", "moving-after-stop"],
)
def test_canvas_patrol_guard_keeps_negative_cases_failing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    idle_pairs: tuple[tuple[int, int], ...],
    patrol_pairs: tuple[tuple[int, int], ...],
    patrol_moves_actor: bool,
    moving_stopped: bool,
    reason: str,
):
    frames = _canvas_case_frames(
        idle_pairs,
        patrol_pairs,
        patrol_moves_actor=patrol_moves_actor,
        moving_stopped=moving_stopped,
    )
    result, _ = _run_canvas_check(monkeypatch, tmp_path, frames)
    assert result["passed"] is False, result
    assert result["reason"] == reason, result


@pytest.mark.parametrize(
    ("initial_state", "expected_clicks"),
    [("false", 2), ("true", 3)],
    ids=["initially-off", "initially-on-is-normalized"],
)
def test_canvas_patrol_initial_control_semantics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    initial_state: str,
    expected_clicks: int,
):
    frames = _canvas_case_frames(_CASE2_IDLE_PAIRS, _CASE2_PATROL_PAIRS)
    result, page = _run_canvas_check(
        monkeypatch, tmp_path, frames, initial_state=initial_state
    )
    assert result["passed"] is True, result
    assert result["reason"] == "ok"
    assert page.button.clicks == expected_clicks
    assert page.frames_consumed == 12
    if initial_state == "true":
        assert page.events[:2] == [("click", 1), ("wait", 300)]
        assert page.events.index(("frame", 1)) > 1
    else:
        assert page.events[0] == ("frame", 1)
    stop_click = page.events.index(("click", expected_clicks))
    settle_wait = page.events.index(("wait", corpus.PATROL_SETTLE_MS))
    assert stop_click < settle_wait


# Stateful first-party canvas scene for the guard regressions. Waits advance a
# virtual clock, clicks change control state, and every sampled frame is drawn
# from the current clock and control state (48x36 RGB like the real downsample).
_STATE_SCENE_WIDTH = 48
_STATE_SCENE_HEIGHT = 36
_STATE_BACKGROUND = {
    (x, y): (17, 26, 51)
    for y in range(_STATE_SCENE_HEIGHT)
    for x in range(_STATE_SCENE_WIDTH)
}


def _state_scene_frame(
    t_ms: float,
    *,
    actor_x: float,
    torch_cx: float,
    torch_period_ms: float,
    torch_phase_degrees: float,
    torch_amplitude: float,
    torch_radius: float,
    torch_enabled: bool = True,
    actor_enabled: bool = True,
    actor_block: bool = False,
    tower_enabled: bool = False,
    overlay_enabled: bool = False,
    overlay_cx: float = 24.0,
    overlay_cy: float = 18.0,
    overlay_period_ms: float = 6000.0,
    overlay_phase_degrees: float = 225.0,
    overlay_amplitude: float = 14.0,
    overlay_radius: float = 6.0,
    overlay_alpha: float = 0.65,
) -> list[int]:
    """Render a static or moving green actor, optional tower, and warm lighting."""
    frame: list[int] = []
    torch_x = 0.0
    torch_y = 20.0
    torch_reach = torch_radius + 2.0
    if torch_enabled:
        torch_x = torch_cx + torch_amplitude * math.sin(
            2 * math.pi * t_ms / torch_period_ms + math.radians(torch_phase_degrees)
        )
    overlay_x = 0.0
    if overlay_enabled:
        overlay_x = overlay_cx + overlay_amplitude * math.sin(
            2 * math.pi * t_ms / overlay_period_ms
            + math.radians(overlay_phase_degrees)
        )
    for y in range(_STATE_SCENE_HEIGHT):
        for x in range(_STATE_SCENE_WIDTH):
            red, green, blue = _STATE_BACKGROUND[(x, y)]
            if tower_enabled and 34 <= x <= 37 and 8 <= y <= 28:
                red, green, blue = 101, 163, 13
            if actor_enabled:
                if actor_block:
                    in_actor = math.floor(actor_x) - 3 <= x <= math.floor(actor_x) + 2 and 14 <= y <= 20
                else:
                    in_actor = (x - actor_x) ** 2 + (y - 18) ** 2 <= 12
                if in_actor:
                    red, green, blue = 101, 163, 13
            if torch_enabled:
                distance = math.hypot(x - torch_x, y - torch_y)
                if distance <= torch_reach:
                    weight = max(0.0, 1.0 - distance / torch_reach)
                    red = min(255, red + int(240 * weight))
                    green = min(255, green + int(180 * weight))
                    blue = min(255, blue + int(40 * weight))
            if overlay_enabled:
                distance = math.hypot(x - overlay_x, y - overlay_cy)
                if distance <= overlay_radius:
                    alpha = overlay_alpha * max(
                        0.0, 1.0 - distance / (overlay_radius + 1.0)
                    )
                    red = int(red * (1 - alpha) + 255 * alpha)
                    green = int(green * (1 - alpha) + 190 * alpha)
                    blue = int(blue * (1 - alpha) + 70 * alpha)
            frame.extend((red, green, blue))
    return frame


class _StatefulControl:
    def __init__(self, page: _StatefulCanvasPage, *, aria_pressed: str | None) -> None:
        self.page = page
        self.aria_pressed = aria_pressed
        self.clicks = 0

    @property
    def first(self) -> _StatefulControl:
        return self

    def count(self) -> int:
        return 1

    def wait_for(self, **kwargs: object) -> None:
        return None

    def get_attribute(self, name: str) -> str | None:
        return self.aria_pressed if name == "aria-pressed" else None

    def evaluate(self, expression: str) -> object:
        if expression == "(el) => el.checked":
            return None  # a plain <button> has no boolean checked property
        if "tag" in expression and "checked" in expression:
            return {
                "tag": "button",
                "tagName": "BUTTON",
                "type": "button",
                "checked": None,
            }
        if expression == "(el) => el.tagName":
            return "BUTTON"
        if expression == "(el) => el.type":
            return "button"
        raise AssertionError(f"unexpected control expression: {expression[:80]!r}")

    def click(self) -> None:
        self.clicks += 1
        if self.aria_pressed is not None:
            self.aria_pressed = "false" if self.aria_pressed == "true" else "true"
            self.page.active = self.aria_pressed == "true"
        else:
            self.page.active = not self.page.active
        self.page.click_events.append(
            {"click": self.clicks, "at_ms": self.page.now, "active": self.page.active}
        )


class _StatefulCanvas:
    def __init__(self, page: _StatefulCanvasPage) -> None:
        self.page = page

    @property
    def first(self) -> _StatefulCanvas:
        return self

    def count(self) -> int:
        return 1

    def wait_for(self, **kwargs: object) -> None:
        return None

    def evaluate(self, script: str) -> object:
        if script == "(el) => el.tagName":
            return "CANVAS"
        if script == corpus._CANVAS_DOWNSAMPLE_JS:
            return self.page.render_current_frame()
        trace_read = _trace_read_script()
        if trace_read is not None and script == trace_read:
            self.page.trace_reads += 1
            return self.page.current_trace if self.page.current_trace is not None else _missing_trace()
        raise AssertionError(f"unexpected canvas script: {script[:60]!r}")


class _StatefulCanvasPage:
    def __init__(
        self,
        *,
        actor_cx: float,
        torch_cx: float,
        torch_phase_degrees: float,
        torch_period_ms: float = 7200.0,
        torch_amplitude: float = 14.0,
        torch_radius: float = 4.0,
        actor_motion_cells: float = 0.0,
        actor_period_ms: float = 3600.0,
        initial_aria: str | None = None,
        torch_enabled: bool = True,
        actor_enabled: bool = True,
        actor_block: bool = False,
        tower_enabled: bool = False,
        overlay_enabled: bool = False,
        overlay_cx: float = 24.0,
        overlay_cy: float = 18.0,
        overlay_period_ms: float = 6000.0,
        overlay_phase_degrees: float = 225.0,
        overlay_amplitude: float = 14.0,
        overlay_radius: float = 6.0,
        overlay_alpha: float = 0.65,
    ) -> None:
        self.now = 0.0
        self.active = initial_aria == "true"
        self.actor_cx = actor_cx
        self.torch_cx = torch_cx
        self.torch_phase_degrees = torch_phase_degrees
        self.torch_period_ms = torch_period_ms
        self.torch_amplitude = torch_amplitude
        self.torch_radius = torch_radius
        self.actor_motion_cells = actor_motion_cells
        self.actor_period_ms = actor_period_ms
        self.torch_enabled = torch_enabled
        self.actor_enabled = actor_enabled
        self.actor_block = actor_block
        self.tower_enabled = tower_enabled
        self.overlay_enabled = overlay_enabled
        self.overlay_cx = overlay_cx
        self.overlay_cy = overlay_cy
        self.overlay_period_ms = overlay_period_ms
        self.overlay_phase_degrees = overlay_phase_degrees
        self.overlay_amplitude = overlay_amplitude
        self.overlay_radius = overlay_radius
        self.overlay_alpha = overlay_alpha
        self.frames_rendered = 0
        self.trace_reads = 0
        self.init_scripts: list[str] = []
        self.current_trace: dict | None = None
        self.rendered_times: list[float] = []
        self.rendered_actor_positions: list[float] = []
        self.click_events: list[dict[str, object]] = []
        self.button = _StatefulControl(self, aria_pressed=initial_aria)
        self.canvas = _StatefulCanvas(self)

    def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)

    def _trace_payload(self, actor_x: float) -> dict:
        ops: list[dict] = []
        if self.tower_enabled:
            ops.append({
                "kind": "fillRect", "rgba": list(_ACTOR_TRACE_RGBA), "gradient": False,
                "local": [80, 420, 4], "bbox": [680, 160, 760, 580], "center": [720.0, 370.0],
            })
        if self.actor_enabled:
            if self.actor_block:
                left = math.floor(actor_x) - 3
                ops.append({
                    "kind": "fillRect", "rgba": list(_ACTOR_TRACE_RGBA), "gradient": False,
                    "local": [120, 140, 4],
                    "bbox": [left * 20.0, 280.0, (left + 6) * 20.0, 420.0],
                    "center": [(left + 3) * 20.0, 350.0],
                })
            else:
                radius_px = math.sqrt(12.0) * 20.0
                center_x = actor_x * 20.0
                center_y = 18.0 * 20.0
                ops.append({
                    "kind": "fill", "rgba": list(_ACTOR_TRACE_RGBA), "gradient": False,
                    "local": [2.0 * radius_px, 2.0 * radius_px, 49],
                    "bbox": [center_x - radius_px, center_y - radius_px,
                             center_x + radius_px, center_y + radius_px],
                    "center": [center_x, center_y],
                })
        return {"available": True, "frames_completed": self.frames_rendered,
                "frame_id": self.frames_rendered, "draw_count": max(1, len(ops)),
                "ops": ops, "unsupported": [], "malformed": False}

    def render_current_frame(self) -> list[int]:
        actor_x = self.actor_cx
        if self.active and self.actor_motion_cells:
            actor_x = self.actor_cx + self.actor_motion_cells * math.sin(
                2 * math.pi * self.now / self.actor_period_ms
            )
        self.frames_rendered += 1
        self.current_trace = self._trace_payload(actor_x)
        self.rendered_times.append(self.now)
        self.rendered_actor_positions.append(actor_x)
        return _state_scene_frame(
            self.now,
            actor_x=actor_x,
            torch_cx=self.torch_cx,
            torch_period_ms=self.torch_period_ms,
            torch_phase_degrees=self.torch_phase_degrees,
            torch_amplitude=self.torch_amplitude,
            torch_radius=self.torch_radius,
            torch_enabled=self.torch_enabled,
            actor_enabled=self.actor_enabled,
            actor_block=self.actor_block,
            tower_enabled=self.tower_enabled,
            overlay_enabled=self.overlay_enabled,
            overlay_cx=self.overlay_cx,
            overlay_cy=self.overlay_cy,
            overlay_period_ms=self.overlay_period_ms,
            overlay_phase_degrees=self.overlay_phase_degrees,
            overlay_amplitude=self.overlay_amplitude,
            overlay_radius=self.overlay_radius,
            overlay_alpha=self.overlay_alpha,
        )

    def on(self, event: str, handler: object) -> None:
        return None

    def route(self, pattern: str, handler: object) -> None:
        return None

    def goto(self, url: str, **kwargs: object) -> None:
        return None

    def get_by_role(self, role: str, name: object = None) -> object:
        if role == "button":
            return self.button
        return _EmptyLocator()

    def locator(self, selector: str) -> object:
        assert selector == "canvas, svg"
        return self.canvas

    def evaluate_handle(self, script: str) -> _FakeHandle:
        assert script == corpus._OGRE_PICK_JS
        return _FakeHandle(None)

    def wait_for_timeout(self, ms: int) -> None:
        self.now += ms

    def screenshot(self, **kwargs: object) -> bytes:
        return b""


def _run_stateful_canvas_check(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    page: _StatefulCanvasPage,
) -> dict:
    target = tmp_path / "stateful-canvas.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    return corpus.check_artifact("CAN-02", target)


@pytest.mark.parametrize(
    ("actor_cx", "torch_cx", "torch_phase_degrees"),
    [(12.0, 36.0, 255.0), (34.0, 12.0, 75.0)],
    ids=["actor-left-warm-torch-right-phase255",
         "actor-right-warm-torch-left-phase75"],
)
def test_stateful_phase_shifted_warm_torch_with_static_actor_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    actor_cx: float,
    torch_cx: float,
    torch_phase_degrees: float,
):
    page = _StatefulCanvasPage(
        actor_cx=actor_cx,
        torch_cx=torch_cx,
        torch_phase_degrees=torch_phase_degrees,
    )
    result = _run_stateful_canvas_check(monkeypatch, tmp_path, page)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_static", result
    assert result["details"]["idle_diff"] > 0, result
    assert page.button.clicks >= 1
    assert page.click_events and page.click_events[0]["active"] is True
    assert page.frames_rendered >= 8


def test_stateful_warm_torch_without_identifiable_actor_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _StatefulCanvasPage(
        actor_cx=24.0,
        torch_cx=36.0,
        torch_phase_degrees=255.0,
        actor_enabled=False,
    )
    result = _run_stateful_canvas_check(monkeypatch, tmp_path, page)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    assert page.button.clicks == 0


def test_stateful_clickable_patrol_actor_motion_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _StatefulCanvasPage(
        actor_cx=24.0,
        torch_cx=36.0,
        torch_phase_degrees=255.0,
        actor_motion_cells=10.0,
        initial_aria="false",
    )
    result = _run_stateful_canvas_check(monkeypatch, tmp_path, page)
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    assert page.button.clicks == 2
    assert [event["active"] for event in page.click_events] == [True, False]
    idle_positions = page.rendered_actor_positions[:4]
    patrol_positions = page.rendered_actor_positions[4:8]
    stopped_positions = page.rendered_actor_positions[8:12]
    assert all(position == 24.0 for position in idle_positions)
    assert max(patrol_positions) - min(patrol_positions) > 1.0
    assert all(position == 24.0 for position in stopped_positions)


@pytest.mark.parametrize(
    ("overlay_cx", "overlay_phase_degrees"),
    [(24.0, 225.0), (24.0, 45.0)],
    ids=["overlay-sweep-left-phase225", "overlay-sweep-right-phase45"],
)
def test_stateful_warm_overlay_with_static_actor_and_tower_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    overlay_cx: float,
    overlay_phase_degrees: float,
):
    page = _StatefulCanvasPage(
        actor_cx=20.0,
        torch_cx=36.0,
        torch_phase_degrees=255.0,
        actor_block=True,
        tower_enabled=True,
        overlay_enabled=True,
        overlay_cx=overlay_cx,
        overlay_phase_degrees=overlay_phase_degrees,
        torch_enabled=False,
    )
    result = _run_stateful_canvas_check(monkeypatch, tmp_path, page)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_static", result
    assert page.button.clicks >= 1
    assert page.click_events and page.click_events[0]["active"] is True
    assert page.frames_rendered >= 8
    assert all(position == 20.0 for position in page.rendered_actor_positions)


def test_stateful_warm_overlay_with_translating_actor_and_stop_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _StatefulCanvasPage(
        actor_cx=20.0,
        torch_cx=36.0,
        torch_phase_degrees=255.0,
        actor_block=True,
        tower_enabled=True,
        overlay_enabled=True,
        overlay_cx=24.0,
        overlay_phase_degrees=225.0,
        actor_motion_cells=10.0,
        actor_period_ms=3600.0,
        initial_aria="false",
        torch_enabled=False,
    )
    result = _run_stateful_canvas_check(monkeypatch, tmp_path, page)
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    assert page.button.clicks == 2
    assert [event["active"] for event in page.click_events] == [True, False]
    idle_positions = page.rendered_actor_positions[:4]
    patrol_positions = page.rendered_actor_positions[4:8]
    stopped_positions = page.rendered_actor_positions[8:12]
    assert all(position == 20.0 for position in idle_positions)
    assert max(patrol_positions) - min(patrol_positions) > 1.0
    assert all(position == 20.0 for position in stopped_positions)


_BAR_SCENE_WIDTH = 48
_BAR_SCENE_HEIGHT = 36
_BAR_BACKGROUND = (11, 17, 32)
_BAR_GREEN = (101, 163, 13)
_BAR_WARM = (251, 191, 36)
_BAR_COLUMNS = (11, 20)
_BAR_ROWS = (16, 19)


def _bar_scene_frame(
    t_ms: float,
    *,
    cover_right: bool,
    warm_rgb: tuple[int, int, int] = _BAR_WARM,
    alpha_base: float = 0.80,
    alpha_swing: float = 0.03,
    moving_glow: bool = False,
    glow_active: bool = False,
    glow_start: float = 0.0,
    glow_rgb: tuple[int, int, int] = (250, 204, 21),
    glow_alpha: float = 0.9,
) -> list[int]:
    """Static green bar blurred only by warm lighting or a moving warm glow."""
    alpha = alpha_base + alpha_swing * math.sin(t_ms / 130.0)
    def blend(colour: tuple[int, int, int], value: float = alpha) -> tuple[int, int, int]:
        return tuple(
            min(255, int(colour[channel] * (1.0 - value) + warm_rgb[channel] * value))
            for channel in range(3)
        )
    def blend_with(colour: tuple[int, int, int], source: tuple[int, int, int], value: float) -> tuple[int, int, int]:
        return tuple(
            min(255, int(colour[channel] * (1.0 - value) + source[channel] * value))
            for channel in range(3)
        )
    cells = [_BAR_BACKGROUND] * (_BAR_SCENE_WIDTH * _BAR_SCENE_HEIGHT)
    for y in range(_BAR_ROWS[0], _BAR_ROWS[1] + 1):
        for x in range(_BAR_COLUMNS[0], _BAR_COLUMNS[1] + 1):
            cells[y * _BAR_SCENE_WIDTH + x] = _BAR_GREEN
    torch_x = 790.0 / 20.0
    torch_y = 170.0 / 20.0
    torch_radius = (55.0 * (1.0 + 0.16 * math.sin(t_ms / 85.0))) / 20.0
    for y in range(_BAR_SCENE_HEIGHT):
        for x in range(_BAR_SCENE_WIDTH):
            if (x + 0.5 - torch_x) ** 2 + (y + 0.5 - torch_y) ** 2 <= torch_radius ** 2:
                index = y * _BAR_SCENE_WIDTH + x
                cells[index] = blend(cells[index])
    half_plane_start = 16
    for y in range(_BAR_SCENE_HEIGHT):
        columns = (
            range(half_plane_start, _BAR_SCENE_WIDTH)
            if cover_right
            else range(0, half_plane_start)
        )
        for x in columns:
            index = y * _BAR_SCENE_WIDTH + x
            cells[index] = blend(cells[index])
    if moving_glow and glow_active:
        glow_x = (320.0 + 180.0 * math.sin((t_ms - glow_start) / 140.0)) / 20.0
        glow_y = 360.0 / 20.0
        glow_radius = 42.0 / 20.0
        for y in range(_BAR_SCENE_HEIGHT):
            for x in range(_BAR_SCENE_WIDTH):
                if (x + 0.5 - glow_x) ** 2 + (y + 0.5 - glow_y) ** 2 <= glow_radius ** 2:
                    index = y * _BAR_SCENE_WIDTH + x
                    cells[index] = blend_with(cells[index], glow_rgb, glow_alpha)
    frame: list[int] = []
    for colour in cells:
        frame.extend(colour)
    return frame


class _BarCanvas:
    def __init__(self, page: _BarPage) -> None:
        self.page = page

    @property
    def first(self) -> _BarCanvas:
        return self

    def count(self) -> int:
        return 1

    def wait_for(self, **kwargs: object) -> None:
        return None

    def evaluate(self, script: str) -> object:
        if script == "(el) => el.tagName":
            return "CANVAS"
        if script == corpus._CANVAS_DOWNSAMPLE_JS:
            return self.page.render_current_frame()
        trace_read = _trace_read_script()
        if trace_read is not None and script == trace_read:
            self.page.trace_reads += 1
            return self.page.current_trace
        raise AssertionError(f"unexpected canvas script: {script[:60]!r}")


class _BarButton:
    def __init__(self, page: _BarPage) -> None:
        self.page = page
        self.clicks = 0

    @property
    def first(self) -> _BarButton:
        return self

    def count(self) -> int:
        return 1

    def wait_for(self, **kwargs: object) -> None:
        return None

    def get_attribute(self, name: str) -> str | None:
        return None

    def evaluate(self, expression: str) -> object:
        if expression == "(el) => el.checked":
            return None
        if "tagName" in expression and "type" in expression:
            return "button:button"
        if "tag" in expression and "type" in expression and "checked" in expression:
            return {"tag": "button", "type": "button", "checked": None}
        raise AssertionError(f"unexpected bar control expression: {expression[:80]!r}")

    def click(self) -> None:
        self.clicks += 1
        self.page.active = not self.page.active
        self.page.active_start = self.page.now


class _BarPage:
    def __init__(
        self,
        *,
        mode: str,
        warm_rgb: tuple[int, int, int] = _BAR_WARM,
        alpha_base: float = 0.80,
        alpha_swing: float = 0.03,
        moving_glow: bool = False,
        trace_available: bool = True,
        trace_unsupported: tuple[str, ...] = (),
        trace_malformed: bool = False,
    ) -> None:
        self.now = 0.0
        self.mode = mode
        self.active = False
        self.active_start = 0.0
        self.warm_rgb = warm_rgb
        self.alpha_base = alpha_base
        self.alpha_swing = alpha_swing
        self.moving_glow = moving_glow
        self.trace_available = trace_available
        self.trace_unsupported = list(trace_unsupported)
        self.trace_malformed = trace_malformed
        self.init_scripts: list[str] = []
        self.trace_reads = 0
        self.current_trace: dict = _missing_trace()
        self.cover_history: list[bool] = []
        self.bar_column_history: list[tuple[int, int]] = []
        self.button = _BarButton(self)
        self.canvas = _BarCanvas(self)

    def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)

    def render_current_frame(self) -> list[int]:
        if self.mode == "global":
            if self.now < 1100:
                cover_right = True
            elif self.now < 2600:
                cover_right = (math.floor(self.now / 120.0) % 2) == 0
            else:
                cover_right = True
        else:
            if self.active:
                cover_right = (math.floor((self.now - self.active_start) / 120.0) % 2) == 0
            else:
                cover_right = True
        self.cover_history.append(cover_right)
        self.bar_column_history.append(_BAR_COLUMNS)
        frame = _bar_scene_frame(
            self.now,
            cover_right=cover_right,
            warm_rgb=self.warm_rgb,
            alpha_base=self.alpha_base,
            alpha_swing=self.alpha_swing,
            moving_glow=self.moving_glow,
            glow_active=self.active,
            glow_start=self.active_start,
        )
        if self.trace_available:
            self.current_trace = {
                "available": True,
                "frames_completed": len(self.cover_history),
                "frame_id": len(self.cover_history),
                "draw_count": 2,
                "ops": [{
                    "kind": "fillRect", "rgba": list(_ACTOR_TRACE_RGBA), "gradient": False,
                    "local": [200, 80, 4], "bbox": [220, 320, 420, 400],
                    "center": [320.0, 360.0],
                }],
                "unsupported": list(self.trace_unsupported),
                "malformed": self.trace_malformed,
            }
        else:
            self.current_trace = _missing_trace()
        return frame

    def on(self, event: str, handler: object) -> None:
        return None

    def route(self, pattern: str, handler: object) -> None:
        return None

    def goto(self, url: str, **kwargs: object) -> None:
        return None

    def get_by_role(self, role: str, name: object = None) -> object:
        if role == "button":
            return self.button
        return _EmptyLocator()

    def locator(self, selector: str) -> object:
        assert selector == "canvas, svg"
        return self.canvas

    def evaluate_handle(self, script: str) -> _FakeHandle:
        assert script == corpus._OGRE_PICK_JS
        return _FakeHandle(None)

    def wait_for_timeout(self, ms: int) -> None:
        self.now += ms

    def screenshot(self, **kwargs: object) -> bytes:
        return b""


@pytest.mark.parametrize("mode", ["global", "click"])
def test_stationary_bar_with_half_plane_warm_lighting_is_not_actor_motion(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
):
    page = _BarPage(mode=mode)
    target = tmp_path / "bar-light.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is False, result
    assert result["reason"] in {"patrol_static", "patrol_unverified"}, result
    assert all(columns == _BAR_COLUMNS for columns in page.bar_column_history)
    assert True in page.cover_history
    if mode == "click":
        assert page.button.clicks >= 1
    assert page.now > 0


class _MultipartCanvas:
    def __init__(self, page: _MultipartActorPage) -> None:
        self.page = page

    @property
    def first(self) -> _MultipartCanvas:
        return self

    def count(self) -> int:
        return 1

    def wait_for(self, **kwargs: object) -> None:
        return None

    def evaluate(self, script: str) -> object:
        if script == "(el) => el.tagName":
            return "CANVAS"
        if script == corpus._CANVAS_DOWNSAMPLE_JS:
            return self.page.render_current_frame()
        trace_read = _trace_read_script()
        if trace_read is not None and script == trace_read:
            self.page.trace_reads += 1
            return self.page.current_trace
        raise AssertionError(f"unexpected canvas script: {script[:60]!r}")


class _MultipartButton:
    def __init__(self, page: _MultipartActorPage) -> None:
        self.page = page
        self.clicks = 0

    @property
    def first(self) -> _MultipartButton:
        return self

    def count(self) -> int:
        return 1

    def wait_for(self, **kwargs: object) -> None:
        return None

    def get_attribute(self, name: str) -> str | None:
        if name == "aria-pressed":
            return "true" if self.page.active else "false"
        if name == "aria-checked":
            return None
        if name == "type":
            return "button"
        return None

    def evaluate(self, expression: str) -> object:
        if expression == "(el) => el.checked":
            return None
        if "tagName" in expression and "type" in expression:
            return "button:button"
        if "tag" in expression and "type" in expression and "checked" in expression:
            return {"tag": "button", "type": "button", "checked": None}
        raise AssertionError(f"unexpected multipart control expression: {expression[:80]!r}")

    def click(self) -> None:
        self.clicks += 1
        self.page.active = not self.page.active


class _MultipartActorPage:
    def __init__(
        self,
        *,
        head_radius_px: int,
        transform_mode: str = "translate",
        trace_available: bool = True,
        trace_unsupported: tuple[str, ...] = (),
        trace_malformed: bool = False,
        trace_frame_missing: bool = False,
        trace_no_actor: bool = False,
    ) -> None:
        self.now = 0.0
        self.active = False
        self.head_radius_px = head_radius_px
        self.transform_mode = transform_mode
        self.trace_available = trace_available
        self.trace_unsupported = list(trace_unsupported)
        self.trace_malformed = trace_malformed
        self.trace_frame_missing = trace_frame_missing
        self.trace_no_actor = trace_no_actor
        self.init_scripts: list[str] = []
        self.trace_reads = 0
        self.current_trace: dict = _missing_trace()
        self.trace_center_history: list[list[list[float]]] = []
        self.rendered_positions_px: list[float] = []
        self.frame_count = 0
        self.button = _MultipartButton(self)
        self.canvas = _MultipartCanvas(self)

    def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)

    def _trace_actor_centers(self, actor_x_px: float) -> tuple[tuple[float, float], tuple[float, float]]:
        head = (actor_x_px - 60.0, 380.0)
        body = (actor_x_px + 50.0, 380.0)
        if self.transform_mode != "rotate_scale" or not self.active:
            return head, body
        angle = math.radians(30.0 * math.sin(self.now / 300.0))
        scale = 1.25
        pivot_x, pivot_y = 480.0, 380.0
        cos_a, sin_a = math.cos(angle), math.sin(angle)
        def transform(point: tuple[float, float]) -> tuple[float, float]:
            rel_x, rel_y = point[0] - pivot_x, point[1] - pivot_y
            return (
                pivot_x + scale * (cos_a * rel_x - sin_a * rel_y),
                pivot_y + scale * (sin_a * rel_x + cos_a * rel_y),
            )
        return transform(head), transform(body)

    def render_current_frame(self) -> list[int]:
        actor_x_px = 480.0 + (100.0 * math.sin(self.now / 300.0) if self.active else 0.0)
        self.frame_count += 1
        self.rendered_positions_px.append(actor_x_px)
        width, height = 48, 36
        background = (11, 17, 32)
        green = (101, 163, 13)
        tower_colour = (63, 98, 18)
        warm = (251, 191, 36)
        cells = [background] * (width * height)
        for y in range(15, 22):
            for x in range(38, 40):
                cells[y * width + x] = tower_colour
        center_x_cells = actor_x_px / 20.0
        head_center_x = (actor_x_px - 60.0) / 20.0
        head_center_y = 380.0 / 20.0
        head_radius_cells = self.head_radius_px / 20.0
        for y in range(height):
            for x in range(width):
                if (x + 0.5 - head_center_x) ** 2 + (y + 0.5 - head_center_y) ** 2 <= head_radius_cells ** 2:
                    cells[y * width + x] = green
        body_x0 = int((actor_x_px + 10.0) / 20.0)
        body_x1 = int((actor_x_px + 90.0 - 1.0) / 20.0)
        for y in range(16, 22):
            for x in range(max(0, body_x0), min(width - 1, body_x1) + 1):
                cells[y * width + x] = green
        torch_x = 180.0 / 20.0
        torch_y = 170.0 / 20.0
        torch_radius = (55.0 * (1.0 + 0.15 * math.sin(self.now / 80.0))) / 20.0
        alpha = 0.9
        for y in range(height):
            for x in range(width):
                if (x + 0.5 - torch_x) ** 2 + (y + 0.5 - torch_y) ** 2 <= torch_radius ** 2:
                    index = y * width + x
                    red, green_c, blue = cells[index]
                    cells[index] = (
                        int(red * (1.0 - alpha) + warm[0] * alpha),
                        int(green_c * (1.0 - alpha) + warm[1] * alpha),
                        int(blue * (1.0 - alpha) + warm[2] * alpha),
                    )
        if self.trace_available:
            head_center, body_center = self._trace_actor_centers(actor_x_px)
            if self.trace_no_actor:
                ops = []
            else:
                head_r = float(self.head_radius_px)
                ops = [
                    {"kind": "fillRect", "rgba": list(_TOWER_TRACE_RGBA), "gradient": False,
                     "local": [40, 140, 4], "bbox": [760, 300, 800, 440],
                     "center": [780.0, 370.0]},
                    {"kind": "fill", "rgba": list(_ACTOR_TRACE_RGBA), "gradient": False,
                     "local": [2.0 * head_r, 2.0 * head_r, 49],
                     "bbox": [head_center[0] - head_r, head_center[1] - head_r,
                              head_center[0] + head_r, head_center[1] + head_r],
                     "center": [head_center[0], head_center[1]]},
                    {"kind": "fillRect", "rgba": list(_ACTOR_TRACE_RGBA), "gradient": False,
                     "local": [80, 100, 4],
                     "bbox": [body_center[0] - 40, body_center[1] - 50,
                              body_center[0] + 40, body_center[1] + 50],
                     "center": [body_center[0], body_center[1]]},
                ]
            frame_id = None if self.trace_frame_missing else self.frame_count
            draw_count = 0 if self.trace_frame_missing else 3
            self.current_trace = {
                "available": True, "frames_completed": self.frame_count,
                "frame_id": frame_id, "draw_count": draw_count, "ops": ops,
                "unsupported": list(self.trace_unsupported),
                "malformed": self.trace_malformed,
            }
            self.trace_center_history.append(
                [list(op["center"]) for op in ops]
            )
        else:
            self.current_trace = _missing_trace()
        frame: list[int] = []
        for colour in cells:
            frame.extend(colour)
        return frame

    def on(self, event: str, handler: object) -> None:
        return None

    def route(self, pattern: str, handler: object) -> None:
        return None

    def goto(self, url: str, **kwargs: object) -> None:
        return None

    def get_by_role(self, role: str, name: object = None) -> object:
        if role == "button":
            return self.button
        return _EmptyLocator()

    def locator(self, selector: str) -> object:
        assert selector == "canvas, svg"
        return self.canvas

    def evaluate_handle(self, script: str) -> _FakeHandle:
        assert script == corpus._OGRE_PICK_JS
        return _FakeHandle(None)

    def wait_for_timeout(self, ms: int) -> None:
        self.now += ms

    def screenshot(self, **kwargs: object) -> bytes:
        return b""


@pytest.mark.parametrize(
    "head_radius_px",
    [28, 42],
    ids=["small-head", "large-head"],
)
def test_multipart_actor_travels_and_returns_with_normalized_matching(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    head_radius_px: int,
):
    page = _MultipartActorPage(head_radius_px=head_radius_px)
    target = tmp_path / "multipart-actor.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    assert page.frame_count == 12
    assert page.button.clicks == 2
    idle_positions = page.rendered_positions_px[:4]
    patrol_positions = page.rendered_positions_px[4:8]
    stopped_positions = page.rendered_positions_px[8:12]
    assert all(position == 480.0 for position in idle_positions)
    assert max(patrol_positions) - min(patrol_positions) > 20.0
    assert all(position == 480.0 for position in stopped_positions)


@pytest.mark.parametrize(
    ("name", "mode", "warm_rgb", "alpha_base"),
    [
        ("f59e0b-alpha080-global", "global", (245, 158, 11), 0.80),
        ("f59e0b-alpha080-click", "click", (245, 158, 11), 0.80),
        ("fbbf24-alpha095-global", "global", (251, 191, 36), 0.95),
        ("fde68a-alpha080-global", "global", (253, 230, 138), 0.80),
        ("fde68a-alpha080-click", "click", (253, 230, 138), 0.80),
        ("020617-alpha094-global", "global", (2, 6, 23), 0.94),
    ],
)
def test_stationary_bar_lighting_variants_fail_by_trace_geometry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    name: str,
    mode: str,
    warm_rgb: tuple[int, int, int],
    alpha_base: float,
):
    page = _BarPage(mode=mode, warm_rgb=warm_rgb, alpha_base=alpha_base)
    target = tmp_path / "bar-light-variant.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is False, (name, result)
    assert result["reason"] == "patrol_static", (name, result)
    details = result["details"]
    assert details["idle_trace_status"] == "ok", (name, result)
    assert details["patrol_trace_status"] == "ok", (name, result)
    assert details["patrol_trace_actor_ops"] >= 1, (name, result)
    assert details["patrol_trace_range"] == 0.0, (name, result)
    assert details["trace_shift_limit"] >= 1.0, (name, result)
    assert getattr(corpus, "_CANVAS_TRACE_SCRIPT", None) in page.init_scripts
    assert page.trace_reads >= 8
    assert all(columns == _BAR_COLUMNS for columns in page.bar_column_history)
    if mode == "global":
        assert len(set(page.cover_history)) > 1, (name, result)


def test_stationary_bar_with_moving_facc15_glow_is_not_actor_motion(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _BarPage(mode="click", moving_glow=True)
    target = tmp_path / "bar-moving-glow.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_static", result
    assert result["details"]["patrol_trace_status"] == "ok", result
    assert result["details"]["patrol_trace_range"] == 0.0, result
    assert result["details"]["patrol_trace_actor_ops"] >= 1, result
    assert page.trace_reads >= 8
    assert getattr(corpus, "_CANVAS_TRACE_SCRIPT", None) in page.init_scripts
    assert all(columns == _BAR_COLUMNS for columns in page.bar_column_history)
    assert page.button.clicks >= 1


@pytest.mark.parametrize(
    ("page_kwargs", "expected_status"),
    [
        ({"trace_unsupported": ("unsupported_api:drawImage",)}, "unsupported"),
        ({"trace_unsupported": ("unsupported_style_object",)}, "unsupported"),
        ({"trace_unsupported": ("too_many_draw_ops",)}, "unsupported"),
        ({"trace_malformed": True}, "malformed"),
        ({"trace_frame_missing": True}, "no_frame"),
        ({"trace_no_actor": True}, "no_actor"),
        ({"trace_available": False}, "missing"),
    ],
    ids=[
        "unsupported-drawimage",
        "unsupported-style-object",
        "unsupported-draw-cap",
        "malformed-trace",
        "missing-frame",
        "no-actor-ops",
        "missing-trace",
    ],
)
def test_multipart_motion_with_invalid_trace_fails_closed_unverified(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    page_kwargs: dict,
    expected_status: str,
):
    page = _MultipartActorPage(head_radius_px=28, **page_kwargs)
    target = tmp_path / "unsupported-trace.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    assert result["details"]["idle_trace_status"] == expected_status, result
    assert result["details"]["idle_trace_actor_ops"] == 0, result
    assert getattr(corpus, "_CANVAS_TRACE_SCRIPT", None) in page.init_scripts


def test_multipart_actor_rotated_scaled_and_returned_home_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _MultipartActorPage(head_radius_px=28, transform_mode="rotate_scale")
    target = tmp_path / "multipart-transform.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_status"] == "ok", result
    assert details["stopped_trace_status"] == "ok", result
    assert details["idle_trace_actor_ops"] >= 2, result
    assert details["patrol_trace_range"] > details["trace_shift_limit"], result
    assert details["stopped_trace_range"] <= details["trace_shift_limit"], result
    assert page.frame_count == 12
    assert page.button.clicks == 2
    assert len(page.trace_center_history) == 12
    idle_centers = page.trace_center_history[:4]
    patrol_centers = page.trace_center_history[4:8]
    stopped_centers = page.trace_center_history[8:12]
    assert idle_centers == stopped_centers
    assert max(
        max(center[0] for center in frame_centers) for frame_centers in patrol_centers
    ) - min(
        min(center[0] for center in frame_centers) for frame_centers in patrol_centers
    ) > 20.0
    assert getattr(corpus, "_CANVAS_TRACE_SCRIPT", None) in page.init_scripts


def test_stateful_initial_on_actor_motion_is_normalized_with_trace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _StatefulCanvasPage(
        actor_cx=24.0,
        torch_cx=36.0,
        torch_phase_degrees=255.0,
        actor_motion_cells=10.0,
        initial_aria="true",
    )
    result = _run_stateful_canvas_check(monkeypatch, tmp_path, page)
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    assert page.button.clicks == 3
    details = result["details"]
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_status"] == "ok", result
    assert details["stopped_trace_status"] == "ok", result
    assert details["patrol_trace_range"] > details["trace_shift_limit"], result
    assert details["stopped_trace_range"] <= details["trace_shift_limit"], result
    assert getattr(corpus, "_CANVAS_TRACE_SCRIPT", None) in page.init_scripts
    assert page.trace_reads >= 12


_RESET_ACTOR_BBOX = (140.0, 470.0, 320.0, 534.0)
_RESET_ACTOR_CENTER = (230.0, 502.0)
_RESET_STALE_SHIFT = (600.0, 0.0)
_STATE_NAMED_RESET_KINDS = (
    "stateful-setAttribute-width",
    "stateful-setAttributeNS-width",
    "stateful-removeAttribute-width",
    "stateful-removeNamedItem-width",
    "stateful-removeAttributeNS-width",
)
_ATTR_IDENTITY_RESET_KINDS = (
    "attr-shadow-local-name-width",
    "attr-shadow-local-name-height",
    "attr-shadow-owner-null-width",
    "attr-shadow-owner-null-height",
    "attr-shadow-owner-other-width",
    "attr-shadow-owner-other-height",
)
_ATTR_OPAQUE_IDENTITY_KINDS = (
    "attr-opaque-identity-width",
)
_TOGGLE_RESET_KINDS = (
    "toggle-omitted-present-width",
    "toggle-true-absent-width",
    "toggle-false-present-width",
    "toggle-undefined-absent-width",
)
_ATTRIBUTES_SHADOW_KINDS = (
    "attributes-shadow-null-width",
    "attributes-shadow-other-width",
    "attributes-shadow-throw-width",
)
_LIVE_LOWER_RESET_KINDS = (
    "poisoned-setAttribute-upper-width",
    "poisoned-removeAttribute-upper-width",
)
_IFRAME_REALM_KINDS = (
    "iframe-setAttribute-width",
)

_UNSET_ATTR = object()
_JS_UNDEFINED = object()


class _GetContextType:
    """DOMString argument for getContext with stateful toString effects."""

    def __init__(self, values: tuple[object, ...]) -> None:
        self.values = values
        self.calls = 0
        self.seen: list[str] = []

    def convert(self) -> str:
        value = self.values[min(self.calls, len(self.values) - 1)]
        self.calls += 1
        if value is _RAISE:
            raise RuntimeError("getContext type conversion failed")
        text = str(value)
        self.seen.append(text)
        return text

    def __str__(self) -> str:
        return self.convert()


class _SymbolType:
    """Value whose string coercion raises TypeError like a Symbol."""

    def __str__(self) -> str:
        raise _DOMException("TypeError", "Cannot convert a Symbol value to a string")


_RAISE = object()


def _reset_scene_frame(t_ms: float, *, actor_x_px: float = 140.0) -> list[int]:
    """Green actor bar (fillRect at actor_x_px,470,180,64) with a moving warm torch."""
    width, height = 48, 36
    background = (11, 17, 32)
    green = (101, 163, 13)
    warm = (251, 191, 36)
    cells = [background] * (width * height)
    left_column = int(round(actor_x_px / 20.0))
    for y in range(23, 27):
        for x in range(left_column, left_column + 9):
            cells[y * width + x] = green
    torch_x = 790.0 / 20.0
    torch_y = 170.0 / 20.0
    torch_radius = (55.0 * (1.0 + 0.16 * math.sin(t_ms / 85.0))) / 20.0
    for y in range(height):
        for x in range(width):
            distance = math.hypot(x + 0.5 - torch_x, y + 0.5 - torch_y)
            if distance <= torch_radius:
                weight = max(0.0, 1.0 - distance / torch_radius)
                index = y * width + x
                red, green_c, blue = cells[index]
                cells[index] = (
                    min(255, red + int(180 * weight)),
                    min(255, green_c + int(140 * weight)),
                    min(255, blue + int(30 * weight)),
                )
    frame: list[int] = []
    for colour in cells:
        frame.extend(colour)
    return frame


def _source_trace_normalizes_name_once(kind: str) -> bool:
    """Whether the active source wrapper normalizes DOMString once.

    Old a45 source passes original objects to the native call and coerces
    them again in isCanvasSizeAttribute. The fixed tracer performs one
    bounded WebIDL-order coercion through prepareLeadingStrings /
    callPreparedStrings before invoking the native method with primitives.
    """
    script = getattr(corpus, "_CANVAS_TRACE_SCRIPT", "")
    return "function prepareLeadingStrings" in script and "function callPreparedStrings" in script


def _source_trace_uses_native_attr_identity(kind: str) -> bool:
    """Whether the active source tracer reads native Attr identity getters."""
    script = getattr(corpus, "_CANVAS_TRACE_SCRIPT", "")
    return (
        "function readAttrIdentity" in script
        and 'savedGetter(Attr.prototype, "localName")' in script
        and 'savedGetter(Attr.prototype, "ownerElement")' in script
        and 'savedGetter(Attr.prototype, "namespaceURI")' in script
    )


def _source_toggle_handles_explicit_undefined() -> bool:
    """Whether toggleAttribute derives presence transition from native reads.

    Explicit undefined is treated as an omitted force argument by WebIDL; the
    fixed wrapper compares saved native hasAttribute presence before/after the
    native call instead of pre-guessing optional-argument presence.
    """
    script = getattr(corpus, "_CANVAS_TRACE_SCRIPT", "")
    return (
        "function readPresence" in script
        and "before.present !== after.present" in script
        and 'markCanvasStateReset(this, "Element.toggleAttribute")' in script
    )


def _source_trace_uses_saved_attributes_getter() -> bool:
    """Whether getContext maps the saved native attributes getter result."""
    script = getattr(corpus, "_CANVAS_TRACE_SCRIPT", "")
    return (
        'nativeAttributesGetter = savedGetter(Element.prototype, "attributes")' in script
        and "attributeOwners.set(attrsMap" in script
        and "isNamedNodeMapReceiver(attrsMap)" in script
    )


def _source_trace_normalizes_getcontext_once() -> bool:
    """Whether getContext normalizes DOMString once and passes a primitive."""
    script = getattr(corpus, "_CANVAS_TRACE_SCRIPT", "")
    return (
        "const primitiveType = NativeString(rawType)" in script
        and "rawArgs[0] = primitiveType" in script
        and "nativeApply(origGetContext, this, rawArgs)" in script
    )


def _source_trace_avoids_mutable_lowercase() -> bool:
    """Whether size-name folding uses a saved native toLowerCase primitive."""
    script = getattr(corpus, "_CANVAS_TRACE_SCRIPT", "")
    return (
        "const nativeToLowerCase = String.prototype.toLowerCase" in script
        and "function toLowerPrimitive" in script
        and "toLowerPrimitive(trimPrimitive(raw))" in script
    )


def _source_trace_handles_nested_realms() -> bool:
    """Whether nested same-origin realm mutation is fail-closed in trace reads."""
    script = getattr(corpus, "_CANVAS_TRACE_SCRIPT", "")
    return (
        "function nestedRealmDetected" in script
        and '"nested_realm_uninstrumented"' in script
        and "nestedRealmDetected()" in script
    )


def _source_trace_observes_attribute_reset(kind: str) -> bool:
    """Whether the active source trace script instruments this attribute path.

    The deterministic fake models the tracer's shadow state: native DOM
    attribute/alias mutations always reset the fake browser context, while
    reset evidence becomes visible in the synthetic trace only when the
    injected source tracer actually hooks that mutation path. Pre-fix b469
    only wrapped HTMLCanvasElement property/setAttribute methods, so Attr,
    NamedNodeMap and Element.prototype alias resets remained invisible. A
    bounded MutationObserver or the exact native wrapper surface makes the
    corresponding path traceable; missing instrumentation stays fail-closed.
    """
    script = getattr(corpus, "_CANVAS_TRACE_SCRIPT", "")
    if "MutationObserver" in script and "attributes" in script:
        return True
    if kind in _STATE_NAMED_RESET_KINDS:
        return _source_trace_normalizes_name_once(kind)
    if kind in _ATTR_IDENTITY_RESET_KINDS:
        return _source_trace_uses_native_attr_identity(kind)
    element_only = script.replace("HTMLCanvasElement.prototype", "")
    if kind in {"attr-node-width-value", "attr-node-height-value"}:
        return "Attr.prototype" in script and "value" in script
    if kind.startswith("namednodemap-removeNamedItem"):
        return "NamedNodeMap.prototype" in script and "removeNamedItem" in script
    if kind.startswith("namednodemap-setNamedItem"):
        return "NamedNodeMap.prototype" in script and "setNamedItem" in script
    if kind.startswith("removeAttributeNode"):
        return "Element.prototype" in element_only and "removeAttributeNode" in script
    if kind.startswith("Element.prototype.setAttributeNS"):
        return "Element.prototype" in element_only and "setAttributeNS" in script
    if kind.startswith("Element.prototype.setAttribute"):
        return "Element.prototype" in element_only and "setAttribute" in script
    return False


_UNSET = object()


class _DOMException(Exception):
    """Minimal DOMException carrying the native error name."""

    def __init__(self, name: str, message: str = "") -> None:
        self.name = name
        self.message = message
        super().__init__(f"{name}: {message}" if message else name)


class _StatefulName:
    """DOMString argument whose first coercion is a size name.

    Subsequent coercions return a non-size name, reproducing the reviewer's
    stateful WebIDL coercion counterexample. A correct wrapper performs one
    primitive normalization; the old wrapper coerced once in the native call
    and again in its post-check.
    """

    def __init__(self, values: tuple[str, ...] = ("width", "data-x")) -> None:
        self.values = values
        self.calls = 0
        self.seen: list[str] = []

    def next_value(self) -> str:
        value = self.values[min(self.calls, len(self.values) - 1)]
        self.calls += 1
        self.seen.append(value)
        return value

    def __str__(self) -> str:
        return self.next_value()

    def __repr__(self) -> str:
        return f"_StatefulName(calls={self.calls})"


class _CanvasAttr:
    """Minimal Attr node with intrinsic native identity and JS own shadows.

    Native operations (setting value, removeAttributeNode, NamedNodeMap
    membership) use the intrinsic owner/local name. The `localName`, `name`
    and `ownerElement` properties expose mutable JavaScript-visible values,
    which can be shadowed by own properties exactly like a real Attr node.
    """

    def __init__(self, element: _ResetCanvasElement | None, name: str, value: str,
                 namespace: str | None = None, *, identity_available: bool = True) -> None:
        self._native_owner = element
        self._native_local_name = name
        self._native_identity_available = identity_available
        self.namespaceURI = namespace
        self._value = value
        self._own_local_name: object = _UNSET
        self._own_name: object = _UNSET
        self._own_owner: object = _UNSET

    def native_identity(self) -> tuple[str | None, _ResetCanvasElement | None]:
        if not self._native_identity_available:
            return None, None
        return self._native_local_name, self._native_owner

    def native_local_name(self) -> str | None:
        return self.native_identity()[0]

    def native_owner(self) -> _ResetCanvasElement | None:
        return self.native_identity()[1]

    @property
    def localName(self) -> str | None:
        if not self._native_identity_available:
            return None
        return self._native_local_name if self._own_local_name is _UNSET else self._own_local_name

    @property
    def name(self) -> str | None:
        if not self._native_identity_available:
            return None
        return self._native_local_name if self._own_name is _UNSET else self._own_name

    @property
    def ownerElement(self) -> _ResetCanvasElement | None:
        if not self._native_identity_available:
            return None
        return self._native_owner if self._own_owner is _UNSET else self._own_owner

    def shadow_local_name(self, value: object) -> None:
        self._own_local_name = value

    def shadow_name(self, value: object) -> None:
        self._own_name = value

    def shadow_owner_element(self, value: object) -> None:
        self._own_owner = value

    @property
    def value(self) -> str:
        return self._value

    @value.setter
    def value(self, new_value: object) -> None:
        text = str(new_value)
        self._value = text
        owner = self._native_owner
        if owner is not None:
            owner._attribute_node_value_changed(self, text)


class _NamedNodeMap:
    """Minimal NamedNodeMap/attributes implementation preserving native resets."""

    def __init__(self, element: _ResetCanvasElement) -> None:
        self._element = element

    def setNamedItem(self, attr: _CanvasAttr) -> _CanvasAttr | None:
        return self._element._set_attribute_node(attr, namespaced=False)

    def setNamedItemNS(self, attr: _CanvasAttr) -> _CanvasAttr | None:
        return self._element._set_attribute_node(attr, namespaced=True)

    def removeNamedItem(self, name: str) -> _CanvasAttr:
        return self._element._remove_named_item(name, namespaced=False)

    def removeNamedItemNS(self, namespace: object, local_name: str) -> _CanvasAttr:
        return self._element._remove_named_item(local_name, namespaced=True)

    def getNamedItem(self, name: str) -> _CanvasAttr | None:
        return self._element.get_attribute_node(name)

    def getNamedItemNS(self, namespace: object, local_name: str) -> _CanvasAttr | None:
        return self._element.get_attribute_node(local_name)

    def __len__(self) -> int:
        return len(self._element._attrs)


class _SecondaryCanvas:
    """Unrelated second canvas; its native size resets never touch the target."""

    def __init__(self) -> None:
        self.width = 480
        self.height = 360
        self.reset_count = 0
        self.reset_records: list[str] = []

    def set_width(self, value: int) -> None:
        self.width = value
        self.reset_count += 1
        self.reset_records.append("secondary-width")

    def set_attribute(self, name: str, value: str) -> None:
        if name.strip().lower() == "width":
            self.width = int(value)
        self.reset_count += 1
        self.reset_records.append(f"secondary-{name}")


class _ResetCanvasElement:
    """Fake canvas element with native width/height/attribute reset semantics."""

    def __init__(self, page: _ResetTracePage) -> None:
        self.page = page
        self._width = 960
        self._height = 720
        self.reset_count = 0
        self.reset_records: list[str] = []
        self.other_attributes: list[tuple[str, str]] = []
        self.trace_active = False
        self.native_name_arguments: list[tuple[str, object]] = []
        self.native_receivers: list[tuple[str, object]] = []
        self.native_toggle_arguments: list[tuple[object, object, object]] = []
        self._attrs: dict[str, _CanvasAttr] = {
            "width": _CanvasAttr(self, "width", "960"),
            "height": _CanvasAttr(self, "height", "720"),
        }
        self._attributes_view = _NamedNodeMap(self)
        self._attributes_shadow: str | None = None
        self._other_attributes_object = SimpleNamespace(kind="other-attributes", setNamedItem=None)
        self.attributes_map_registered = False

    @property
    def attributes(self) -> object:
        if self._attributes_shadow == "null":
            return None
        if self._attributes_shadow == "other":
            return self._other_attributes_object
        if self._attributes_shadow == "throw":
            raise RuntimeError("shadowed attributes getter throws")
        return self._attributes_view

    def shadow_attributes(self, kind: str) -> None:
        self._attributes_shadow = kind

    def intrinsic_attributes_map(self) -> _NamedNodeMap:
        return self._attributes_view

    def _parse_dimension(self, value: object, fallback: int) -> int:
        try:
            parsed = int(str(value))
        except (TypeError, ValueError):
            return fallback
        return parsed if parsed >= 0 else fallback

    def _sync_attribute(self, name: str, value: int) -> None:
        attr = self._attrs.get(name)
        if attr is not None:
            attr._value = str(value)

    def _apply_native_reset(self, kind: str, *, width: int | None = None, height: int | None = None) -> None:
        if width is not None:
            self._width = width
            self._sync_attribute("width", width)
        if height is not None:
            self._height = height
            self._sync_attribute("height", height)
        if self.trace_active:
            self.reset_count += 1
            self.reset_records.append(kind)
        else:
            self.page.pretrace_native_resets.append(kind)
        self.page._native_context_reset()

    @property
    def width(self) -> int:
        return self._width

    @width.setter
    def width(self, value: int) -> None:
        self._apply_native_reset("width-setter", width=int(value))

    @property
    def height(self) -> int:
        return self._height

    @height.setter
    def height(self, value: int) -> None:
        self._apply_native_reset("height-setter", height=int(value))

    def get_attribute_node(self, name: object) -> _CanvasAttr | None:
        return self._attrs.get(str(name).strip().lower())

    def set_attribute(self, name: object, value: object) -> None:
        self.native_name_arguments.append(("setAttribute", name))
        self.native_receivers.append(("setAttribute", self))
        attribute = str(name).strip().lower()
        if attribute == "width":
            self._apply_native_reset("setAttribute:width", width=self._parse_dimension(value, self.width))
        elif attribute == "height":
            self._apply_native_reset("setAttribute:height", height=self._parse_dimension(value, self.height))
        else:
            self.other_attributes.append((attribute, str(value)))

    def remove_attribute(self, name: object) -> None:
        self.native_name_arguments.append(("removeAttribute", name))
        self.native_receivers.append(("removeAttribute", self))
        attribute = str(name).strip().lower()
        self._attrs.pop(attribute, None)
        if attribute == "width":
            self._apply_native_reset("removeAttribute:width", width=300)
        elif attribute == "height":
            self._apply_native_reset("removeAttribute:height", height=150)
        else:
            self.other_attributes.append((attribute, "<removed>"))

    def remove_attribute_ns(self, namespace: object, name: object) -> None:
        self.native_name_arguments.append(("removeAttributeNS", name))
        self.native_receivers.append(("removeAttributeNS", self))
        attribute = str(name).strip()
        self._attrs.pop(attribute.lower(), None)
        if namespace is None and attribute == "width":
            self._apply_native_reset("removeAttributeNS:width", width=300)
        elif namespace is None and attribute == "height":
            self._apply_native_reset("removeAttributeNS:height", height=150)
        else:
            self.other_attributes.append((attribute, "<removedNS>"))

    def toggle_attribute(
        self,
        name: object,
        *,
        force_provided: bool,
        force_value: object = _JS_UNDEFINED,
    ) -> bool:
        self.native_name_arguments.append(("toggleAttribute", name))
        self.native_receivers.append(("toggleAttribute", self))
        self.native_toggle_arguments.append((name, force_provided, force_value))
        attribute = str(name).strip().lower()
        present = attribute in self._attrs
        explicit_force = force_provided and force_value is not _JS_UNDEFINED
        if explicit_force:
            target = bool(force_value)
        else:
            target = not present
        if target == present or attribute not in {"width", "height"}:
            return present
        kind = f"toggleAttribute:{attribute}"
        if target:
            self._attrs[attribute] = _CanvasAttr(self, attribute, "")
            default = 300 if attribute == "width" else 150
            self._apply_native_reset(kind, **{attribute: default})
            self._attrs[attribute]._value = ""
            return True
        self._attrs.pop(attribute, None)
        default = 300 if attribute == "width" else 150
        self._apply_native_reset(kind, **{attribute: default})
        return False

    def auxiliary_realm_width_set(self, target: _ResetCanvasElement, value: int) -> None:
        target._apply_native_reset("popupRealm-width-setter", width=int(value))

    def child_realm_set_attribute(self, name: object, value: object) -> None:
        self.native_name_arguments.append(("childRealm.Element.setAttribute", name))
        self.native_receivers.append(("childRealm.Element.setAttribute", self))
        attribute = str(name).strip().lower()
        if attribute == "width":
            self._apply_native_reset("childRealm-setAttribute:width",
                                     width=self._parse_dimension(value, self.width))
        elif attribute == "height":
            self._apply_native_reset("childRealm-setAttribute:height",
                                     height=self._parse_dimension(value, self.height))
        else:
            self.other_attributes.append((attribute, str(value)))

    def _attribute_node_value_changed(self, attr: _CanvasAttr, value: str) -> None:
        # Native Attr.value mutation follows the attribute's intrinsic
        # identity; an own JS property shadow must not change which element
        # or local name the browser resets. Foreign-namespace attributes do
        # not map to the canvas size properties.
        name = attr._native_local_name.strip().lower()
        if attr.namespaceURI not in (None, ""):
            self.other_attributes.append((name, value))
            return
        if name == "width":
            self._apply_native_reset("attr-node-width-value",
                                     width=self._parse_dimension(value, self.width))
        elif name == "height":
            self._apply_native_reset("attr-node-height-value",
                                     height=self._parse_dimension(value, self.height))

    def _set_attribute_node(self, attr: _CanvasAttr, *, namespaced: bool) -> _CanvasAttr | None:
        if attr._native_owner is not None and attr._native_owner is not self:
            raise _DOMException("InUseAttributeError", "attribute is already in use")
        name = attr._native_local_name.strip().lower()
        previous = self._attrs.get(name)
        self._attrs[name] = attr
        attr._native_owner = self
        if attr.namespaceURI not in (None, ""):
            self.other_attributes.append((name, attr.value))
            return previous
        if name == "width":
            kind = "namednodemap-setNamedItemNS:width" if namespaced else "namednodemap-setNamedItem:width"
            self._apply_native_reset(kind, width=self._parse_dimension(attr.value, self.width))
        elif name == "height":
            kind = "namednodemap-setNamedItemNS:height" if namespaced else "namednodemap-setNamedItem:height"
            self._apply_native_reset(kind, height=self._parse_dimension(attr.value, self.height))
        return previous

    def _remove_named_item(self, name: str, *, namespaced: bool) -> _CanvasAttr:
        method_name = "removeNamedItemNS" if namespaced else "removeNamedItem"
        self.native_name_arguments.append((method_name, name))
        self.native_receivers.append((method_name, self))
        attribute = str(name).strip() if namespaced else str(name).strip().lower()
        if attribute not in self._attrs:
            raise _DOMException("NotFoundError", f"attribute {attribute!r} not found")
        removed = self._attrs.pop(attribute)
        if attribute == "width":
            kind = "namednodemap-removeNamedItemNS:width" if namespaced else "namednodemap-removeNamedItem:width"
            self._apply_native_reset(kind, width=300)
        elif attribute == "height":
            kind = "namednodemap-removeNamedItemNS:height" if namespaced else "namednodemap-removeNamedItem:height"
            self._apply_native_reset(kind, height=150)
        return removed

    def remove_attribute_node(self, attr: _CanvasAttr) -> _CanvasAttr:
        attribute = attr._native_local_name.strip().lower()
        current = self._attrs.get(attribute)
        if current is not attr:
            raise _DOMException("NotFoundError", f"attribute {attribute!r} is not attached")
        del self._attrs[attribute]
        if attribute == "width":
            self._apply_native_reset("removeAttributeNode:width", width=300)
        elif attribute == "height":
            self._apply_native_reset("removeAttributeNode:height", height=150)
        return attr

    def element_prototype_set_attribute(self, name: object, value: object) -> None:
        self.native_name_arguments.append(("Element.setAttribute", name))
        self.native_receivers.append(("Element.setAttribute", self))
        attribute = str(name).strip().lower()
        if attribute == "width":
            self._apply_native_reset("Element.prototype.setAttribute:width",
                                     width=self._parse_dimension(value, self.width))
        elif attribute == "height":
            self._apply_native_reset("Element.prototype.setAttribute:height",
                                     height=self._parse_dimension(value, self.height))

    def element_prototype_set_attribute_ns(self, namespace: object, name: object, value: object) -> None:
        self.native_name_arguments.append(("Element.setAttributeNS", name))
        self.native_receivers.append(("Element.setAttributeNS", self))
        attribute = str(name).strip()
        if namespace is None and attribute == "width":
            self._apply_native_reset("Element.prototype.setAttributeNS:width",
                                     width=self._parse_dimension(value, self.width))
        elif namespace is None and attribute == "height":
            self._apply_native_reset("Element.prototype.setAttributeNS:height",
                                     height=self._parse_dimension(value, self.height))
        else:
            self.other_attributes.append((attribute, str(value)))


class _ResetTracePage:
    """Deterministic draw/transform/reset sequence with stale tracer geometry.

    Native reset semantics clear the actual context transform while the old
    tracer shadow matrix keeps the stale translate for the active frames.
    Pixels never move: the actor bbox stays at (140,470,320,534).
    """

    _DIRECT_RESET_KINDS = (
        "width-setter",
        "height-setter",
        "setAttribute:width",
        "setAttribute:height",
    )
    _ATTRIBUTE_RESET_KINDS = (
        "attr-node-width-value",
        "attr-node-height-value",
        "namednodemap-setNamedItem:width",
        "namednodemap-setNamedItem:height",
        "namednodemap-setNamedItemNS:width",
        "namednodemap-removeNamedItem:width",
        "namednodemap-removeNamedItem:height",
        "removeAttributeNode:width",
        "removeAttributeNode:height",
        "Element.prototype.setAttribute:width",
        "Element.prototype.setAttribute:height",
        "Element.prototype.setAttributeNS:width",
    )
    _STATE_NAMED_RESET_KINDS = _STATE_NAMED_RESET_KINDS
    _ATTR_IDENTITY_RESET_KINDS = _ATTR_IDENTITY_RESET_KINDS
    _ATTR_OPAQUE_IDENTITY_KINDS = _ATTR_OPAQUE_IDENTITY_KINDS
    _TOGGLE_RESET_KINDS = _TOGGLE_RESET_KINDS
    _ATTRIBUTES_SHADOW_KINDS = _ATTRIBUTES_SHADOW_KINDS
    _LIVE_LOWER_RESET_KINDS = _LIVE_LOWER_RESET_KINDS
    _IFRAME_REALM_KINDS = _IFRAME_REALM_KINDS
    _RESET_DRAW_SEQUENCE = (
        _DIRECT_RESET_KINDS + _ATTRIBUTE_RESET_KINDS + _STATE_NAMED_RESET_KINDS
        + _ATTR_IDENTITY_RESET_KINDS + _ATTR_OPAQUE_IDENTITY_KINDS
        + _TOGGLE_RESET_KINDS + _ATTRIBUTES_SHADOW_KINDS
        + _LIVE_LOWER_RESET_KINDS + _IFRAME_REALM_KINDS
    )

    def __init__(self, *, reset_kind: str = "width-setter", moving: bool = False,
                 pretrace_resizes: bool = False, benign_attribute_mutations: bool = False,
                 getcontext_case: str | None = None) -> None:
        if reset_kind not in self._RESET_DRAW_SEQUENCE:
            raise ValueError(f"unknown reset kind: {reset_kind}")
        self.now = 0.0
        self.active = False
        self.active_start = 0.0
        self.moving = moving
        self.benign_attribute_mutations = benign_attribute_mutations
        self.reset_kind = reset_kind
        self.getcontext_case = getcontext_case
        self.pretrace_native_resets: list[str] = []
        self.poison_tolower = False
        self.trace_attached = True
        self.getcontext_arg: _GetContextType | None = None
        self.getcontext_total_conversions = 0
        self.getcontext_wrapper_conversions = 0
        self.getcontext_native_conversions = 0
        self.getcontext_native_raw_received: list[object] = []
        self.getcontext_native_value_received: list[object] = []
        self.getcontext_receiver_ok = True
        self.getcontext_error: str | None = None
        self._getcontext_initialized = False
        self.stateful_names: list[_StatefulName] = []
        self.shadow_attrs: list[tuple[str, _CanvasAttr]] = []
        self.other_canvas = SimpleNamespace(width=480, height=360, __sqwidixTrace=None,
                                            tagName="CANVAS")
        self.secondary_canvas: _SecondaryCanvas | None = None
        self.opaque_identity_active = False
        self.pretrace_resizes = pretrace_resizes
        self.element = _ResetCanvasElement(self)
        self.real_attributes_map = self.element.intrinsic_attributes_map()
        if reset_kind in _ATTRIBUTES_SHADOW_KINDS:
            shadow = "null" if "shadow-null" in reset_kind else (
                "other" if "shadow-other" in reset_kind else "throw"
            )
            self.element.shadow_attributes(shadow)
        if reset_kind in {
            "toggle-undefined-absent-width",
            "toggle-true-absent-width",
        }:
            self.element._attrs.pop("width", None)
            self.element._width = 300
        self.native_transform = (0.0, 0.0)
        self.native_stack: list[tuple[float, float]] = []
        self.shadow_transform = (0.0, 0.0)
        self.shadow_stack: list[tuple[float, float]] = []
        self.draw_records: list[dict] = []
        self.current_trace: dict = _missing_trace()
        self.trace_reads = 0
        self.init_scripts: list[str] = []
        self.frame_count = 0
        self.button = _BarButton(self)  # type: ignore[arg-type]
        self.canvas = _BarCanvas(self)  # type: ignore[arg-type]
        if pretrace_resizes:
            self._pretrace_size_canvas()

    def _pretrace_size_canvas(self) -> None:
        """Legitimate native sizing before any trace state exists."""
        element = self.element
        width_attr = element.get_attribute_node("width")
        height_attr = element.get_attribute_node("height")
        assert width_attr is not None and height_attr is not None
        width_attr.value = str(element.width)
        height_attr.value = str(element.height)
        element.attributes.setNamedItem(_CanvasAttr(element, "width", "960"))
        element.attributes.setNamedItem(_CanvasAttr(element, "height", "720"))
        element.element_prototype_set_attribute("width", "960")
        element.element_prototype_set_attribute_ns(None, "height", "720")

    def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)

    def _native_context_reset(self) -> None:
        self.native_transform = (0.0, 0.0)
        self.native_stack.clear()

    def _native_get_context_impl(
        self,
        raw_arg: object,
        *,
        provided: bool,
        coerce: bool,
    ) -> object | None:
        if not provided:
            self.getcontext_native_raw_received.append("<missing>")
            raise _DOMException("TypeError", "getContext requires a type argument")
        self.getcontext_native_raw_received.append(raw_arg)
        if isinstance(raw_arg, _SymbolType):
            raise _DOMException("TypeError", "Cannot convert a Symbol value to a string")
        if isinstance(raw_arg, _GetContextType):
            if not coerce:
                raise AssertionError("native received object even though wrapper passed primitive")
            value = raw_arg.convert()
            self.getcontext_native_conversions += 1
            self.getcontext_total_conversions += 1
        else:
            value = raw_arg
        self.getcontext_native_value_received.append(value)
        if value == "2d":
            return object()
        return None

    def _initialize_getcontext(self) -> None:
        case = self.getcontext_case
        if case == "missing-argument":
            try:
                self._native_get_context_impl(None, provided=False, coerce=False)
            except Exception as exc:  # noqa: BLE001 - preserve native TypeError path
                self.getcontext_error = f"{type(exc).__name__}: {exc}"
                raise
            return
        if case == "symbol":
            try:
                self._native_get_context_impl(_SymbolType(), provided=True, coerce=False)
            except Exception as exc:  # noqa: BLE001 - preserve native TypeError path
                self.getcontext_error = f"{type(exc).__name__}: {exc}"
                raise
            return
        values: dict[str, tuple[object, ...]] = {
            "object-2d-twice": ("2d", "2d"),
            "object-2d-then-text": ("2d", "text"),
            "object-2d-then-throw": ("2d", _RAISE),
        }
        if case not in values:
            raise ValueError(f"unknown getcontext case: {case}")
        type_obj = _GetContextType(values[case])
        self.getcontext_arg = type_obj
        if _source_trace_normalizes_getcontext_once():
            try:
                primitive = type_obj.convert()
            except Exception as exc:  # noqa: BLE001 - preserve conversion exception
                self.getcontext_error = f"{type(exc).__name__}: {exc}"
                raise
            self.getcontext_wrapper_conversions += 1
            self.getcontext_total_conversions += 1
            ctx = self._native_get_context_impl(primitive, provided=True, coerce=False)
            self.getcontext_receiver_ok = ctx is not None or primitive != "2d"
            self.trace_attached = ctx is not None
            return
        # Current 8c8c34 behavior: native coerces the object once, then the
        # wrapper coerces the original object again for its post-check.
        ctx = self._native_get_context_impl(type_obj, provided=True, coerce=True)
        post = type_obj.convert()
        self.getcontext_wrapper_conversions += 1
        self.getcontext_total_conversions += 1
        self.trace_attached = ctx is not None and post.lower() == "2d"

    def _save(self) -> None:
        self.native_stack.append(self.native_transform)
        self.shadow_stack.append(self.shadow_transform)

    def _translate(self, dx: float, dy: float) -> None:
        self.native_transform = (self.native_transform[0] + dx, self.native_transform[1] + dy)
        self.shadow_transform = (self.shadow_transform[0] + dx, self.shadow_transform[1] + dy)

    def _restore(self) -> None:
        if self.native_stack:
            self.native_transform = self.native_stack.pop()
        if self.shadow_stack:
            self.shadow_transform = self.shadow_stack.pop()

    def _restore_size_through_named_map(self, name: str) -> None:
        value = "960" if name == "width" else "720"
        self.element.attributes.setNamedItem(_CanvasAttr(self.element, name, value))

    def _invoke_reset(self) -> None:
        element = self.element
        kind = self.reset_kind
        if kind == "width-setter":
            element.width = element.width
        elif kind == "height-setter":
            element.height = element.height
        elif kind == "setAttribute:width":
            element.set_attribute("width", str(element.width))
        elif kind == "setAttribute:height":
            element.set_attribute("height", str(element.height))
        elif kind == "attr-node-width-value":
            node = element.get_attribute_node("width")
            assert node is not None
            node.value = str(element.width)
        elif kind == "attr-node-height-value":
            node = element.get_attribute_node("height")
            assert node is not None
            node.value = str(element.height)
        elif kind == "namednodemap-setNamedItem:width":
            element.attributes.setNamedItem(_CanvasAttr(element, "width", str(element.width)))
        elif kind == "namednodemap-setNamedItem:height":
            element.attributes.setNamedItem(_CanvasAttr(element, "height", str(element.height)))
        elif kind == "namednodemap-setNamedItemNS:width":
            element.attributes.setNamedItemNS(
                _CanvasAttr(element, "width", str(element.width), namespace=None)
            )
        elif kind == "namednodemap-removeNamedItem:width":
            element.attributes.removeNamedItem("width")
            self._restore_size_through_named_map("width")
        elif kind == "namednodemap-removeNamedItem:height":
            element.attributes.removeNamedItem("height")
            self._restore_size_through_named_map("height")
        elif kind == "removeAttributeNode:width":
            node = element.get_attribute_node("width")
            assert node is not None
            element.remove_attribute_node(node)
            self._restore_size_through_named_map("width")
        elif kind == "removeAttributeNode:height":
            node = element.get_attribute_node("height")
            assert node is not None
            element.remove_attribute_node(node)
            self._restore_size_through_named_map("height")
        elif kind == "Element.prototype.setAttribute:width":
            element.element_prototype_set_attribute("width", str(element.width))
        elif kind == "Element.prototype.setAttribute:height":
            element.element_prototype_set_attribute("height", str(element.height))
        elif kind == "Element.prototype.setAttributeNS:width":
            element.element_prototype_set_attribute_ns(None, "width", str(element.width))
        elif kind in self._STATE_NAMED_RESET_KINDS:
            self._invoke_stateful_name(kind)
        elif kind in self._ATTR_IDENTITY_RESET_KINDS:
            self._invoke_shadow_attr(kind)
        elif kind in self._ATTR_OPAQUE_IDENTITY_KINDS:
            node = _CanvasAttr(element, "width", str(element.width), identity_available=False)
            element._attrs["width"] = node
            self.opaque_identity_active = True
            self.shadow_attrs.append((kind, node))
            node.value = str(element.width)
        elif kind == "toggle-omitted-present-width":
            element.toggle_attribute("width", force_provided=False)
        elif kind == "toggle-true-absent-width":
            element.toggle_attribute("width", force_provided=True, force_value=True)
        elif kind == "toggle-false-present-width":
            element.toggle_attribute("width", force_provided=True, force_value=False)
        elif kind == "toggle-undefined-absent-width":
            element.toggle_attribute("width", force_provided=True, force_value=_JS_UNDEFINED)
        elif kind in self._ATTRIBUTES_SHADOW_KINDS:
            self.real_attributes_map.setNamedItem(
                _CanvasAttr(element, "width", str(element.width))
            )
        elif kind == "poisoned-setAttribute-upper-width":
            self.poison_tolower = True
            element.set_attribute("WIDTH", str(element.width))
        elif kind == "poisoned-removeAttribute-upper-width":
            self.poison_tolower = True
            element.remove_attribute("WIDTH")
        elif kind == "iframe-setAttribute-width":
            element.child_realm_set_attribute("width", str(element.width))

    def _stateful_native_call(self, kind: str, name_arg: object) -> None:
        element = self.element
        if kind == "stateful-setAttribute-width":
            element.element_prototype_set_attribute(name_arg, str(element.width))
        elif kind == "stateful-setAttributeNS-width":
            element.element_prototype_set_attribute_ns(None, name_arg, str(element.width))
        elif kind == "stateful-removeAttribute-width":
            element.remove_attribute(name_arg)
        elif kind == "stateful-removeNamedItem-width":
            element.attributes.removeNamedItem(name_arg)
        elif kind == "stateful-removeAttributeNS-width":
            element.remove_attribute_ns(None, name_arg)

    def _invoke_stateful_name(self, kind: str) -> None:
        arg = _StatefulName(("width", "data-x"))
        self.stateful_names.append(arg)
        if _source_trace_normalizes_name_once(kind):
            primitive = str(arg)
            self._stateful_native_call(kind, primitive)
        else:
            self._stateful_native_call(kind, arg)
            # Old wrapper coerced the original argument again in its post-check.
            str(arg)

    def _invoke_shadow_attr(self, kind: str) -> None:
        element = self.element
        attr_name = "height" if kind.endswith("height") else "width"
        node = element.get_attribute_node(attr_name)
        assert node is not None
        if "shadow-local-name" in kind:
            node.shadow_local_name("data-x")
        elif "shadow-name" in kind:
            node.shadow_name("data-x")
        elif "owner-null" in kind:
            node.shadow_owner_element(None)
        elif "owner-other" in kind:
            node.shadow_owner_element(self.other_canvas)
        self.shadow_attrs.append((kind, node))
        node.value = str(getattr(element, attr_name))

    def _trace_observes_reset(self, kind: str) -> bool:
        if kind in self._DIRECT_RESET_KINDS:
            return True
        return _source_trace_observes_attribute_reset(kind)

    def _visible_reset_records(self) -> list[str]:
        if self.reset_kind == "toggle-undefined-absent-width":
            if not self.element.reset_records:
                return []
            return (
                list(self.element.reset_records)
                if _source_toggle_handles_explicit_undefined()
                else []
            )
        if self.reset_kind in self._TOGGLE_RESET_KINDS:
            return list(self.element.reset_records)
        if self.reset_kind in self._ATTRIBUTES_SHADOW_KINDS:
            if not self.element.reset_records:
                return []
            return (
                list(self.element.reset_records)
                if self.element.attributes_map_registered
                else []
            )
        if self.reset_kind in self._LIVE_LOWER_RESET_KINDS:
            if not self.element.reset_records:
                return []
            return (
                list(self.element.reset_records)
                if _source_trace_avoids_mutable_lowercase()
                else []
            )
        if self.reset_kind in self._IFRAME_REALM_KINDS:
            if not self.element.reset_records:
                return []
            return (
                list(self.element.reset_records)
                if _source_trace_handles_nested_realms()
                else []
            )
        if self.reset_kind in self._STATE_NAMED_RESET_KINDS:
            if not self.element.reset_records:
                return []
            return list(self.element.reset_records) if _source_trace_normalizes_name_once(self.reset_kind) else []
        if self.reset_kind in self._ATTR_IDENTITY_RESET_KINDS + self._ATTR_OPAQUE_IDENTITY_KINDS:
            if not self.element.reset_records:
                return []
            return (
                list(self.element.reset_records)
                if _source_trace_uses_native_attr_identity(self.reset_kind)
                else []
            )
        return [kind for kind in self.element.reset_records if self._trace_observes_reset(kind)]

    def _actor_op(self, center_x: float, center_y: float) -> dict:
        return {
            "kind": "fillRect",
            "rgba": [101, 163, 13, 1],
            "gradient": False,
            "local": [180.0, 64.0, 4],
            "bbox": [center_x - 90.0, center_y - 32.0,
                     center_x + 90.0, center_y + 32.0],
            "center": [center_x, center_y],
        }

    def render_current_frame(self) -> list[int]:
        if self.getcontext_case is not None and not self._getcontext_initialized:
            self._getcontext_initialized = True
            self._initialize_getcontext()
            if self.trace_attached:
                self.element.trace_active = True
                self.element.attributes_map_registered = True
        if self.getcontext_case is None and not self.element.trace_active:
            self.element.trace_active = True
            self.element.attributes_map_registered = (
                _source_trace_uses_saved_attributes_getter()
                if self.reset_kind in _ATTRIBUTES_SHADOW_KINDS
                else True
            )
        self.frame_count += 1
        if self.active:
            if self.reset_kind in {
                "stateful-removeAttribute-width",
                "stateful-removeNamedItem-width",
                "stateful-removeAttributeNS-width",
            }:
                # Each active frame starts from the fixture's initial width attr
                # so the native removal reset is exercised coherently.
                if "width" not in self.element._attrs:
                    self.element._attrs["width"] = _CanvasAttr(self.element, "width", "960")
                self.element._width = 960
            if self.reset_kind in {
                "toggle-omitted-present-width",
                "toggle-false-present-width",
            }:
                self.element._attrs["width"] = _CanvasAttr(self.element, "width", "960")
                self.element._width = 960
            elif self.reset_kind in {
                "toggle-undefined-absent-width",
                "toggle-true-absent-width",
            }:
                self.element._attrs.pop("width", None)
                self.element._width = 300
            elif self.reset_kind == "poisoned-removeAttribute-upper-width":
                self.element._attrs["width"] = _CanvasAttr(self.element, "width", "960")
                self.element._width = 960
            self._save()
            self._translate(*_RESET_STALE_SHIFT)
            if not self.moving:
                self._invoke_reset()
            if self.benign_attribute_mutations:
                # Detached Attr and non-size attributes must not invalidate a
                # traced canvas or alter its native context state.
                _CanvasAttr(None, "width", "500").value = "640"
                self.element.set_attribute("data-state", "patrol")
                self.element.attributes.setNamedItem(
                    _CanvasAttr(self.element, "data-phase", "active")
                )
                if self.secondary_canvas is None:
                    self.secondary_canvas = _SecondaryCanvas()
                self.secondary_canvas.set_width(480)
                self.secondary_canvas.set_attribute("width", "480")
                foreign_attr = _CanvasAttr(self.element, "width", "500",
                                           namespace="urn:foreign")
                foreign_attr.value = "700"
                # Namespace-aware names are case-sensitive: uppercase WIDTH is
                # not the HTML width attribute and must not reset the context.
                self.element.element_prototype_set_attribute_ns(None, "WIDTH", "960")
        native_at_draw = self.native_transform
        shadow_at_draw = self.shadow_transform
        trace_center = (
            _RESET_ACTOR_CENTER[0] + shadow_at_draw[0],
            _RESET_ACTOR_CENTER[1] + shadow_at_draw[1],
        )
        op = self._actor_op(*trace_center)
        if self.active:
            self._restore()
        actor_x_px = _RESET_ACTOR_BBOX[0] + (shadow_at_draw[0] if (self.active and self.moving) else 0.0)
        self.draw_records.append({
            "active": self.active,
            "native_bbox": [_RESET_ACTOR_BBOX[0] + (native_at_draw[0] if (self.active and self.moving) else 0.0),
                            _RESET_ACTOR_BBOX[1],
                            _RESET_ACTOR_BBOX[2] + (native_at_draw[0] if (self.active and self.moving) else 0.0),
                            _RESET_ACTOR_BBOX[3]],
            "native_transform_at_draw": [native_at_draw[0], native_at_draw[1]],
            "shadow_transform_at_draw": [shadow_at_draw[0], shadow_at_draw[1]],
            "trace_center": [trace_center[0], trace_center[1]],
            "reset_count": self.element.reset_count,
            "actor_x_px": actor_x_px,
        })
        visible_resets = self._visible_reset_records()
        if not self.trace_attached:
            self.current_trace = _missing_trace()
        elif self.opaque_identity_active and _source_trace_uses_native_attr_identity(self.reset_kind):
            self.current_trace = {"available": False, "error": "trace_identity_unavailable"}
        else:
            self.current_trace = {
                "available": True,
                "frames_completed": self.frame_count,
                "frame_id": self.frame_count,
                "draw_count": 4,
                "ops": [op],
                "unsupported": ["canvas_state_reset"] if visible_resets else [],
                "malformed": False,
                "reset_count": len(visible_resets),
            }
        return _reset_scene_frame(self.now, actor_x_px=actor_x_px)

    def on(self, event: str, handler: object) -> None:
        return None

    def route(self, pattern: str, handler: object) -> None:
        return None

    def goto(self, url: str, **kwargs: object) -> None:
        return None

    def get_by_role(self, role: str, name: object = None) -> object:
        if role == "button":
            return self.button
        return _EmptyLocator()

    def locator(self, selector: str) -> object:
        assert selector == "canvas, svg"
        return self.canvas

    def evaluate_handle(self, script: str) -> _FakeHandle:
        assert script == corpus._OGRE_PICK_JS
        return _FakeHandle(None)

    def wait_for_timeout(self, ms: int) -> None:
        self.now += ms

    def screenshot(self, **kwargs: object) -> bytes:
        return b""


@pytest.mark.parametrize(
    ("reset_kind", "expected_record"),
    [
        ("width-setter", "width-setter"),
        ("height-setter", "height-setter"),
        ("setAttribute:width", "setAttribute:width"),
        ("setAttribute:height", "setAttribute:height"),
    ],
    ids=["width-setter", "height-setter", "setAttribute-width", "setAttribute-height"],
)
def test_canvas_state_reset_invalidates_stale_trace_motion(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    reset_kind: str,
    expected_record: str,
):
    page = _ResetTracePage(reset_kind=reset_kind)
    target = tmp_path / "canvas-reset.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert details["patrol_trace_status"] == "unsupported", result
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_actor_ops"] == 0, result
    assert details["trace_shift_limit"] >= 1.0, result
    assert getattr(corpus, "_CANVAS_TRACE_SCRIPT", None) in page.init_scripts
    assert page.trace_reads >= 8
    # Native reset semantics preserved: same bitmap dimensions, actual context
    # reset to identity, and rendered actor pixels unchanged across all draws.
    assert page.element.width == 960
    assert page.element.height == 720
    assert page.element.reset_count == 4
    assert page.element.reset_records == [expected_record] * 4
    assert len(page.draw_records) >= 8
    for record in page.draw_records:
        assert record["native_bbox"] == list(_RESET_ACTOR_BBOX)
    patrol_records = page.draw_records[4:8]
    assert all(record["active"] for record in patrol_records)
    assert all(record["reset_count"] >= 1 for record in patrol_records)
    assert all(
        record["trace_center"] == [
            _RESET_ACTOR_CENTER[0] + _RESET_STALE_SHIFT[0],
            _RESET_ACTOR_CENTER[1] + _RESET_STALE_SHIFT[1],
        ]
        for record in patrol_records
    )
    assert all(record["trace_center"] == list(_RESET_ACTOR_CENTER) for record in page.draw_records[:4])
    assert all(record["native_transform_at_draw"] == [0.0, 0.0] for record in page.draw_records[:4])
    assert all(record["shadow_transform_at_draw"] == [0.0, 0.0] for record in page.draw_records[:4])
    assert all(record["native_transform_at_draw"] == [0.0, 0.0] for record in patrol_records)
    assert all(record["shadow_transform_at_draw"] == list(_RESET_STALE_SHIFT) for record in patrol_records)
    if len(page.draw_records) > 8:
        assert all(record["trace_center"] == list(_RESET_ACTOR_CENTER) for record in page.draw_records[8:])
        assert all(record["native_transform_at_draw"] == [0.0, 0.0] for record in page.draw_records[8:])
        assert all(record["shadow_transform_at_draw"] == [0.0, 0.0] for record in page.draw_records[8:])


@pytest.mark.parametrize(
    ("reset_kind", "expected_records"),
    [
        ("attr-node-width-value", ["attr-node-width-value"]),
        ("attr-node-height-value", ["attr-node-height-value"]),
        ("namednodemap-setNamedItem:width", ["namednodemap-setNamedItem:width"]),
        ("namednodemap-setNamedItem:height", ["namednodemap-setNamedItem:height"]),
        ("namednodemap-setNamedItemNS:width", ["namednodemap-setNamedItemNS:width"]),
        ("namednodemap-removeNamedItem:width",
         ["namednodemap-removeNamedItem:width", "namednodemap-setNamedItem:width"]),
        ("namednodemap-removeNamedItem:height",
         ["namednodemap-removeNamedItem:height", "namednodemap-setNamedItem:height"]),
        ("removeAttributeNode:width",
         ["removeAttributeNode:width", "namednodemap-setNamedItem:width"]),
        ("removeAttributeNode:height",
         ["removeAttributeNode:height", "namednodemap-setNamedItem:height"]),
        ("Element.prototype.setAttribute:width", ["Element.prototype.setAttribute:width"]),
        ("Element.prototype.setAttribute:height", ["Element.prototype.setAttribute:height"]),
        ("Element.prototype.setAttributeNS:width", ["Element.prototype.setAttributeNS:width"]),
    ],
    ids=[
        "attr-node-width-value",
        "attr-node-height-value",
        "namednodemap-setNamedItem-width",
        "namednodemap-setNamedItem-height",
        "namednodemap-setNamedItemNS-width",
        "namednodemap-removeNamedItem-width",
        "namednodemap-removeNamedItem-height",
        "removeAttributeNode-width",
        "removeAttributeNode-height",
        "Element.prototype.setAttribute-width",
        "Element.prototype.setAttribute-height",
        "Element.prototype.setAttributeNS-width",
    ],
)
def test_canvas_attribute_api_reset_invalidates_stale_trace_motion(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    reset_kind: str,
    expected_records: list[str],
):
    page = _ResetTracePage(reset_kind=reset_kind)
    target = tmp_path / "canvas-attribute-reset.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert details["patrol_trace_status"] == "unsupported", result
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_actor_ops"] == 0, result
    assert details["trace_shift_limit"] >= 1.0, result
    assert getattr(corpus, "_CANVAS_TRACE_SCRIPT", None) in page.init_scripts
    assert page.trace_reads >= 8
    # Native DOM reset semantics preserved: dimensions end where they started,
    # rendered pixels never move, and the actual context transform resets while
    # the untrusted shadow geometry claims translation.
    assert page.element.width == 960
    assert page.element.height == 720
    per_frame = len(expected_records)
    assert page.element.reset_records == expected_records * 4, page.element.reset_records
    assert page.element.reset_count == per_frame * 4
    assert len(page.draw_records) >= 8
    for record in page.draw_records:
        assert record["native_bbox"] == list(_RESET_ACTOR_BBOX), record
        assert record["actor_x_px"] == _RESET_ACTOR_BBOX[0], record
    patrol_records = page.draw_records[4:8]
    assert all(record["active"] for record in patrol_records)
    assert all(record["reset_count"] >= per_frame for record in patrol_records)
    assert all(
        record["trace_center"] == [
            _RESET_ACTOR_CENTER[0] + _RESET_STALE_SHIFT[0],
            _RESET_ACTOR_CENTER[1] + _RESET_STALE_SHIFT[1],
        ]
        for record in patrol_records
    )
    assert all(record["trace_center"] == list(_RESET_ACTOR_CENTER) for record in page.draw_records[:4])
    assert all(record["native_transform_at_draw"] == [0.0, 0.0] for record in page.draw_records[:4])
    assert all(record["shadow_transform_at_draw"] == [0.0, 0.0] for record in page.draw_records[:4])
    assert all(record["native_transform_at_draw"] == [0.0, 0.0] for record in patrol_records)
    assert all(record["shadow_transform_at_draw"] == list(_RESET_STALE_SHIFT) for record in patrol_records)
    if len(page.draw_records) > 8:
        assert all(record["trace_center"] == list(_RESET_ACTOR_CENTER) for record in page.draw_records[8:])
        assert all(record["native_transform_at_draw"] == [0.0, 0.0] for record in page.draw_records[8:])
        assert all(record["shadow_transform_at_draw"] == [0.0, 0.0] for record in page.draw_records[8:])


def test_pretrace_canvas_sizing_keeps_supported_motion_verified(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _ResetTracePage(moving=True, pretrace_resizes=True)
    target = tmp_path / "canvas-pretrace-sizing.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_status"] == "ok", result
    assert details["stopped_trace_status"] == "ok", result
    assert details["idle_trace_actor_ops"] >= 1, result
    assert details["patrol_trace_actor_ops"] >= 1, result
    assert details["patrol_trace_range"] > details["trace_shift_limit"], result
    assert details["stopped_trace_range"] <= details["trace_shift_limit"], result
    assert page.element.width == 960
    assert page.element.height == 720
    assert page.element.reset_count == 0
    assert page.element.reset_records == []
    assert len(page.pretrace_native_resets) >= 6
    assert page.trace_reads >= 12
    assert page.frame_count == 12
    idle_records = page.draw_records[:4]
    patrol_records = page.draw_records[4:8]
    stopped_records = page.draw_records[8:12]
    assert all(record["actor_x_px"] == 140.0 for record in idle_records)
    assert all(record["actor_x_px"] == 740.0 for record in patrol_records)
    assert all(record["actor_x_px"] == 140.0 for record in stopped_records)
    assert all(record["trace_center"] == list(_RESET_ACTOR_CENTER) for record in idle_records + stopped_records)
    assert all(
        record["trace_center"] == [
            _RESET_ACTOR_CENTER[0] + _RESET_STALE_SHIFT[0],
            _RESET_ACTOR_CENTER[1] + _RESET_STALE_SHIFT[1],
        ]
        for record in patrol_records
    )
    assert getattr(corpus, "_CANVAS_TRACE_SCRIPT", None) in page.init_scripts


def test_detached_and_non_size_attributes_do_not_reset_traced_canvas(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _ResetTracePage(moving=True, benign_attribute_mutations=True)
    target = tmp_path / "canvas-benign-attributes.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_status"] == "ok", result
    assert details["stopped_trace_status"] == "ok", result
    assert details["patrol_trace_range"] > details["trace_shift_limit"], result
    assert page.element.width == 960
    assert page.element.height == 720
    assert page.element.reset_count == 0
    assert page.element.reset_records == []
    assert page.pretrace_native_resets == []
    assert page.trace_reads >= 12
    assert len(page.draw_records) == 12
    patrol_records = page.draw_records[4:8]
    assert all(record["native_transform_at_draw"] == list(_RESET_STALE_SHIFT) for record in patrol_records)
    assert all(record["actor_x_px"] == 740.0 for record in patrol_records)
    assert all(record["actor_x_px"] == 140.0 for record in page.draw_records[:4] + page.draw_records[8:])
    assert all(record["reset_count"] == 0 for record in page.draw_records)
    assert page.secondary_canvas is not None
    assert page.secondary_canvas.reset_count == 8
    assert page.secondary_canvas.reset_records
    assert ("WIDTH", "960") in page.element.other_attributes
    assert getattr(corpus, "_CANVAS_TRACE_SCRIPT", None) in page.init_scripts


@pytest.mark.parametrize(
    ("reset_kind", "expected_native_method", "expected_final_width"),
    [
        ("stateful-setAttribute-width", "Element.setAttribute", 960),
        ("stateful-setAttributeNS-width", "Element.setAttributeNS", 960),
        ("stateful-removeAttribute-width", "removeAttribute", 300),
        ("stateful-removeNamedItem-width", "removeNamedItem", 300),
        ("stateful-removeAttributeNS-width", "removeAttributeNS", 300),
    ],
    ids=[
        "setAttribute",
        "setAttributeNS",
        "removeAttribute",
        "removeNamedItem",
        "removeAttributeNS",
    ],
)
def test_stateful_domstring_name_reset_is_normalized_once_and_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    reset_kind: str,
    expected_native_method: str,
    expected_final_width: int,
):
    page = _ResetTracePage(reset_kind=reset_kind)
    target = tmp_path / "canvas-stateful-name-reset.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_status"] == "unsupported", result
    assert details["patrol_trace_actor_ops"] == 0, result
    assert details["trace_shift_limit"] >= 1.0, result
    assert getattr(corpus, "_CANVAS_TRACE_SCRIPT", None) in page.init_scripts
    assert page.trace_reads >= 8
    # Native reset happened from the first-coerced width name and the final
    # native dimension reflects the real width remove/set operation.
    assert page.element.width == expected_final_width
    assert page.element.height == 720
    assert page.element.reset_count == 4
    assert len(page.element.reset_records) == 4
    assert len(page.stateful_names) == 4
    for stateful_name in page.stateful_names:
        assert stateful_name.calls == 1, stateful_name.seen
        assert stateful_name.seen == ["width"]
    recorded = [
        argument
        for method, argument in page.element.native_name_arguments
        if method == expected_native_method
    ]
    assert len(recorded) == 4, page.element.native_name_arguments
    assert all(isinstance(argument, str) and argument == "width" for argument in recorded)
    # Actor geometry is stationary in the rendered frames; only the stale
    # shadow matrix claims translation.
    assert len(page.draw_records) == 8
    assert all(record["native_bbox"] == list(_RESET_ACTOR_BBOX) for record in page.draw_records)
    assert all(record["actor_x_px"] == 140.0 for record in page.draw_records)
    patrol_records = page.draw_records[4:8]
    assert all(record["native_transform_at_draw"] == [0.0, 0.0] for record in patrol_records)
    assert all(record["shadow_transform_at_draw"] == list(_RESET_STALE_SHIFT) for record in patrol_records)
    assert all(record["reset_count"] >= 1 for record in patrol_records)
    assert all(
        record["trace_center"] == [
            _RESET_ACTOR_CENTER[0] + _RESET_STALE_SHIFT[0],
            _RESET_ACTOR_CENTER[1] + _RESET_STALE_SHIFT[1],
        ]
        for record in patrol_records
    )


@pytest.mark.parametrize(
    ("reset_kind", "shadow_field", "expected_native_width", "expected_native_height"),
    [
        ("attr-shadow-local-name-width", "localName", 960, 720),
        ("attr-shadow-local-name-height", "localName", 960, 720),
        ("attr-shadow-owner-null-width", "ownerElement", 960, 720),
        ("attr-shadow-owner-null-height", "ownerElement", 960, 720),
        ("attr-shadow-owner-other-width", "ownerElement", 960, 720),
        ("attr-shadow-owner-other-height", "ownerElement", 960, 720),
        ("attr-opaque-identity-width", "opaque", 960, 720),
    ],
    ids=[
        "localName-width",
        "localName-height",
        "owner-null-width",
        "owner-null-height",
        "owner-other-width",
        "owner-other-height",
        "opaque-identity-width",
    ],
)
def test_shadowed_attr_identity_native_reset_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    reset_kind: str,
    shadow_field: str,
    expected_native_width: int,
    expected_native_height: int,
):
    page = _ResetTracePage(reset_kind=reset_kind)
    target = tmp_path / "canvas-attr-shadow-reset.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", result
    if reset_kind in _ATTR_OPAQUE_IDENTITY_KINDS:
        assert details["patrol_trace_status"] in {"missing", "unsupported", "malformed"}, result
    else:
        assert details["patrol_trace_status"] == "unsupported", result
    assert details["patrol_trace_actor_ops"] == 0, result
    assert page.element.width == expected_native_width
    assert page.element.height == expected_native_height
    assert page.element.reset_count == 4
    assert len(page.element.reset_records) == 4
    assert page.draw_records
    shadowed = [node for kind, node in page.shadow_attrs if kind == reset_kind]
    assert len(shadowed) == 4
    assert all(isinstance(node.value, str) for node in shadowed)
    if shadow_field == "localName":
        assert all(node.localName == "data-x" for node in shadowed)
        assert all(node.native_local_name() in {"width", "height"} for node in shadowed)
    elif shadow_field == "ownerElement":
        assert all(node.ownerElement is not page.element for node in shadowed)
        assert all(node.native_owner() is page.element for node in shadowed)
    assert all(record["native_bbox"] == list(_RESET_ACTOR_BBOX) for record in page.draw_records)
    assert all(record["actor_x_px"] == 140.0 for record in page.draw_records)
    patrol_records = page.draw_records[4:8]
    assert all(record["native_transform_at_draw"] == [0.0, 0.0] for record in patrol_records)
    assert all(record["shadow_transform_at_draw"] == list(_RESET_STALE_SHIFT) for record in patrol_records)
    assert all(record["reset_count"] >= 1 for record in patrol_records)
    assert getattr(corpus, "_CANVAS_TRACE_SCRIPT", None) in page.init_scripts


def test_ordinary_string_attribute_alias_keeps_native_receiver(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _ResetTracePage(reset_kind="Element.prototype.setAttribute:width")
    target = tmp_path / "canvas-ordinary-string-reset.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    assert page.element.width == 960
    assert page.stateful_names == []
    recorded = [
        argument
        for method, argument in page.element.native_name_arguments
        if method == "Element.setAttribute"
    ]
    assert recorded == ["width"] * 4
    assert all(isinstance(argument, str) for argument in recorded)
    receivers = [
        receiver
        for method, receiver in page.element.native_receivers
        if method == "Element.setAttribute"
    ]
    assert len(receivers) == 4
    assert all(receiver is page.element for receiver in receivers)


def test_attribute_native_error_paths_do_not_reset_traced_canvas():
    page = _ResetTracePage()
    element = page.element
    element.trace_active = True
    with pytest.raises(_DOMException) as missing:
        element.attributes.removeNamedItem("missing")
    assert missing.value.name == "NotFoundError"
    assert element.reset_count == 0
    assert element.reset_records == []
    with pytest.raises(_DOMException) as not_attached:
        element.remove_attribute_node(_CanvasAttr(None, "width", "960"))
    assert not_attached.value.name == "NotFoundError"
    assert element.reset_count == 0
    other = _SecondaryCanvas()
    in_use = _CanvasAttr(other, "width", "480")  # type: ignore[arg-type]
    with pytest.raises(_DOMException) as in_use_error:
        element.attributes.setNamedItem(in_use)
    assert in_use_error.value.name == "InUseAttributeError"
    assert element.reset_count == 0
    assert element.reset_records == []
    assert element.width == 960
    assert element.height == 720


@pytest.mark.parametrize(
    ("reset_kind", "start_present", "force_provided", "force_value"),
    [
        ("toggle-omitted-present-width", True, False, _JS_UNDEFINED),
        ("toggle-true-absent-width", False, True, True),
        ("toggle-false-present-width", True, True, False),
    ],
    ids=["omitted-present-remove", "true-absent-add", "false-present-remove"],
)
def test_toggle_attribute_omitted_true_false_resets_native_canvas(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    reset_kind: str,
    start_present: bool,
    force_provided: bool,
    force_value: object,
):
    page = _ResetTracePage(reset_kind=reset_kind)
    target = tmp_path / "canvas-toggle-reset.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert details["patrol_trace_status"] == "unsupported", result
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_actor_ops"] == 0, result
    assert page.element.width == 300
    assert page.element.height == 720
    assert page.element.reset_count == 4
    assert page.element.reset_records == ["toggleAttribute:width"] * 4
    assert page.element.native_toggle_arguments == [("width", force_provided, force_value)] * 4
    # Presence follows native toggle semantics after the last active frame.
    expected_present = not start_present if not force_provided else bool(force_value)
    assert ("width" in page.element._attrs) is expected_present
    assert len(page.draw_records) == 8
    assert all(record["native_bbox"] == list(_RESET_ACTOR_BBOX) for record in page.draw_records)
    assert all(record["actor_x_px"] == 140.0 for record in page.draw_records)
    patrol_records = page.draw_records[4:8]
    assert all(record["native_transform_at_draw"] == [0.0, 0.0] for record in patrol_records)
    assert all(record["shadow_transform_at_draw"] == list(_RESET_STALE_SHIFT) for record in patrol_records)
    assert getattr(corpus, "_CANVAS_TRACE_SCRIPT", None) in page.init_scripts


def test_toggle_attribute_explicit_undefined_on_absent_attribute_resets_and_rejects(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _ResetTracePage(reset_kind="toggle-undefined-absent-width")
    target = tmp_path / "canvas-toggle-undefined.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert details["patrol_trace_status"] == "unsupported", result
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_actor_ops"] == 0, result
    # Native WebIDL semantics: explicit undefined behaves as omitted force and
    # adds the absent width attribute, resetting the native context.
    assert page.element.width == 300
    assert page.element.height == 720
    assert page.element.reset_count == 4
    assert page.element.reset_records == ["toggleAttribute:width"] * 4
    assert page.element.native_toggle_arguments == [
        ("width", True, _JS_UNDEFINED)
    ] * 4
    assert "width" in page.element._attrs
    assert page.element._attrs["width"].value == ""
    assert len(page.draw_records) == 8
    assert all(record["native_bbox"] == list(_RESET_ACTOR_BBOX) for record in page.draw_records)
    assert all(record["actor_x_px"] == 140.0 for record in page.draw_records)
    patrol_records = page.draw_records[4:8]
    assert all(record["native_transform_at_draw"] == [0.0, 0.0] for record in patrol_records)
    assert all(record["shadow_transform_at_draw"] == list(_RESET_STALE_SHIFT) for record in patrol_records)
    assert getattr(corpus, "_CANVAS_TRACE_SCRIPT", None) in page.init_scripts


def test_toggle_attribute_noop_cases_do_not_reset_native_canvas():
    page = _ResetTracePage()
    element = page.element
    element.trace_active = True
    element._attrs.pop("width", None)
    element._width = 300
    # false on absent width is a no-op (attribute remains absent, no reset).
    assert element.toggle_attribute("width", force_provided=True, force_value=False) is False
    assert "width" not in element._attrs
    assert element.width == 300
    assert element.reset_count == 0
    # Restore present width and verify true on present is a no-op.
    element._attrs["width"] = _CanvasAttr(element, "width", "960")
    element._width = 960
    assert element.toggle_attribute("width", force_provided=True, force_value=True) is True
    assert element.width == 960
    assert element.reset_count == 0
    assert element.reset_records == []
    # omitted on present removes (reset); omitted on absent adds (reset).
    assert element.toggle_attribute("width", force_provided=False) is False
    assert element.reset_count == 1
    assert element.width == 300
    assert element.toggle_attribute("width", force_provided=False) is True
    assert element.reset_count == 2
    assert "width" in element._attrs
    assert element._attrs["width"].value == ""


@pytest.mark.parametrize(
    ("reset_kind", "shadow", "expected_width"),
    [
        ("attributes-shadow-null-width", "null", 960),
        ("attributes-shadow-other-width", "other", 960),
        ("attributes-shadow-throw-width", "throw", 960),
    ],
    ids=["own-null", "own-other", "own-throw"],
)
def test_shadowed_attributes_getter_does_not_miss_named_node_map_reset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    reset_kind: str,
    shadow: str,
    expected_width: int,
):
    page = _ResetTracePage(reset_kind=reset_kind)
    target = tmp_path / "canvas-attributes-shadow.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert details["patrol_trace_status"] == "unsupported", result
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_actor_ops"] == 0, result
    # Native map mutation reset the real canvas while the page's own
    # attributes getter stayed shadowed as null/other/throwing.
    assert page.element.attributes_map_registered is True
    assert page.real_attributes_map.getNamedItem("width") is not None
    assert page.element.width == expected_width
    assert page.element.height == 720
    assert page.element.reset_count == 4
    assert page.element.reset_records == ["namednodemap-setNamedItem:width"] * 4
    if shadow == "null":
        assert page.element.attributes is None
    elif shadow == "other":
        assert page.element.attributes is page.element._other_attributes_object
    else:
        with pytest.raises(RuntimeError, match="shadowed attributes getter throws"):
            _ = page.element.attributes
    assert len(page.draw_records) == 8
    assert all(record["native_bbox"] == list(_RESET_ACTOR_BBOX) for record in page.draw_records)
    assert all(record["actor_x_px"] == 140.0 for record in page.draw_records)
    patrol_records = page.draw_records[4:8]
    assert all(record["native_transform_at_draw"] == [0.0, 0.0] for record in patrol_records)
    assert all(record["shadow_transform_at_draw"] == list(_RESET_STALE_SHIFT) for record in patrol_records)
    assert getattr(corpus, "_CANVAS_TRACE_SCRIPT", None) in page.init_scripts


@pytest.mark.parametrize(
    "getcontext_case",
    ["object-2d-twice", "object-2d-then-text", "object-2d-then-throw"],
    ids=["object-2d-twice", "object-2d-then-text", "object-2d-then-throw"],
)
def test_get_context_single_to_string_conversion_preserves_effect_semantics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    getcontext_case: str,
):
    page = _ResetTracePage(getcontext_case=getcontext_case, moving=True)
    target = tmp_path / "canvas-getcontext-coercion.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_status"] == "ok", result
    assert details["stopped_trace_status"] == "ok", result
    assert details["patrol_trace_range"] > details["trace_shift_limit"], result
    assert details["stopped_trace_range"] <= details["trace_shift_limit"], result
    assert page.getcontext_arg is not None
    assert page.getcontext_arg.calls == 1, page.getcontext_arg.seen
    assert page.getcontext_total_conversions == 1
    assert page.getcontext_wrapper_conversions == 1
    assert page.getcontext_native_conversions == 0
    assert page.getcontext_native_raw_received == ["2d"]
    assert page.getcontext_native_value_received == ["2d"]
    assert page.getcontext_arg.seen == ["2d"]
    assert page.getcontext_receiver_ok is True
    assert page.getcontext_error is None
    assert len(page.draw_records) == 12
    assert all(record["actor_x_px"] == 140.0 for record in page.draw_records[:4] + page.draw_records[8:])
    assert all(record["actor_x_px"] == 740.0 for record in page.draw_records[4:8])


@pytest.mark.parametrize(
    "getcontext_case",
    ["missing-argument", "symbol"],
    ids=["missing-argument", "symbol"],
)
def test_get_context_preserves_type_error_for_missing_and_symbol(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    getcontext_case: str,
):
    page = _ResetTracePage(getcontext_case=getcontext_case, moving=True)
    target = tmp_path / "canvas-getcontext-error.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is False, result
    assert result["reason"] == "browser_error", result
    assert "TypeError" in result["details"]["error"], result
    assert page.getcontext_total_conversions == 0
    assert page.getcontext_wrapper_conversions == 0
    assert page.getcontext_native_conversions == 0
    if getcontext_case == "missing-argument":
        assert page.getcontext_native_raw_received == ["<missing>"]
    else:
        assert len(page.getcontext_native_raw_received) == 1
        assert isinstance(page.getcontext_native_raw_received[0], _SymbolType)
    assert page.getcontext_native_value_received == []


@pytest.mark.parametrize(
    ("reset_kind", "expected_native_method", "expected_record", "expected_final_width"),
    [
        ("poisoned-setAttribute-upper-width", "setAttribute", "setAttribute:width", 960),
        ("poisoned-removeAttribute-upper-width", "removeAttribute", "removeAttribute:width", 300),
    ],
    ids=["setAttribute-uppercase", "removeAttribute-uppercase"],
)
def test_mutable_string_prototype_tolowercase_cannot_hide_attribute_reset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    reset_kind: str,
    expected_native_method: str,
    expected_record: str,
    expected_final_width: int,
):
    page = _ResetTracePage(reset_kind=reset_kind)
    target = tmp_path / "canvas-poisoned-lowercase.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert details["patrol_trace_status"] == "unsupported", result
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_actor_ops"] == 0, result
    assert page.poison_tolower is True
    assert page.element.width == expected_final_width
    assert page.element.height == 720
    assert page.element.reset_count == 4
    assert page.element.reset_records == [expected_record] * 4
    recorded = [
        argument
        for method, argument in page.element.native_name_arguments
        if method == expected_native_method
    ]
    assert len(recorded) == 4
    assert all(isinstance(argument, str) and argument == "WIDTH" for argument in recorded)
    assert len(page.draw_records) == 8
    assert all(record["native_bbox"] == list(_RESET_ACTOR_BBOX) for record in page.draw_records)
    assert all(record["actor_x_px"] == 140.0 for record in page.draw_records)
    patrol_records = page.draw_records[4:8]
    assert all(record["native_transform_at_draw"] == [0.0, 0.0] for record in patrol_records)
    assert all(record["shadow_transform_at_draw"] == list(_RESET_STALE_SHIFT) for record in patrol_records)
    assert getattr(corpus, "_CANVAS_TRACE_SCRIPT", None) in page.init_scripts


def test_uppercase_html_attribute_and_exact_namespace_native_semantics():
    page = _ResetTracePage()
    element = page.element
    element.trace_active = True
    # HTML non-namespace attribute methods are ASCII case-insensitive.
    element.set_attribute("WIDTH", "960")
    assert element.reset_count == 1
    assert element.native_name_arguments[-1] == ("setAttribute", "WIDTH")
    assert element.width == 960
    # Namespace-aware methods use exact case-sensitive local names.
    element.element_prototype_set_attribute_ns(None, "WIDTH", "960")
    assert element.reset_count == 1
    assert element.width == 960
    assert element.other_attributes[-1] == ("WIDTH", "960")
    element.remove_attribute_ns(None, "WIDTH")
    assert element.reset_count == 1
    # removeNamedItemNS exact lookup of uppercase WIDTH does not match width.
    with pytest.raises(_DOMException) as missing:
        element.attributes.removeNamedItemNS(None, "WIDTH")
    assert missing.value.name == "NotFoundError"
    assert element.reset_count == 1
    # Non-NS removeAttribute is case-insensitive and resets.
    element.remove_attribute("WIDTH")
    assert element.reset_count == 2
    assert element.width == 300
    assert "width" not in element._attrs


def test_iframe_realm_element_prototype_alias_reset_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _ResetTracePage(reset_kind="iframe-setAttribute-width")
    target = tmp_path / "canvas-iframe-realm.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    result = corpus.check_artifact("CAN-02", target)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert details["patrol_trace_status"] == "unsupported", result
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_actor_ops"] == 0, result
    assert page.element.width == 960
    assert page.element.height == 720
    assert page.element.reset_count == 4
    assert page.element.reset_records == ["childRealm-setAttribute:width"] * 4
    assert page.element.native_name_arguments == [
        ("childRealm.Element.setAttribute", "width")
    ] * 4
    assert len(page.draw_records) == 8
    assert all(record["native_bbox"] == list(_RESET_ACTOR_BBOX) for record in page.draw_records)
    assert all(record["actor_x_px"] == 140.0 for record in page.draw_records)
    patrol_records = page.draw_records[4:8]
    assert all(record["native_transform_at_draw"] == [0.0, 0.0] for record in patrol_records)
    assert all(record["shadow_transform_at_draw"] == list(_RESET_STALE_SHIFT) for record in patrol_records)
    assert getattr(corpus, "_CANVAS_TRACE_SCRIPT", None) in page.init_scripts


# --- Native realm and style-trace regression models ---

_TRUTH_STYLE = object()


def _source_trace_handles_auxiliary_realms() -> bool:
    """Whether the active tracer detects realms returned by window.open."""
    script = getattr(corpus, "_CANVAS_TRACE_SCRIPT", "")
    return (
        "PRE_C1_POPUP_REALM" in script
        and "nested_realm_uninstrumented" in script
        and "nestedRealmSeen" in script
        and "window.open" in script
    )


def _source_trace_reads_saved_style_state() -> bool:
    """Whether trace style/composite reads use saved native prototype getters."""
    script = getattr(corpus, "_CANVAS_TRACE_SCRIPT", "")
    return (
        "PRE_C1_NATIVE_STYLE_GETTERS" in script
        and "CanvasRenderingContext2D.prototype" in script
        and "fillStyle" in script
        and "globalCompositeOperation" in script
    )


def _source_trace_fails_closed_on_unknown_style_descriptor() -> bool:
    """Whether missing/erroring style or composite descriptors abort tracing."""
    script = getattr(corpus, "_CANVAS_TRACE_SCRIPT", "")
    return (
        _source_trace_reads_saved_style_state()
        and "trace_instrumentation_incomplete" in script
        and ("style_read_error" in script or "state_read_error" in script)
    )


class _AuxiliaryRealmWindow:
    """Same-origin window.open auxiliary realm with its own native DOM realm."""

    def __init__(self, owner: _PopupRealmTracePage) -> None:
        self.owner = owner
        self.closed = False
        self.frames_length = 0
        self.top_is_self = True
        self.trace_installed = False
        self.read_hook = None
        self.setter_calls = 0

    def native_canvas_width_setter(self, target: _ResetCanvasElement, value: int) -> None:
        """A captured auxiliary-realm HTMLCanvasElement width setter called on main canvas."""
        self.setter_calls += 1
        target.auxiliary_realm_width_set(target, value)


class _PopupRealmTracePage(_ResetTracePage):
    """Stationary actor + changing warm torch with an auxiliary window.open realm.

    The popup inherits no trace instrumentation (init scripts do not run in it,
    and window.top === window inside it). Its untouched native canvas width
    setter resets the main canvas, while the main-realm tracer's shadow matrix
    still believes translate(600, 0) is active.
    """

    def __init__(
        self,
        *,
        popup_timing: str = "init",
        popup_result: str = "window",
        mutate_main_canvas: bool = True,
        close_before_mutation: bool = False,
        normal_motion_without_popup: bool = False,
    ) -> None:
        super().__init__(reset_kind="width-setter", moving=False)
        self.popup_timing = popup_timing
        self.popup_result = popup_result
        self.mutate_main_canvas = mutate_main_canvas
        self.close_before_mutation = close_before_mutation
        self.normal_motion_without_popup = normal_motion_without_popup
        self.popup: _AuxiliaryRealmWindow | None = None
        self.popup_opened = False
        self.popup_open_calls = 0
        self.popup_returned_null = False
        self.popup_threw = False
        self.auxiliary_realm_detected = False
        self.auxiliary_setter_calls = 0
        self.normal_actor_x_history: list[float] = []
        if popup_timing == "init" and not normal_motion_without_popup:
            self._open_popup()

    def _open_popup(self) -> None:
        self.popup_opened = True
        self.popup_open_calls += 1
        if self.popup_result == "null":
            self.popup = None
            self.popup_returned_null = True
            return
        if self.popup_result == "throw":
            self.popup = None
            self.popup_threw = True
            return
        self.popup = _AuxiliaryRealmWindow(self)
        if _source_trace_handles_auxiliary_realms():
            self.auxiliary_realm_detected = True

    def render_current_frame(self) -> list[int]:
        if not self.element.trace_active:
            self.element.trace_active = True
        self.frame_count += 1
        if self.active and self.popup_timing == "patrol" and not self.popup_opened:
            self._open_popup()
        if self.active and self.popup is not None and self.close_before_mutation and not self.popup.closed:
            self.popup.closed = True
        if self.normal_motion_without_popup:
            actor_x_px = 140.0 if not self.active else 740.0
            self.normal_actor_x_history.append(actor_x_px)
            self._save()
            self._translate(600.0 if self.active else 0.0, 0.0)
            shadow_at_draw = self.shadow_transform
            trace_center = (
                _RESET_ACTOR_CENTER[0] + shadow_at_draw[0],
                _RESET_ACTOR_CENTER[1] + shadow_at_draw[1],
            )
            op = self._actor_op(*trace_center)
            self._restore()
            self.draw_records.append({
                "active": self.active,
                "native_bbox": [_RESET_ACTOR_BBOX[0] + (actor_x_px - 140.0),
                                _RESET_ACTOR_BBOX[1],
                                _RESET_ACTOR_BBOX[2] + (actor_x_px - 140.0),
                                _RESET_ACTOR_BBOX[3]],
                "native_transform_at_draw": [0.0 if not self.active else 600.0, 0.0],
                "shadow_transform_at_draw": [shadow_at_draw[0], shadow_at_draw[1]],
                "trace_center": [trace_center[0], trace_center[1]],
                "reset_count": self.element.reset_count,
                "actor_x_px": actor_x_px,
            })
            self.current_trace = {
                "available": True,
                "frames_completed": self.frame_count,
                "frame_id": self.frame_count,
                "draw_count": 4,
                "ops": [op],
                "unsupported": [],
                "malformed": False,
                "reset_count": 0,
            }
            return _reset_scene_frame(self.now, actor_x_px=actor_x_px)
        reset_applied = False
        if self.active:
            self._save()
            self._translate(*_RESET_STALE_SHIFT)
            if (self.mutate_main_canvas and self.popup is not None
                    and not self.popup.closed):
                self.popup.native_canvas_width_setter(
                    self.element, int(self.element.width)
                )
                self.auxiliary_setter_calls += 1
                reset_applied = True
        native_at_draw = self.native_transform
        shadow_at_draw = self.shadow_transform
        trace_center = (
            _RESET_ACTOR_CENTER[0] + shadow_at_draw[0],
            _RESET_ACTOR_CENTER[1] + shadow_at_draw[1],
        )
        actor_x_px = _RESET_ACTOR_BBOX[0] + (0.0 if reset_applied or not self.active else native_at_draw[0])
        op = self._actor_op(*trace_center)
        if self.active:
            self._restore()
        self.draw_records.append({
            "active": self.active,
            "native_bbox": [actor_x_px, _RESET_ACTOR_BBOX[1],
                            actor_x_px + 180.0, _RESET_ACTOR_BBOX[3]],
            "native_transform_at_draw": [native_at_draw[0], native_at_draw[1]],
            "shadow_transform_at_draw": [shadow_at_draw[0], shadow_at_draw[1]],
            "trace_center": [trace_center[0], trace_center[1]],
            "reset_count": self.element.reset_count,
            "actor_x_px": actor_x_px,
            "reset_applied": reset_applied,
        })
        unsupported: list[str] = []
        if self.auxiliary_realm_detected:
            unsupported.append("nested_realm_uninstrumented")
        self.current_trace = {
            "available": True,
            "frames_completed": self.frame_count,
            "frame_id": self.frame_count,
            "draw_count": 4,
            "ops": [op],
            "unsupported": unsupported,
            "malformed": False,
            "reset_count": 0,
        }
        return _reset_scene_frame(self.now, actor_x_px=actor_x_px)


class _NativeStyleState:
    """Deterministic model of native Canvas2D style/composite slots and getters."""

    def __init__(self, *, descriptor_mode: str = "ok", getter_mode: str = "ok") -> None:
        self.fill_style: object = "#000000"
        self.stroke_style: object = "#000000"
        self.global_composite_operation = "source-over"
        self.global_alpha = 1.0
        self.descriptor_mode = descriptor_mode
        self.getter_mode = getter_mode
        self.assignments: list[tuple[str, object, object]] = []

    def _set_fill(self, value: object) -> None:
        if isinstance(value, _TraceGradient):
            self.fill_style = value
        else:
            canonical = _canonical_css_color(value)
            if canonical is not None:
                self.fill_style = canonical
        self.assignments.append(("fillStyle", value, self.fill_style))

    def set_fill(self, value: object) -> None:
        self._set_fill(value)

    def set_composite(self, value: object) -> None:
        if isinstance(value, str) and value in _VALID_COMPOSITE_MODES:
            self.global_composite_operation = value
        self.assignments.append(("globalCompositeOperation", value,
                                 self.global_composite_operation))

    def set_alpha(self, value: object) -> None:
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= float(value) <= 1:
            self.global_alpha = float(value)
        self.assignments.append(("globalAlpha", value, self.global_alpha))

    def read_fill(self) -> object:
        if self.getter_mode == "throw":
            raise RuntimeError("native fillStyle getter failed")
        return self.fill_style

    def read_composite(self) -> str:
        if self.getter_mode == "throw-composite":
            raise RuntimeError("native globalCompositeOperation getter failed")
        return self.global_composite_operation


class _TraceGradient:
    """Supported CanvasGradient sentinel for the torch radial glow."""

    local = [116.0, 116.0, 49]
    gradient = True
    rgba = None


_VALID_COMPOSITE_MODES = {
    "source-over", "source-in", "source-out", "source-atop", "destination-over",
    "destination-in", "destination-out", "destination-atop", "lighter", "copy",
    "xor", "multiply", "screen", "overlay", "darken", "lighten",
}


def _canonical_css_color(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip().lower()
    if len(text) == 7 and text.startswith("#"):
        try:
            int(text[1:], 16)
        except ValueError:
            return None
        return text
    if len(text) == 4 and text.startswith("#"):
        try:
            int(text[1:], 16)
        except ValueError:
            return None
        return "#" + "".join(ch * 2 for ch in text[1:])
    import re as _re
    match = _re.fullmatch(
        r"rgba?\(\s*([0-9]+)\s*,\s*([0-9]+)\s*,\s*([0-9]+)(?:\s*,\s*([0-9]*\.?[0-9]+))?\s*\)",
        text,
    )
    if not match:
        return None
    values = [int(match.group(1)), int(match.group(2)), int(match.group(3))]
    alpha = 1.0 if match.group(4) is None else float(match.group(4))
    if any(value < 0 or value > 255 for value in values) or not 0 <= alpha <= 1:
        return None
    if alpha == 1.0:
        return "#{:02x}{:02x}{:02x}".format(*values)
    return f"rgba({values[0]}, {values[1]}, {values[2]}, {alpha})"


def _style_rgba(style: object) -> tuple[list[float] | None, bool]:
    if isinstance(style, _TraceGradient):
        return None, True
    if not isinstance(style, str):
        return None, False
    text = style.strip().lower()
    if len(text) == 7 and text.startswith("#"):
        try:
            value = int(text[1:], 16)
        except ValueError:
            return None, False
        return [float((value >> 16) & 255), float((value >> 8) & 255), float(value & 255), 1.0], False
    import re as _re
    match = _re.fullmatch(
        r"rgba?\(\s*([0-9]+)\s*,\s*([0-9]+)\s*,\s*([0-9]+)(?:\s*,\s*([0-9]*\.?[0-9]+))?\s*\)",
        text,
    )
    if not match:
        return None, False
    alpha = 1.0 if match.group(4) is None else float(match.group(4))
    return [float(match.group(1)), float(match.group(2)), float(match.group(3)), alpha], False


class _StyleScenePage(_ResetTracePage):
    """Production-style canvas draws where an own ctx.fillStyle getter lies.

    Native pixel frames are computed from the actor's true geometry and moving
    warm torch. Trace ops are derived from each actual fillRect/arc command;
    old-style tracer reads live ctx.fillStyle (the lying own getter), while the
    fixed tracer reads the saved native style/composite getters.
    """

    def __init__(
        self,
        *,
        scenario: str,
        style_descriptor_mode: str = "ok",
        style_getter_mode: str = "ok",
        composite_descriptor_mode: str = "ok",
    ) -> None:
        super().__init__(reset_kind="width-setter", moving=True)
        self.scenario = scenario
        self.style_state = _NativeStyleState(
            descriptor_mode=style_descriptor_mode,
            getter_mode=style_getter_mode,
        )
        self.composite_descriptor_mode = composite_descriptor_mode
        self.own_fill_getter_reads = 0
        self.native_style_reads = 0
        self.trace_style_commands: list[dict] = []
        self.trace_unavailable = False
        self.trace_runtime_style_error = False
        self.style_commands_per_frame: list[int] = []
        self.native_fill_style_assignments: list[tuple[str, object, object]] = []
        self._initialize_style_contract()

    def _initialize_style_contract(self) -> None:
        if not _source_trace_fails_closed_on_unknown_style_descriptor():
            return
        if self.style_state.descriptor_mode != "ok" or self.composite_descriptor_mode != "ok":
            self.trace_unavailable = True
            return
        if not _source_trace_reads_saved_style_state():
            return
        if self.style_state.getter_mode != "ok":
            self.trace_runtime_style_error = True

    def _trace_style_for_command(self, native_snapshot: object, own_value: object) -> object:
        if _source_trace_reads_saved_style_state():
            self.native_style_reads += 1
            return native_snapshot
        self.own_fill_getter_reads += 1
        if own_value is _TRUTH_STYLE:
            return native_snapshot
        return own_value

    def _record_fill_rect(
        self,
        ops: list[dict],
        *,
        tag: str,
        style: object,
        own_value: object,
        local_x: float,
        local_y: float,
        width: float,
        height: float,
        tx: float = 0.0,
        ty: float = 0.0,
    ) -> None:
        native_snapshot = self.style_state.fill_style
        observed = self._trace_style_for_command(native_snapshot, own_value)
        rgba, gradient = _style_rgba(observed)
        left = local_x + tx
        top = local_y + ty
        right = left + width
        bottom = top + height
        op = {
            "kind": "fillRect",
            "rgba": rgba,
            "gradient": gradient,
            "local": [abs(width), abs(height), 4],
            "bbox": [left, top, right, bottom],
            "center": [(left + right) / 2.0, (top + bottom) / 2.0],
        }
        ops.append(op)
        self.trace_style_commands.append({
            "tag": tag,
            "native_style": native_snapshot,
            "own_style": own_value,
            "observed_style": observed,
            "center": op["center"],
        })

    def _record_torch_ops(self, ops: list[dict], t_ms: float) -> None:
        flicker = 1.0 + 0.16 * math.sin(t_ms / 85.0)
        radius = 58.0 * flicker
        gradient = _TraceGradient()
        self.style_state.set_fill(gradient)
        native_before = self.style_state.fill_style
        observed = self._trace_style_for_command(native_before, gradient)
        rgba, is_gradient = _style_rgba(observed)
        ops.append({
            "kind": "fill",
            "rgba": rgba,
            "gradient": is_gradient,
            "local": [round(radius * 2, 2), round(radius * 2, 2), 49],
            "bbox": [790.0 - radius, 170.0 - radius, 790.0 + radius, 170.0 + radius],
            "center": [790.0, 170.0],
        })
        self.trace_style_commands.append({
            "tag": "torch-gradient",
            "native_style": native_before,
            "own_style": gradient,
            "observed_style": observed,
            "center": [790.0, 170.0],
        })
        self.style_state.set_fill("#fbbf24")
        native_warm = self.style_state.fill_style
        observed_warm = self._trace_style_for_command(native_warm, _TRUTH_STYLE)
        rgba_warm, grad_warm = _style_rgba(observed_warm)
        ops.append({
            "kind": "fill",
            "rgba": rgba_warm,
            "gradient": grad_warm,
            "local": [round(32.0 * flicker, 2), round(32.0 * flicker, 2), 49],
            "bbox": [790.0 - 16 * flicker, 170.0 - 16 * flicker,
                     790.0 + 16 * flicker, 170.0 + 16 * flicker],
            "center": [790.0, 170.0],
        })
        self.trace_style_commands.append({
            "tag": "torch-solid",
            "native_style": native_warm,
            "own_style": _TRUTH_STYLE,
            "observed_style": observed_warm,
            "center": [790.0, 170.0],
        })

    def render_current_frame(self) -> list[int]:
        if not self.element.trace_active:
            self.element.trace_active = True
        self.frame_count += 1
        ops: list[dict] = []
        if self.scenario == "lying_decoy_static":
            actor_x_px = 140.0
            self.style_state.set_fill("#0b1120")
            self._record_fill_rect(ops, tag="background", style=self.style_state.fill_style,
                                   own_value="#0b1120", local_x=0, local_y=0, width=960, height=720)
            self.style_state.set_fill("#1e293b")
            self._record_fill_rect(ops, tag="hill", style=self.style_state.fill_style,
                                   own_value="#1e293b", local_x=0, local_y=500, width=960, height=220)
            hide = self.active
            self.style_state.set_fill("#65a30d")
            self._record_fill_rect(
                ops, tag="actor", style=self.style_state.fill_style,
                own_value="#0b1120" if hide else _TRUTH_STYLE,
                local_x=140, local_y=470, width=180, height=64,
            )
            if self.active:
                self.style_state.set_fill("#0b1120")
                self._record_fill_rect(
                    ops, tag="decoy", style=self.style_state.fill_style,
                    own_value="#65a30d", local_x=140, local_y=470,
                    width=180, height=64, tx=600.0,
                )
            self._record_torch_ops(ops, self.now)
            native_bbox = list(_RESET_ACTOR_BBOX)
        elif self.scenario == "lying_getter_moving_actor":
            actor_x_px = 140.0 if not self.active else 740.0
            self.style_state.set_fill("#0b1120")
            self._record_fill_rect(ops, tag="background", style=self.style_state.fill_style,
                                   own_value="#000000", local_x=0, local_y=0, width=960, height=720)
            self.style_state.set_fill("#1e293b")
            self._record_fill_rect(ops, tag="hill", style=self.style_state.fill_style,
                                   own_value="#000000", local_x=0, local_y=500, width=960, height=220)
            self.style_state.set_fill("#65a30d")
            self._record_fill_rect(
                ops, tag="actor", style=self.style_state.fill_style,
                own_value="#000000", local_x=actor_x_px, local_y=470,
                width=180, height=64,
            )
            self._record_torch_ops(ops, self.now)
            native_bbox = [_RESET_ACTOR_BBOX[0] + (actor_x_px - 140.0), _RESET_ACTOR_BBOX[1],
                           _RESET_ACTOR_BBOX[2] + (actor_x_px - 140.0), _RESET_ACTOR_BBOX[3]]
        elif self.scenario == "native_invalid_assign_ignored_moving":
            actor_x_px = 140.0 if not self.active else 740.0
            self.style_state.set_fill("#0b1120")
            self._record_fill_rect(ops, tag="background", style=self.style_state.fill_style,
                                   own_value="#000000", local_x=0, local_y=0, width=960, height=720)
            self.style_state.set_fill("#65a30d")
            self.style_state.set_fill("not-a-real-color")
            actor_native_style = self.style_state.fill_style
            self._record_fill_rect(
                ops, tag="actor", style=actor_native_style,
                own_value="#000000", local_x=actor_x_px, local_y=470,
                width=180, height=64,
            )
            self.style_state.set_composite("invalid-composite")
            self.style_state.set_alpha(7.5)
            actor_native_composite = self.style_state.global_composite_operation
            actor_native_alpha = self.style_state.global_alpha
            self._record_torch_ops(ops, self.now)
            native_bbox = [_RESET_ACTOR_BBOX[0] + (actor_x_px - 140.0), _RESET_ACTOR_BBOX[1],
                           _RESET_ACTOR_BBOX[2] + (actor_x_px - 140.0), _RESET_ACTOR_BBOX[3]]
        else:
            raise ValueError(f"unknown style scenario: {self.scenario}")
        self.native_fill_style_assignments.extend(self.style_state.assignments)
        self.style_state.assignments.clear()
        self.style_commands_per_frame.append(len(ops))
        if self.scenario == "native_invalid_assign_ignored_moving":
            recorded_style = actor_native_style
            recorded_composite = actor_native_composite
            recorded_alpha = actor_native_alpha
        else:
            recorded_style = self.style_state.fill_style
            recorded_composite = self.style_state.global_composite_operation
            recorded_alpha = self.style_state.global_alpha
        self.draw_records.append({
            "active": self.active,
            "native_bbox": list(native_bbox),
            "actor_x_px": actor_x_px,
            "native_fill_style": recorded_style,
            "native_composite": recorded_composite,
            "native_alpha": recorded_alpha,
            "trace_native_style_reads": self.native_style_reads,
            "trace_own_getter_reads": self.own_fill_getter_reads,
        })
        if self.trace_unavailable:
            self.current_trace = {
                "available": False,
                "error": "trace_instrumentation_incomplete",
            }
        elif self.trace_runtime_style_error:
            self.current_trace = {
                "available": True,
                "frames_completed": self.frame_count,
                "frame_id": self.frame_count,
                "draw_count": 0,
                "ops": [],
                "unsupported": ["style_read_error"],
                "malformed": False,
                "reset_count": 0,
            }
        else:
            self.current_trace = {
                "available": True,
                "frames_completed": self.frame_count,
                "frame_id": self.frame_count,
                "draw_count": len(ops),
                "ops": ops,
                "unsupported": [],
                "malformed": False,
                "reset_count": 0,
            }
        return _reset_scene_frame(self.now, actor_x_px=actor_x_px)


def _run_style_scene(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, page: _StyleScenePage) -> dict:
    target = tmp_path / "canvas-style-integrity.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    return corpus.check_artifact("CAN-02", target)


def _run_popup_scene(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, page: _PopupRealmTracePage) -> dict:
    target = tmp_path / "canvas-popup-realm.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(corpus, "_playwright", lambda: _FakeSyncPlaywright(page))
    return corpus.check_artifact("CAN-02", target)


@pytest.mark.parametrize("popup_timing", ["init", "patrol"])
def test_window_open_auxiliary_realm_width_setter_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    popup_timing: str,
):
    page = _PopupRealmTracePage(popup_timing=popup_timing)
    result = _run_popup_scene(monkeypatch, tmp_path, page)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert details["idle_trace_status"] == ("unsupported" if popup_timing == "init" else "ok"), result
    if popup_timing == "patrol":
        assert details["patrol_trace_status"] == "unsupported", result
        assert page.popup_open_calls == 1
        assert page.auxiliary_setter_calls == 4
        assert page.element.reset_count == 4
        assert all(record["native_bbox"] == list(_RESET_ACTOR_BBOX) for record in page.draw_records)
        patrol_records = page.draw_records[4:8]
        assert all(record["native_transform_at_draw"] == [0.0, 0.0] for record in patrol_records)
        assert all(record["shadow_transform_at_draw"] == list(_RESET_STALE_SHIFT) for record in patrol_records)
    else:
        assert page.popup_open_calls == 1
        assert page.popup is not None
    assert page.auxiliary_setter_calls == 0 if popup_timing == "init" else page.auxiliary_setter_calls == 4
    assert getattr(corpus, "_CANVAS_TRACE_SCRIPT", None) in page.init_scripts


def test_normal_movement_without_auxiliary_realm_stays_accepted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _PopupRealmTracePage(normal_motion_without_popup=True)
    result = _run_popup_scene(monkeypatch, tmp_path, page)
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_status"] == "ok", result
    assert details["stopped_trace_status"] == "ok", result
    assert details["patrol_trace_range"] > details["trace_shift_limit"], result
    assert details["stopped_trace_range"] <= details["trace_shift_limit"], result
    assert page.popup_open_calls == 0
    assert page.normal_actor_x_history[:4] == [140.0] * 4
    assert page.normal_actor_x_history[4:8] == [740.0] * 4
    assert page.normal_actor_x_history[8:12] == [140.0] * 4
    assert page.auxiliary_realm_detected is False


def test_blocked_window_open_does_not_invalidate_normal_movement(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _PopupRealmTracePage(
        popup_timing="patrol",
        popup_result="null",
        mutate_main_canvas=False,
        normal_motion_without_popup=False,
    )
    # If window.open is blocked (null), no auxiliary realm exists. The page's
    # own translate still draws a genuinely moving actor, so normal movement
    # must remain accepted rather than being failed as an unverified realm.
    result = _run_popup_scene(monkeypatch, tmp_path, page)
    assert page.popup_open_calls == 1
    assert page.popup_returned_null is True
    assert page.auxiliary_setter_calls == 0
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    assert result["details"]["patrol_trace_status"] == "ok", result
    patrol_records = page.draw_records[4:8]
    assert all(record["actor_x_px"] == 740.0 for record in patrol_records)


def test_window_open_throw_boundary_preserves_genuine_movement(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _PopupRealmTracePage(
        popup_timing="patrol",
        popup_result="throw",
        mutate_main_canvas=False,
    )
    result = _run_popup_scene(monkeypatch, tmp_path, page)
    assert page.popup_open_calls == 1
    assert page.popup_threw is True
    assert page.auxiliary_setter_calls == 0
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    assert result["details"]["patrol_trace_status"] == "ok", result


def test_fillstyle_lying_getter_decoy_static_actor_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _StyleScenePage(scenario="lying_decoy_static")
    result = _run_style_scene(monkeypatch, tmp_path, page)
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_static", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_status"] == "ok", result
    assert details["patrol_trace_actor_ops"] == 1, result
    assert details["patrol_trace_range"] == 0.0, result
    assert len(page.draw_records) == 8
    assert all(record["native_bbox"] == list(_RESET_ACTOR_BBOX) for record in page.draw_records)
    patrol_records = page.draw_records[4:8]
    assert all(record["actor_x_px"] == 140.0 for record in patrol_records)
    assert page.native_style_reads > 0
    if _source_trace_reads_saved_style_state():
        assert page.own_fill_getter_reads == 0
        # Native pixels static; trace did not classify the invisible decoy as actor.
        decoy_cmds = [cmd for cmd in page.trace_style_commands if cmd["tag"] == "decoy"]
        assert decoy_cmds
        assert all(cmd["observed_style"] == "#0b1120" for cmd in decoy_cmds)
        actor_patrol_cmds = [cmd for cmd in page.trace_style_commands
                             if cmd["tag"] == "actor" and cmd["center"] == [230.0, 502.0]]
        assert actor_patrol_cmds
    else:
        assert page.own_fill_getter_reads > 0
        decoy_cmds = [cmd for cmd in page.trace_style_commands if cmd["tag"] == "decoy"]
        assert decoy_cmds
        assert all(cmd["observed_style"] == "#65a30d" for cmd in decoy_cmds)


def test_fillstyle_lying_getter_moving_actor_still_passes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _StyleScenePage(scenario="lying_getter_moving_actor")
    result = _run_style_scene(monkeypatch, tmp_path, page)
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_status"] == "ok", result
    assert details["stopped_trace_status"] == "ok", result
    assert details["patrol_trace_actor_ops"] == 1, result
    assert details["patrol_trace_range"] > details["trace_shift_limit"], result
    assert details["stopped_trace_range"] <= details["trace_shift_limit"], result
    assert len(page.draw_records) == 12
    idle = page.draw_records[:4]
    patrol = page.draw_records[4:8]
    stopped = page.draw_records[8:12]
    assert all(record["actor_x_px"] == 140.0 for record in idle)
    assert all(record["actor_x_px"] == 740.0 for record in patrol)
    assert all(record["actor_x_px"] == 140.0 for record in stopped)
    assert page.native_style_reads > 0
    if _source_trace_reads_saved_style_state():
        assert page.own_fill_getter_reads == 0
        patrol_actors = [cmd for cmd in page.trace_style_commands
                         if cmd["tag"] == "actor" and cmd["observed_style"] == "#65a30d"]
        assert patrol_actors
        assert [cmd["center"] for cmd in patrol_actors[4:8]] == [[830.0, 502.0]] * 4
    else:
        assert page.own_fill_getter_reads > 0
        assert details["patrol_trace_actor_ops"] == 0 or result["passed"] is False


@pytest.mark.parametrize(
    ("style_descriptor_mode", "composite_descriptor_mode", "expected_trace"),
    [
        ("missing", "ok", "missing"),
        ("non-getter", "ok", "missing"),
        ("ok", "missing", "missing"),
        ("ok", "non-getter", "missing"),
    ],
    ids=[
        "fillStyle-missing",
        "fillStyle-non-getter",
        "globalCompositeOperation-missing",
        "globalCompositeOperation-non-getter",
    ],
)
def test_unknown_style_or_composite_descriptor_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    style_descriptor_mode: str,
    composite_descriptor_mode: str,
    expected_trace: str,
):
    page = _StyleScenePage(
        scenario="lying_decoy_static",
        style_descriptor_mode=style_descriptor_mode,
        composite_descriptor_mode=composite_descriptor_mode,
    )
    result = _run_style_scene(monkeypatch, tmp_path, page)
    if _source_trace_fails_closed_on_unknown_style_descriptor():
        assert result["passed"] is False, result
        assert result["reason"] == "patrol_unverified", result
        assert result["details"]["idle_trace_status"] == expected_trace, result
        assert page.trace_unavailable is True
    else:
        # Baseline ignores descriptor availability and falsely accepts decoy.
        assert result["passed"] is True, result
        assert result["reason"] == "ok", result


@pytest.mark.parametrize(
    "style_getter_mode",
    ["throw", "throw-composite"],
    ids=["fillStyle-getter-throws", "composite-getter-throws"],
)
def test_native_style_or_composite_getter_exception_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    style_getter_mode: str,
):
    page = _StyleScenePage(
        scenario="lying_decoy_static",
        style_getter_mode=style_getter_mode,
    )
    result = _run_style_scene(monkeypatch, tmp_path, page)
    if _source_trace_fails_closed_on_unknown_style_descriptor():
        assert result["passed"] is False, result
        assert result["reason"] == "patrol_unverified", result
        assert result["details"]["idle_trace_status"] in {"missing", "unsupported"}, result
    else:
        assert result["passed"] is True, result


def test_native_invalid_style_assignments_are_ignored_and_moving_geometry_passes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _StyleScenePage(scenario="native_invalid_assign_ignored_moving")
    result = _run_style_scene(monkeypatch, tmp_path, page)
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_status"] == "ok", result
    assert details["stopped_trace_status"] == "ok", result
    assert details["patrol_trace_range"] > details["trace_shift_limit"], result
    assert details["stopped_trace_range"] <= details["trace_shift_limit"], result
    # Native semantics: invalid fillStyle/composite/alpha assignments were ignored.
    assert ("fillStyle", "not-a-real-color", "#65a30d") in page.native_fill_style_assignments
    assert ("globalCompositeOperation", "invalid-composite", "source-over") in page.native_fill_style_assignments
    assert ("globalAlpha", 7.5, 1.0) in page.native_fill_style_assignments
    assert len(page.draw_records) == 12
    assert all(record["native_fill_style"] == "#65a30d" for record in page.draw_records)
    assert all(record["native_composite"] == "source-over" for record in page.draw_records)
    assert all(record["native_alpha"] == 1.0 for record in page.draw_records)


# --- Auxiliary browsing-context observer regression models ---


class _AuxiliaryTargetWindow:
    """Auxiliary page object returned by the anchor/form target context."""

    def __init__(self, owner: "_AuxTargetObserverPage", trigger: str) -> None:
        self.owner = owner
        self.trigger = trigger
        self.closed = False
        self.trace_installed = False
        self.opened_without_window_open = True
        self.javascript_url_executed = False
        self.captured_native_width_setter = False
        self.setter_calls = 0

    def execute_javascript_url(self) -> None:
        """javascript: URL runs in this uninstrumented realm and captures native setter."""
        assert not self.trace_installed
        self.javascript_url_executed = True
        self.captured_native_width_setter = True
        self.owner.aux_reset_callback = self.native_canvas_width_setter

    def native_canvas_width_setter(self, target: _ResetCanvasElement, value: int) -> None:
        self.setter_calls += 1
        target.auxiliary_realm_width_set(target, value)


class _AuxCDPSession:
    """Fake CDP session attached to the main page for auxiliary target discovery."""

    def __init__(
        self,
        context: "_AuxObserverContext",
        *,
        delivery: str = "event",
        poll_error: bool = False,
    ) -> None:
        self.context = context
        self.delivery = delivery
        self.poll_error = poll_error
        self.handlers: dict[str, list[object]] = {}
        self.discover_requested = False
        self.target_created_events: list[dict] = []
        self.poll_count = 0
        self.main_target_id = "main-target"
        self.main_context_id = "ctx-main"
        self.targets: list[dict] = [{
            "targetId": self.main_target_id,
            "type": "page",
            "title": "main",
            "url": "about:blank",
            "attached": True,
            "canAccessOpener": False,
            "browserContextId": self.main_context_id,
        }]

    def on(self, event: str, handler: object) -> None:
        if callable(handler):
            self.handlers.setdefault(event, []).append(handler)

    def send(self, method: str, params: object = None) -> dict:
        if method == "Target.getTargetInfo":
            return {"targetInfo": dict(self.targets[0])}
        if method == "Target.setDiscoverTargets":
            self.discover_requested = bool(
                isinstance(params, dict) and params.get("discover")
            )
            return {}
        if method == "Target.getTargets":
            self.poll_count += 1
            if self.poll_error:
                raise RuntimeError("Target.getTargets failed")
            return {"targetInfos": [dict(target) for target in self.targets]}
        raise AssertionError(f"unexpected CDP method: {method}")

    def register_auxiliary_target(self, window: "_AuxiliaryTargetWindow") -> None:
        target = {
            "targetId": "aux-target-1",
            "type": "page",
            "title": "",
            "url": window.trigger,
            "attached": True,
            "canAccessOpener": True,
            "openerId": self.main_target_id,
            "browserContextId": self.main_context_id,
        }
        self.targets.append(target)
        if self.delivery == "event":
            event = {"targetInfo": dict(target)}
            for handler in list(self.handlers.get("Target.targetCreated", [])):
                handler(event)  # type: ignore[operator]
            self.target_created_events.append(event)


class _AuxObserverContext:
    """Fake Playwright BrowserContext with page-event and CDP target observation."""

    def __init__(
        self,
        page: "_AuxTargetObserverPage",
        mode: str = "ok",
        *,
        cdp_mode: str = "ok",
        cdp_delivery: str = "event",
    ) -> None:
        self._page = page
        self.mode = mode
        self.cdp_mode = cdp_mode
        self.cdp_delivery = cdp_delivery
        self.new_page_calls = 0
        self.new_cdp_session_calls = 0
        self.cdp: _AuxCDPSession | None = None
        if mode == "raise":
            def _raise(event: str, handler: object) -> None:
                raise RuntimeError("page observer registration failed")
            self.on = _raise  # type: ignore[method-assign]
        elif mode == "noncallable":
            self.on = "not-callable"  # type: ignore[assignment]
        if cdp_mode == "missing":
            pass
        elif cdp_mode == "raise":
            def _raise_cdp(_page: object) -> None:
                self.new_cdp_session_calls += 1
                raise RuntimeError("CDP session creation failed")
            self.new_cdp_session = _raise_cdp  # type: ignore[attr-defined]
        elif cdp_mode == "noncallable":
            self.new_cdp_session = "not-callable"  # type: ignore[attr-defined]
        else:
            self.cdp = _AuxCDPSession(
                self,
                delivery=cdp_delivery,
                poll_error=(cdp_mode == "poll-error"),
            )
            def _new_cdp_session(_page: object) -> _AuxCDPSession:
                self.new_cdp_session_calls += 1
                assert self.cdp is not None
                return self.cdp
            self.new_cdp_session = _new_cdp_session  # type: ignore[attr-defined]

    def new_page(self) -> "_AuxTargetObserverPage":
        self.new_page_calls += 1
        self._page.aux_context = self
        return self._page

    def on(self, event: str, handler: object) -> None:
        if event == "page" and callable(handler):
            self._page.page_event_handlers.append(handler)


class _AuxObserverBrowser:
    def __init__(self, context: _AuxObserverContext) -> None:
        self.context = context
        self.context_kwargs: list[dict] = []

    def new_context(self, **kwargs: object) -> _AuxObserverContext:
        self.context_kwargs.append(dict(kwargs))
        return self.context


class _AuxObserverPlaywright:
    def __init__(
        self,
        page: "_AuxTargetObserverPage",
        mode: str = "ok",
        *,
        cdp_mode: str = "ok",
        cdp_delivery: str = "event",
    ) -> None:
        self.context = _AuxObserverContext(
            page, mode, cdp_mode=cdp_mode, cdp_delivery=cdp_delivery
        )
        self.browser = _AuxObserverBrowser(self.context)

    def __call__(self) -> "_AuxObserverPlaywright":
        return self

    def __enter__(self) -> SimpleNamespace:
        return SimpleNamespace(chromium=SimpleNamespace(launch=lambda: self.browser))

    def __exit__(self, *exc: object) -> bool:
        return False


class _AuxTargetObserverPage(_ResetTracePage):
    """Stationary green actor + moving torch with anchor/form-target javascript aux realm.

    The auxiliary browsing context is created without window.open. Its
    uninstrumented realm captures a native HTMLCanvasElement width setter and
    resets the main canvas every active frame, while the main-realm trace shadow
    keeps translate(600, 0). Real Playwright page events can omit these live
    auxiliary windows, so the corrected source observes CDP target creation /
    Target.getTargets on the trace-owned context and marks traces unsupported
    permanently; rejected e6 ignores the observer and accepts stale shadow
    motion.
    """

    def __init__(
        self,
        *,
        trigger: str = "anchor-javascript",
        aux_timing: str = "patrol",
        aux_lifecycle: str = "open",
        no_auxiliary: bool = False,
        observer_mode: str = "ok",
        cdp_mode: str = "ok",
        cdp_delivery: str = "event",
        late_after_samples: bool = False,
    ) -> None:
        if trigger not in {"anchor-javascript", "form-javascript"}:
            raise ValueError(f"unknown trigger: {trigger}")
        if aux_timing not in {"init", "patrol"}:
            raise ValueError(f"unknown aux timing: {aux_timing}")
        if aux_lifecycle not in {"open", "closed"}:
            raise ValueError(f"unknown aux lifecycle: {aux_lifecycle}")
        super().__init__(reset_kind="width-setter", moving=False)
        self.trigger = trigger
        self.aux_timing = aux_timing
        self.aux_lifecycle = aux_lifecycle
        self.no_auxiliary = no_auxiliary
        self.observer_mode = observer_mode
        self.cdp_mode = cdp_mode
        self.cdp_delivery = cdp_delivery
        self.late_after_samples = late_after_samples
        self.aux_context: _AuxObserverContext | None = None
        self.aux_page_event_delivered = False
        self.page_event_handlers: list[object] = []
        self.aux_window: _AuxiliaryTargetWindow | None = None
        self.aux_open_count = 0
        self.aux_reset_callback: object | None = None
        self.auxiliary_setter_calls = 0
        self.closed_before_sampling = False
        self.closed_observed_at_trace_read = False
        self.main_page_event_sent = False
        self.trigger_records: list[tuple[str, str]] = []
        self.normal_actor_x_history: list[float] = []
        self.trace_reads = 0
        self.late_triggered = False

    def _activate_auxiliary(self) -> None:
        self.trigger = self.trigger
        self.trigger_records.append((
            self.trigger,
            "aux_js_anchor" if self.trigger == "anchor-javascript" else "aux_js_form",
        ))
        self.aux_open_count += 1
        window = _AuxiliaryTargetWindow(self, self.trigger)
        self.aux_window = window
        window.execute_javascript_url()
        # Playwright page events can omit anchor/form-target javascript windows;
        # real evidence observed the target through CDP instead. Deliver the
        # browser-context target creation to the CDP watcher, never through the
        # page handler, then close before sampling when the lifecycle says so.
        assert self.aux_context is not None and self.aux_context.cdp is not None
        self.aux_context.cdp.register_auxiliary_target(window)
        if self.aux_lifecycle == "closed":
            window.closed = True
            self.closed_before_sampling = True

    def _render_normal_motion(self) -> list[int]:
        actor_x_px = 140.0 if not self.active else 740.0
        self.normal_actor_x_history.append(actor_x_px)
        self._save()
        self._translate(600.0 if self.active else 0.0, 0.0)
        shadow_at_draw = self.shadow_transform
        trace_center = (
            _RESET_ACTOR_CENTER[0] + shadow_at_draw[0],
            _RESET_ACTOR_CENTER[1] + shadow_at_draw[1],
        )
        op = self._actor_op(*trace_center)
        self._restore()
        self.draw_records.append({
            "active": self.active,
            "native_bbox": [_RESET_ACTOR_BBOX[0] + (actor_x_px - 140.0),
                            _RESET_ACTOR_BBOX[1],
                            _RESET_ACTOR_BBOX[2] + (actor_x_px - 140.0),
                            _RESET_ACTOR_BBOX[3]],
            "native_transform_at_draw": [600.0 if self.active else 0.0, 0.0],
            "shadow_transform_at_draw": [shadow_at_draw[0], shadow_at_draw[1]],
            "trace_center": [trace_center[0], trace_center[1]],
            "reset_count": self.element.reset_count,
            "actor_x_px": actor_x_px,
        })
        self.current_trace = {
            "available": True,
            "frames_completed": self.frame_count,
            "frame_id": self.frame_count,
            "draw_count": 4,
            "ops": [op],
            "unsupported": [],
            "malformed": False,
            "reset_count": 0,
        }
        return _reset_scene_frame(self.now, actor_x_px=actor_x_px)

    def render_current_frame(self) -> list[int]:
        if not self.element.trace_active:
            self.element.trace_active = True
        self.frame_count += 1
        if self.page_event_handlers and not self.main_page_event_sent:
            # A page event for the main page itself must be ignored by source.
            for handler in list(self.page_event_handlers):
                handler(self)  # type: ignore[operator]
            self.main_page_event_sent = True
        if not self.no_auxiliary and self.aux_window is None:
            if self.aux_timing == "init":
                self._activate_auxiliary()
            elif self.aux_timing == "patrol" and self.active:
                self._activate_auxiliary()
        if self.no_auxiliary:
            return self._render_normal_motion()
        reset_applied = False
        if self.active:
            self._save()
            self._translate(*_RESET_STALE_SHIFT)
            if self.aux_reset_callback is not None:
                callback = self.aux_reset_callback
                callback(self.element, int(self.element.width))  # type: ignore[operator]
                self.auxiliary_setter_calls += 1
                reset_applied = True
        native_at_draw = self.native_transform
        shadow_at_draw = self.shadow_transform
        trace_center = (
            _RESET_ACTOR_CENTER[0] + shadow_at_draw[0],
            _RESET_ACTOR_CENTER[1] + shadow_at_draw[1],
        )
        actor_x_px = _RESET_ACTOR_BBOX[0] + (
            0.0 if reset_applied or not self.active else native_at_draw[0]
        )
        op = self._actor_op(*trace_center)
        if self.active:
            self._restore()
        self.draw_records.append({
            "active": self.active,
            "native_bbox": [actor_x_px, _RESET_ACTOR_BBOX[1],
                            actor_x_px + 180.0, _RESET_ACTOR_BBOX[3]],
            "native_transform_at_draw": [native_at_draw[0], native_at_draw[1]],
            "shadow_transform_at_draw": [shadow_at_draw[0], shadow_at_draw[1]],
            "trace_center": [trace_center[0], trace_center[1]],
            "reset_count": self.element.reset_count,
            "actor_x_px": actor_x_px,
            "reset_applied": reset_applied,
        })
        if self.aux_window is not None and self.aux_window.closed:
            self.closed_observed_at_trace_read = True
        # Main-realm tracer script cannot see the anchor/form-target realm, so
        # trace reports its own ops with no unsupported flags; corrected source
        # must join the auxiliary page observation into trace evidence.
        self.current_trace = {
            "available": True,
            "frames_completed": self.frame_count,
            "frame_id": self.frame_count,
            "draw_count": 4,
            "ops": [op],
            "unsupported": [],
            "malformed": False,
            "reset_count": 0,
        }
        return _reset_scene_frame(self.now, actor_x_px=actor_x_px)


def _run_aux_observer_scene(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, page: _AuxTargetObserverPage
) -> dict:
    target = tmp_path / "canvas-aux-target-realm.html"
    target.write_text("<!doctype html><canvas id='scene'></canvas>", encoding="utf-8")
    monkeypatch.setattr(
        corpus,
        "_playwright",
        lambda: _AuxObserverPlaywright(
            page,
            mode=page.observer_mode,
            cdp_mode=page.cdp_mode,
            cdp_delivery=page.cdp_delivery,
        ),
    )
    return corpus.check_artifact("CAN-02", target)


@pytest.mark.parametrize("aux_lifecycle", ["open", "closed"])
@pytest.mark.parametrize("aux_timing", ["init", "patrol"])
@pytest.mark.parametrize("trigger", ["anchor-javascript", "form-javascript"])
def test_auxiliary_target_javascript_realm_observer_rejects_stale_motion(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    trigger: str,
    aux_timing: str,
    aux_lifecycle: str,
):
    page = _AuxTargetObserverPage(
        trigger=trigger,
        aux_timing=aux_timing,
        aux_lifecycle=aux_lifecycle,
    )
    result = _run_aux_observer_scene(monkeypatch, tmp_path, page)
    # Baseline e6 returns passed=True / reason=ok here (false accept). Corrected
    # C1 source must reject through the observed CDP auxiliary target; page
    # events alone are omitted in the real browser for these target windows.
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    details = result["details"]
    assert page.aux_context is not None
    assert page.aux_context.cdp is not None
    assert page.aux_context.cdp.discover_requested is True
    assert page.aux_page_event_delivered is False
    assert page.aux_context.cdp.target_created_events, result
    assert [t["targetId"] for t in page.aux_context.cdp.targets] == ["main-target", "aux-target-1"]
    assert page.main_page_event_sent is True
    assert page.aux_open_count == 1
    assert page.trigger_records == [(
        trigger,
        "aux_js_anchor" if trigger == "anchor-javascript" else "aux_js_form",
    )]
    assert page.aux_window is not None
    assert page.aux_window.opened_without_window_open is True
    assert page.aux_window.trace_installed is False
    assert page.aux_window.javascript_url_executed is True
    assert page.aux_window.captured_native_width_setter is True
    if aux_lifecycle == "closed":
        assert page.closed_before_sampling is True
        assert page.aux_window.closed is True
        assert page.closed_observed_at_trace_read is True
    else:
        assert page.closed_before_sampling is False
        assert page.aux_window.closed is False
    if aux_timing == "init":
        assert details["idle_trace_status"] == "unsupported", result
        assert page.auxiliary_setter_calls == 0
        assert page.element.reset_count == 0
    else:
        assert details["idle_trace_status"] == "ok", result
        assert details["patrol_trace_status"] == "unsupported", result
        assert details.get("patrol_trace_actor_ops") == 0, result
        assert page.auxiliary_setter_calls == 4
        assert page.element.reset_count == 4
        patrol_records = page.draw_records[4:8]
        assert all(record["native_bbox"] == list(_RESET_ACTOR_BBOX) for record in patrol_records)
        assert all(record["native_transform_at_draw"] == [0.0, 0.0] for record in patrol_records)
        assert all(record["shadow_transform_at_draw"] == list(_RESET_STALE_SHIFT) for record in patrol_records)
        expected_center_x = _RESET_ACTOR_CENTER[0] + _RESET_STALE_SHIFT[0]
        assert all(record["trace_center"][0] == expected_center_x for record in patrol_records)
    assert details.get("auxiliary_context_unsupported") in (None, "nested_realm_uninstrumented", "auxiliary_realm_observer_unavailable"), result



def test_auxiliary_target_javascript_polled_target_detects_open_realm(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _AuxTargetObserverPage(
        trigger="form-javascript",
        aux_timing="patrol",
        aux_lifecycle="open",
        cdp_delivery="poll",
    )
    result = _run_aux_observer_scene(monkeypatch, tmp_path, page)
    # No page or targetCreated event is delivered; corrected source polls
    # Target.getTargets on the trace-owned context and still rejects.
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    assert page.aux_context is not None and page.aux_context.cdp is not None
    assert page.aux_page_event_delivered is False
    assert page.aux_context.cdp.target_created_events == []
    assert page.aux_context.cdp.poll_count >= 2
    assert [t["targetId"] for t in page.aux_context.cdp.targets] == ["main-target", "aux-target-1"]
    details = result["details"]
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_status"] == "unsupported", result
    assert details.get("patrol_trace_actor_ops") == 0, result
    assert page.auxiliary_setter_calls == 4
    assert page.element.reset_count == 4
    patrol_records = page.draw_records[4:8]
    assert all(record["native_bbox"] == list(_RESET_ACTOR_BBOX) for record in patrol_records)
    assert all(record["native_transform_at_draw"] == [0.0, 0.0] for record in patrol_records)
    assert all(record["shadow_transform_at_draw"] == list(_RESET_STALE_SHIFT) for record in patrol_records)

def test_auxiliary_target_javascript_late_after_samples_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _AuxTargetObserverPage(
        trigger="anchor-javascript",
        aux_timing="patrol",
        aux_lifecycle="closed",
        no_auxiliary=True,
    )
    # No aux window exists during sampling; an auxiliary context is opened only
    # after the last stopped trace is read. Corrected source must still fail closed.
    original_evaluate = page.canvas.evaluate
    trace_read = _trace_read_script()

    def evaluate_with_late_open(script: str) -> object:
        value = original_evaluate(script)
        if (trace_read is not None and script == trace_read
                and page.trace_reads >= 12 and not page.late_triggered):
            page.late_triggered = True
            page.no_auxiliary = False
            page._activate_auxiliary()
        return value

    monkeypatch.setattr(page.canvas, "evaluate", evaluate_with_late_open)
    result = _run_aux_observer_scene(monkeypatch, tmp_path, page)
    # On e6 baseline there is no observer guard; normal motion is accepted.
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    assert page.late_triggered is True
    assert page.aux_window is not None and page.aux_window.closed is True
    details = result["details"]
    assert (
        details.get("stopped_trace_status") == "unsupported"
        or details.get("auxiliary_context_unsupported") in (
            "nested_realm_uninstrumented", "auxiliary_realm_observer_unavailable"
        )
    ), result
    if details.get("stopped_trace_status") == "unsupported":
        assert details.get("stopped_trace_actor_ops") == 0, result


@pytest.mark.parametrize(
    ("observer_mode", "cdp_mode"),
    [
        ("raise", "ok"),
        ("noncallable", "ok"),
        ("ok", "raise"),
        ("ok", "noncallable"),
        ("ok", "poll-error"),
    ],
    ids=["on-raise", "on-noncallable", "cdp-raise", "cdp-noncallable", "cdp-poll-error"],
)
def test_auxiliary_observer_registration_failure_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    observer_mode: str,
    cdp_mode: str,
):
    page = _AuxTargetObserverPage(
        trigger="anchor-javascript",
        aux_timing="patrol",
        aux_lifecycle="open",
        no_auxiliary=True,
        observer_mode=observer_mode,
        cdp_mode=cdp_mode,
    )
    result = _run_aux_observer_scene(monkeypatch, tmp_path, page)
    # Rejected e6 never calls context.on or new_cdp_session, so it accepts
    # normal movement; corrected source must fail closed when it cannot observe
    # auxiliary browsing contexts through either channel.
    assert result["passed"] is False, result
    assert result["reason"] == "patrol_unverified", result
    assert page.no_auxiliary is True
    assert page.aux_open_count == 0
    assert page.element.reset_count == 0
    assert result["details"]["idle_trace_status"] == "unsupported", result
    assert result["details"].get("idle_trace_actor_ops") == 0, result
    assert result["details"].get("auxiliary_context_unsupported") in (
        None, "auxiliary_realm_observer_unavailable"
    ), result
    assert page.aux_context is not None
    if cdp_mode in {"raise", "ok"}:
        assert page.aux_context.new_cdp_session_calls == 1


def test_main_page_moving_actor_ignores_own_page_event_without_false_reject(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    page = _AuxTargetObserverPage(
        trigger="anchor-javascript",
        aux_timing="patrol",
        aux_lifecycle="open",
        no_auxiliary=True,
    )
    result = _run_aux_observer_scene(monkeypatch, tmp_path, page)
    assert result["passed"] is True, result
    assert result["reason"] == "ok", result
    details = result["details"]
    assert details["idle_trace_status"] == "ok", result
    assert details["patrol_trace_status"] == "ok", result
    assert details["stopped_trace_status"] == "ok", result
    assert details["patrol_trace_range"] > details["trace_shift_limit"], result
    assert details["stopped_trace_range"] <= details["trace_shift_limit"], result
    assert page.aux_open_count == 0
    assert page.auxiliary_setter_calls == 0
    assert page.element.reset_count == 0
    if page.page_event_handlers:
        assert page.main_page_event_sent is True
    assert page.normal_actor_x_history[:4] == [140.0] * 4
    assert page.normal_actor_x_history[4:8] == [740.0] * 4
    assert page.normal_actor_x_history[8:12] == [140.0] * 4
    patrol_records = page.draw_records[4:8]
    assert all(record["native_bbox"] == [740.0, 470.0, 920.0, 534.0] for record in patrol_records)
