from __future__ import annotations

import json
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


def _canvas_stage(pairs: tuple[tuple[int, int], ...], *, cell_tol: int = 10) -> list[list[int]]:
    """Build four dark RGB frames with the requested pair total delta and changed channels."""
    current = [0] * _CANVAS_CHANNELS
    frames = [list(current)]
    for total_delta, changed in pairs:
        assert 0 <= changed <= _CANVAS_CHANNELS
        base = (cell_tol + 1) * changed
        spread = _CANVAS_CHANNELS - changed
        remainder = total_delta - base
        assert remainder >= 0
        if spread == 0:
            assert remainder == 0
        else:
            assert remainder <= cell_tol * spread
        nxt = list(current)
        for index in range(changed):
            nxt[index] += cell_tol + 1
        if spread:
            share, extra = divmod(remainder, spread)
            for offset in range(spread):
                nxt[changed + offset] += share + (1 if offset < extra else 0)
        assert all(0 <= value <= 255 for value in nxt)
        frames.append(nxt)
        current = nxt
    return frames


def _canvas_case_frames(
    idle_pairs: tuple[tuple[int, int], ...],
    patrol_pairs: tuple[tuple[int, int], ...],
    *,
    moving_stopped: bool = False,
) -> list[list[int]]:
    stopped = (
        [[0] * _CANVAS_CHANNELS, [20] * _CANVAS_CHANNELS,
         [0] * _CANVAS_CHANNELS, [20] * _CANVAS_CHANNELS]
        if moving_stopped else _canvas_stage(idle_pairs)
    )
    return _canvas_stage(idle_pairs) + _canvas_stage(patrol_pairs) + stopped


class _FakeControl:
    def __init__(
        self,
        *,
        aria_pressed: str | None = None,
        checked: bool | None = None,
        raise_on_checked: bool = False,
        page: _FakePage | None = None,
    ) -> None:
        self.aria_pressed = aria_pressed
        self.checked = checked
        self.raise_on_checked = raise_on_checked
        self.page = page
        self.clicks = 0

    @property
    def first(self) -> _FakeControl:
        return self

    def count(self) -> int:
        return 1

    def wait_for(self, **kwargs: object) -> None:
        return None

    def get_attribute(self, name: str) -> str | None:
        return self.aria_pressed if name == "aria-pressed" else None

    def evaluate(self, expression: str) -> object:
        assert expression == "(el) => el.checked"
        if self.raise_on_checked:
            raise RuntimeError("control is not a checkbox")
        return self.checked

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
        if script != corpus._CANVAS_DOWNSAMPLE_JS:
            raise AssertionError(f"unexpected canvas script: {script[:60]!r}")
        try:
            frame = next(self.page._frames)
        except StopIteration:
            raise AssertionError("synthetic canvas frames exhausted") from None
        self.page.frames_consumed += 1
        self.page._record("frame", self.page.frames_consumed)
        return frame


class _FakePage:
    def __init__(self, frames: list[list[int]], *, initial_state: str = "unknown") -> None:
        self._frames = iter(frames)
        self.frames_consumed = 0
        self.events: list[tuple[str, object]] = []
        aria = "true" if initial_state == "true" else ("false" if initial_state == "false" else None)
        self.button = _FakeControl(aria_pressed=aria, page=self)
        self.canvas = _FakeCanvas(self)

    def _record(self, kind: str, value: object) -> None:
        self.events.append((kind, value))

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
    return corpus.check_ogre(target), page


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
    ("idle_pairs", "patrol_pairs", "moving_stopped", "reason"),
    [
        (((0, 0),) * 3, ((0, 0),) * 3, False, "torch_static"),
        (_CASE1_IDLE_PAIRS, _CASE1_IDLE_PAIRS, False, "patrol_static"),
        (_CASE2_IDLE_PAIRS, _CASE2_PATROL_PAIRS, True, "patrol_not_stopped"),
    ],
    ids=["no-movement", "torch-only-no-patrol", "moving-after-stop"],
)
def test_canvas_patrol_guard_keeps_negative_cases_failing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    idle_pairs: tuple[tuple[int, int], ...],
    patrol_pairs: tuple[tuple[int, int], ...],
    moving_stopped: bool,
    reason: str,
):
    frames = _canvas_case_frames(idle_pairs, patrol_pairs, moving_stopped=moving_stopped)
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
