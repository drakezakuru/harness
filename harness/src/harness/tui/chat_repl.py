"""Session inspection and interactive terminal REPL (`sqwidix chat`) for `harness` CLI."""

from __future__ import annotations

import contextlib
import hashlib
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..btw import DEFAULT_BTW_MAX_STEPS, load_session_btw_context, run_btw
from ..client_session import (
    QUIET, TERMINAL, FollowResult, StateStore, describe, fetch_run_outputs, follow, human_line,
)
from ..config import Config
from ..simple_cycle import (
    RedoConflict, RedoUnavailable, SimpleCycleHistory, SimpleWriteJournal, UndoConflict, UndoUnavailable,
)
from ..goal import GoalError, GoalSpec, parse_checks
from ..ideas import GoalDraft, IdeaSelectionRequiredError
from ..intake import INTAKE_MODES, IntakeError, IntakeSkill, conduct, is_approve
from ..keymap_conflicts import (
    KeymapConflictCache,
    diagnose_keymap_conflicts as diagnose_keymap_conflicts,
    format_keymap_report,
    get_cached_keymap_conflicts,
    maybe_notify_keymap_conflicts,
)
from ..modes import MODE_PHASE_ALIASES, PHASE_BUILD, PHASE_PLAN
from ..loop import Deps, Report, resume_task, run_task

from ..observability import ProgressPhase, render_progress_line
from ..project_intake import ProjectIntake
from ..safety import redact
from ..saved_approvals import CONFIRM_PROMPT, owner_answer
from ..port import ToolError
from ..session import (
    SESSION_ID,
    SessionError,
    filter_non_empty_sessions,
    is_empty_session,
    new_session_id,
    validate_session_path,
)
from . import (
    ALLOWED_PRESETS,
    SELECTABLE_CHAT_MODES,
    LocalOfflineSwarmdeckClient,
    SwarmdeckClient,
    format_agent_tree,
)
from .ansi_sanitize import (
    sanitize_command_output,
    sanitize_model_reply,
    sanitize_reasoning,
    sanitize_terminal_output,
)


from .chat_progress import WorkerProgressIndicator as WorkerProgressIndicator
from .chat_sessions import (
    export_session_markdown as export_session_markdown,
    list_sessions as list_sessions,
    read_session_records as read_session_records,
    read_session_records_with_skips as read_session_records_with_skips,
)
from .worker import (
    DEFAULT_QUEUE_LIMIT,
    WorkerController,
    WorkerTask,
    validate_queue_limit,
    validate_task_text,
)

# ---- H08-S04-17: paste chip collapse & Ctrl-S vs Enter dispatch ----

PASTE_COLLAPSE_CHAR_THRESHOLD = 1000
PASTE_COLLAPSE_LINE_THRESHOLD = 15
_PASTE_CHIP_RE = re.compile(r"\[Pasted text #(\d+)\]")

CTRL_S_KEY = "\x13"
SUBMIT_ACTION_STEER = "steer"
SUBMIT_ACTION_QUEUE = "queue"
SUBMIT_ACTION_SUBMIT = "submit"


class PasteBuffer:
    """Stores large pasted texts behind compact ``[Pasted text #n]`` chips (`H08-S04-17`)."""

    def __init__(
        self,
        *,
        char_threshold: int = PASTE_COLLAPSE_CHAR_THRESHOLD,
        line_threshold: int = PASTE_COLLAPSE_LINE_THRESHOLD,
    ) -> None:
        self.char_threshold = int(char_threshold)
        self.line_threshold = int(line_threshold)
        self._next_id = 1
        self._items: dict[int, str] = {}

    def should_collapse(self, text: str) -> bool:
        """Return ``True`` when ``text`` exceeds char (>1000) or line (>15) thresholds."""
        if not text:
            return False
        if len(text) > self.char_threshold:
            return True
        return len(text.splitlines()) > self.line_threshold

    def ingest(self, text: str) -> str:
        """Collapse a large paste into ``[Pasted text #n]``; return short text unchanged."""
        if not self.should_collapse(text):
            return text
        chip_id = self._next_id
        self._next_id += 1
        self._items[chip_id] = text
        return f"[Pasted text #{chip_id}]"

    def expand(self, text: str) -> str:
        """Transparently expand all known ``[Pasted text #n]`` chips in ``text``."""
        if not text or not self._items or "[Pasted text #" not in text:
            return text

        def _replace(match: re.Match[str]) -> str:
            chip_id = int(match.group(1))
            return self._items.get(chip_id, match.group(0))

        return _PASTE_CHIP_RE.sub(_replace, text)

    def expand_for_editor(self, text: str) -> str:
        """Expand all paste chips before opening the buffer in ``$EDITOR``."""
        return self.expand(text)

    def get(self, chip_id: int) -> str | None:
        return self._items.get(int(chip_id))

    def clear(self) -> None:
        self._items.clear()
        self._next_id = 1

    def __len__(self) -> int:
        return len(self._items)


def collapse_large_paste(text: str, buffer: PasteBuffer) -> str:
    """Collapse ``text`` into a ``[Pasted text #n]`` chip if it exceeds paste thresholds."""
    return buffer.ingest(text)


def expand_paste_chips(text: str, buffer: PasteBuffer) -> str:
    """Expand ``[Pasted text #n]`` chips from ``buffer`` transparently."""
    return buffer.expand(text)


def prepare_editor_text(text: str, buffer: PasteBuffer) -> str:
    """Expand ``[Pasted text #n]`` chips before opening text in ``$EDITOR``."""
    return buffer.expand_for_editor(text)


def classify_submit_action(key: str, *, worker_busy: bool) -> str:
    """Separate ``Ctrl-S`` immediate steer dispatch from ``Enter`` queue/submit (`H08-S04-17`)."""
    norm = key if key in (CTRL_S_KEY, "\r", "\n") else str(key or "").strip().lower()
    if norm in (CTRL_S_KEY, "ctrl-s", "ctrl+s", "c-s"):
        return SUBMIT_ACTION_STEER
    if norm in ("\r", "\n", "enter", "return"):
        return SUBMIT_ACTION_QUEUE if worker_busy else SUBMIT_ACTION_SUBMIT
    raise ValueError(f"unsupported submit key: {key!r}")


def format_interrupt_hint(
    *,
    session_id: str | None = None,
    background_tasks: int = 0,
    worker_state: str = "idle",
    queue_len: int = 0,
    server_mode: bool = False,
) -> str:
    """Render a clear interrupt hint when waiting on background tasks (`H08-S05-09`)."""
    sid = session_id or "active"
    active_bg = max(int(background_tasks), 1 if worker_state in ("running", "stopping") else 0)
    if server_mode:
        if active_bg > 0:
            return (
                f"\nход прерван в клиенте (фоновые задачи на сервере выполняются: {active_bg}); "
                "Ctrl-C ещё раз — выход. Отмена — только /cancel."
            )
        return "\nход прерван в клиенте (серверная задача продолжается); Ctrl-C ещё раз — выход. Отмена — только /cancel."
    if active_bg > 0 or worker_state in ("running", "stopping"):
        queue_note = f", в очереди: {queue_len}" if queue_len > 0 else ""
        return (
            f"\nостановка воркера; сессия {sid} сохранена (/resume {sid}). "
            f"Фоновые задачи выполняются ({active_bg}{queue_note}): "
            "Ctrl-C ещё раз — прервать и выйти; /stop-worker --clear — отменить фоновую задачу и очередь."
        )
    return f"\nход прерван; сессия {sid} сохранена (/resume {sid}). Ctrl-C ещё раз — выход."


def render_chat_output(text: str, *, kind: str = "reply", allow_sgr: bool = False) -> str:
    """Sanitize terminal output for command outputs, model replies, and reasoning (`H08-S07-02`)."""
    if kind == "reasoning":
        return sanitize_reasoning(text)
    if kind == "command":
        return sanitize_command_output(text, allow_sgr=allow_sgr)
    return sanitize_model_reply(text, allow_sgr=allow_sgr)


# ---- W045-08/W045-09: worker-busy guard and live worker stats ----

INTAKE_OFF = "off"
INTAKE_CHOICES = ("careful", "ultra", INTAKE_OFF)
QUEUE_OFFER_PROMPT = "воркер занят — поставить задачу в очередь? [Y/n] "


class LiveWorkerStats:
    """Live per-session step/token counters fed by worker events (observer + model replies)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: dict[str, list[int]] = {}

    def step(self, session_id: str) -> None:
        with self._lock:
            self._data.setdefault(session_id, [0, 0, 0])[0] += 1

    def tokens(self, session_id: str, tokens_in: int, tokens_out: int) -> None:
        with self._lock:
            row = self._data.setdefault(session_id, [0, 0, 0])
            row[1] += max(0, int(tokens_in or 0))
            row[2] += max(0, int(tokens_out or 0))

    def get(self, session_id: str | None) -> tuple[int, int, int]:
        with self._lock:
            row = self._data.get(session_id or "")
            return (row[0], row[1], row[2]) if row else (0, 0, 0)

    def drop(self, session_id: str) -> None:
        with self._lock:
            self._data.pop(session_id, None)


class _UsageTapModel:
    """Transparent model proxy: forwards everything, reports each reply's token usage."""

    _TAPPED = frozenset({"complete", "complete_with_timeout", "complete_step"})

    def __init__(self, inner: Any, on_reply: Callable[[Any], None]) -> None:
        self.__wrapped__ = inner
        self._on_reply = on_reply

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self.__wrapped__, name)
        if name not in self._TAPPED or not callable(attr):
            return attr
        on_reply = self._on_reply

        def tapped(*args: Any, **kwargs: Any) -> Any:
            reply = attr(*args, **kwargs)
            with contextlib.suppress(Exception):  # accounting must never break a model call
                on_reply(reply)
            return reply

        return tapped


def _mutating_command(cmd: str, args: list[str]) -> bool:
    """Slash commands that change files, history or context and so race with a running worker."""
    if cmd in ("/undo", "/redo", "/clear", "/new"):
        return True
    if cmd == "/rewind":
        return not (args and args[0].lower() == "list")
    if cmd == "/memory":
        return bool(args) and args[0] == "import"
    if cmd == "/branch":
        return bool(args) and args[0] != "list"
    if cmd == "/resume":
        return bool(args) and args[0] != "save"
    if cmd == "/preset":
        return bool(args) and args[0].lower() == "load"
    return False


PRESET_CHECKS_DEPRECATION = "предупреждение: /preset <проверка> устарело, используйте /checks <проверка>"
PRESET_USAGE = "использование: /preset save [имя] | /preset load <имя> [--trust] [--overwrite] | /preset list; проверки — /checks"


def _session_preset_command(state: ChatReplState, args: list[str], out_fn: Callable[[str], None]) -> None:
    """W046-03: `/preset save|load|list` — пресеты сессий (`session_presets.py`)."""
    from .. import session_presets as sp

    sub = args[0].lower() if args else ""
    rest = args[1:]
    try:
        if sub == "list":
            items = sp.list_presets()
            if not items:
                out_fn("пресетов сессий нет; /preset save [имя] сохранит текущую сессию.")
                return
            for item in items:
                if "error" in item:
                    out_fn(sanitize_terminal_output(f"{item['slug']}  повреждён ({item['error']})"))
                    continue
                out_fn(sanitize_terminal_output(
                    f"{item['slug']}  {item['name']}  {item['created_at']}  {item['trust']}"))
            return
        if sub == "save":
            sid = state.active_session_id
            if not sid or not SESSION_ID.fullmatch(sid):
                out_fn("Нет активной сессии: сначала выполните задачу или /resume <session_id>.")
                return
            name = " ".join(rest).strip() or sid
            manifest = sp.save_preset(sp.SaveRequest(
                name=name, session_dir=Path(state.cfg.session.dir) / sid, cfg=state.cfg,
                workspace=Path(state.cfg.workspace.root),
                approval=state.approval_mode if state.approval_mode in ("careful", "smart", "ultra", "always") else None,
                phase=state.phase if state.phase in (PHASE_PLAN, PHASE_BUILD) else None,
                llm_profile=state.model_profile, force=False,
            ))
            out_fn(sanitize_terminal_output(
                f"пресет сохранён: {manifest['slug']} (сессия {sid}, ход {manifest['source']['turn']})"))
            return
        if sub == "load":
            flags = {item for item in rest if item.startswith("--")}
            names = [item for item in rest if not item.startswith("--")]
            if len(names) != 1 or flags - {"--trust", "--overwrite"}:
                out_fn(PRESET_USAGE)
                return
            workspace = Path(state.cfg.workspace.root)
            result = sp.apply_preset(
                names[0], workspace, sessions_dir=Path(state.cfg.session.dir), workspace=workspace,
                trust_imported="--trust" in flags, overwrite="--overwrite" in flags,
            )
            state.active_session_id, state.cycle_history = result.session_id, None
            approval = result.settings.get("approval")
            if approval in SELECTABLE_CHAT_MODES:
                state.approval_mode = approval
            if result.settings.get("phase") in (PHASE_PLAN, PHASE_BUILD):
                state.phase = result.settings["phase"]
            lines = [(f"пресет {result.slug} загружен: сессия {result.session_id} (сообщений {result.messages}); "
                      f"продолжить: /resume {result.session_id}")]
            profile = result.settings.get("llm_profile")
            if profile:
                lines.append(f"LLM-профиль пресета: {profile} (/model {profile})")
            files = result.files
            if files.get("mode") == "snapshot":
                lines.append(f"файлы восстановлены: {len(files.get('restored') or [])}")
            elif files.get("matches") is False:
                lines.append(f"файлы расходятся с пресетом: нет {len(files.get('missing') or [])}, "
                             f"изменено {len(files.get('changed') or [])}, лишних {len(files.get('extra') or [])}")
            out_fn(sanitize_terminal_output("\n".join(lines)))
            return
        out_fn(PRESET_USAGE)
    except sp.PresetError as exc:
        out_fn(sanitize_terminal_output(f"ошибка /preset ({exc.code}): {redact(str(exc))}"))
    except (OSError, SessionError) as exc:
        out_fn(sanitize_terminal_output(f"ошибка /preset: {type(exc).__name__}: {redact(str(exc))}"))


def _stdin_is_tty() -> bool:
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def list_non_empty_sessions(base_dir: Path) -> list[dict[str, Any]]:
    """List local sessions while filtering out empty zero-user-message sessions (`H08-S05-09`)."""
    return filter_non_empty_sessions(list_sessions(base_dir), base_dir=base_dir)


@dataclass
class ChatReplState:
    cfg: Config
    deps: Deps
    client: SwarmdeckClient
    approval_mode: str = "smart"
    active_session_id: str | None = None
    last_usd: float = 0.0
    last_steps: int = 0
    history: list[str] = field(default_factory=list)
    # (usd, steps, tokens_in, tokens_out) — накопленный вклад сессии; замена, не сложение.
    session_totals: dict[str, tuple[float, int, int, int]] = field(default_factory=dict)
    interrupts: int = 0
    last_report: Report | None = None
    last_intake: IntakeSkill | None = None
    # One confirmation callback for the whole REPL: a resumed turn asks exactly like a new turn.
    confirm: Callable[[str, str], bool | str] | None = None
    model_override: str | None = None
    # S134-04: the applied LLM profile (its route already replaced cfg.model).
    model_profile: str | None = None
    active_branch: str = "main"
    branches: dict[str, list[str]] = field(default_factory=lambda: {"main": []})
    dictionary: dict[str, str] = field(default_factory=dict)
    worker_status: str = "idle"
    # S132-18: токены сессии рядом с USD и шагами (наблюдение, не лимит).
    last_tokens_in: int = 0
    last_tokens_out: int = 0
    # S133-01/S135-06: the phase is chat-session state, not global config.
    phase: str = PHASE_BUILD
    # S139-18: the last written plan (approved or waiting for /build).
    pending_plan: dict[str, Any] | None = None
    # S137-01: active goal (objective + machine checks).
    goal: GoalSpec | None = None
    plan_gate: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    # S133-13 simple profile: per-step workspace snapshots for /undo and /redo.
    cycle_history: SimpleCycleHistory | None = None
    cycle_snapshot_failed: Callable[[str], None] | None = None
    worker: WorkerController | None = None
    # H08-S04-17: paste buffer for collapsing large pastes into [Pasted text #n] chips.
    paste_buffer: PasteBuffer = field(default_factory=PasteBuffer)
    # H08-S06-02: cached keymap conflict snapshot & one-time notification debounce.
    keymap_cache: KeymapConflictCache = field(default_factory=KeymapConflictCache)
    # H08-S01-11 / H08-S04-16: optional cached system prompt & tool schemas for /btw.
    memory_inbox_enabled: bool = False
    btw_system_prompt: str = ""
    btw_tool_schemas: list[dict[str, Any]] = field(default_factory=list)
    # W045-02: intake is opt-in (--intake / /intake), never implied by the approval mode.
    intake_mode: str = INTAKE_OFF
    # W045-09: live counters of the running worker session for /status.
    live: LiveWorkerStats = field(default_factory=LiveWorkerStats)

    def worker_busy(self) -> bool:
        return self.worker is not None and self.worker.state != "idle"

    def worker_turn_deps(self, session_id: str) -> Deps:
        """Turn deps of a background task: worker events feed the live /status counters."""
        deps = self.turn_deps()
        live = self.live
        previous = deps.observer

        def observe(seq: int, kind: str, summary: str) -> None:
            if kind == "step_done":
                live.step(session_id)
            if previous is not None:
                previous(seq, kind, summary)

        def on_reply(reply: Any) -> None:
            live.tokens(session_id, getattr(reply, "input_tokens", 0), getattr(reply, "output_tokens", 0))

        model = _UsageTapModel(deps.model, on_reply) if deps.model is not None else None
        return replace(deps, observer=observe, model=model)

    def worker_task(self, session_id: str, task: str, display: str) -> WorkerTask:
        return WorkerTask(session_id=session_id, task_text=task, display_text=display,
                          effective_cfg=self.effective_cfg(), turn_deps=self.worker_turn_deps(session_id))

    def account_report(self, report: Report) -> None:
        """Replace a session's cumulative contribution, including partial reports."""
        previous = self.session_totals.get(report.session, (0.0, 0, 0, 0))
        tokens_in, tokens_out = int(getattr(report, "tokens_in", 0)), int(getattr(report, "tokens_out", 0))
        self.last_usd += report.usd - previous[0]
        self.last_steps += report.steps - previous[1]
        self.last_tokens_in += tokens_in - previous[2]
        self.last_tokens_out += tokens_out - previous[3]
        self.session_totals[report.session] = (report.usd, report.steps, tokens_in, tokens_out)

    def effective_cfg(self) -> Config:
        if self.model_override:
            return replace(self.cfg, model=replace(self.cfg.model, model=self.model_override))
        return self.cfg

    def turn_deps(self) -> Deps:
        """Deps for every task turn (new or resumed): the current approval mode governs real confirmations.

        The same live mode and confirmation callback is used for new and resumed local turns.
        In the simple cycle profile every observed step also captures a workspace snapshot.
        """
        deps = replace(self.deps, approval_mode=self.approval_mode, confirm=self.confirm,
                       phase=self.phase, goal=self.goal, plan_gate=self.plan_gate)
        if self.cfg.cycle.profile == "simple" and deps.write_journal is None:
            # Simple does not use write-journal receipts (rewind/rollback stay advanced).
            deps = replace(deps, write_journal=SimpleWriteJournal())
        history = self.cycle_history
        if history is None:
            return deps
        previous = deps.observer

        def observe(seq: int, kind: str, summary: str) -> None:
            if previous is not None:
                previous(seq, kind, summary)
            try:
                history.capture(int(seq))
            except Exception as exc:  # noqa: BLE001 — best effort, the step must not fail
                if self.cycle_snapshot_failed is not None:
                    self.cycle_snapshot_failed(f"snapshot_failed на шаге {seq}: {type(exc).__name__}")

        return replace(deps, observer=observe)


def intake_turn(
    cfg: Config,
    state: ChatReplState,
    goal: str,
    session_id: str,
    input_fn: Callable[[str], str],
    out_fn: Callable[[str], None],
) -> str:
    """Careful: глубокий опрос и одобрение фич. Ultra: без вопросов и без выдуманных ответов (W045-02).

    Запускается только при явном ``state.intake_mode`` (``--intake``/``/intake``), не от режима подтверждений.
    """

    def ask(question) -> str:
        out_fn(f"intake-вопрос [{question.id}]: {question.text}")
        out_fn(f"  зачем: {question.why}")
        if question.options:
            out_fn("  варианты: " + "; ".join(question.options))
        default = getattr(question, "default", None)
        prompt = f"ответ [{default}]: " if default else "ответ: "
        ans = input_fn(prompt)
        if not ans.strip() and default:
            return str(default)
        return ans

    def approve(idea) -> bool:
        out_fn(f"feature-идея [{idea.id}]: {idea.title} — {idea.why}")
        return is_approve(input_fn("одобрить? [y/N] "))

    store = Path(cfg.session.dir) / f"intake-{session_id}.json"
    skill = conduct(goal, ask=ask, approve=approve, mode=state.intake_mode,
                    session_id=session_id, store=store)
    state.last_intake = skill
    out_fn(f"spec одобрена (режим={skill.mode.value}, идей={len(skill.ideas)}); начинаю реализацию")
    return skill.handoff()


def _apply_pending_plan(state: ChatReplState, line: str) -> str:
    task = line
    plan = state.pending_plan
    if state.phase == PHASE_BUILD and plan and not plan.get("used"):
        content = str(plan.get("plan_content") or "")
        if content:
            task = (f"{line}\n\nОдобренный владельцем план {plan.get('plan_id')} "
                    f"({plan.get('plan_path')}):\n{content}")
        plan["used"] = True
    return task


def dispatch_composer_input(
    state: ChatReplState,
    text: str,
    *,
    key: str = "enter",
    out_fn: Callable[[str], None] = print,
) -> tuple[str, bool, str]:
    """Dispatch composer input separating ``Ctrl-S`` steer from ``Enter`` queue/submit (`H08-S04-17`).

    Transparently expands any ``[Pasted text #n]`` chips from ``state.paste_buffer``
    before dispatching. Returns ``(action, ok, message)``.
    """
    display_text = state.paste_buffer.ingest(text) if state.paste_buffer.should_collapse(text) else text
    expanded = state.paste_buffer.expand(display_text).strip()
    worker_busy = state.worker is not None and state.worker.state != "idle"
    action = classify_submit_action(key, worker_busy=worker_busy)

    if action == SUBMIT_ACTION_STEER:
        if state.worker is None:
            msg = "steer_unavailable: воркер не запущен"
            out_fn(msg)
            return action, False, msg
        ok, msg = state.worker.steer(expanded)
        out_fn(sanitize_terminal_output(msg))
        return action, ok, msg

    err = validate_task_text(expanded)
    if err is not None:
        out_fn(err)
        return action, False, err

    if state.worker is None:
        return action, True, expanded

    sid = new_session_id()
    task = _apply_pending_plan(state, expanded)
    wtask = state.worker_task(sid, task, display_text.strip() or expanded)
    if action == SUBMIT_ACTION_QUEUE:
        ok, msg = state.worker.enqueue(wtask)
    else:
        ok, msg = state.worker.submit(wtask)
    if not ok or action == SUBMIT_ACTION_QUEUE:
        out_fn(sanitize_terminal_output(msg))
    return action, ok, msg


def run_chat_repl(
    cfg: Config,
    deps: Deps,
    *,
    client: SwarmdeckClient | None = None,
    input_fn: Callable[[str], str] = input,
    out_fn: Callable[[str], None] = print,
    approval_mode: str = "careful",
    initial_session_id: str | None = None,
    phase: str | None = None,
    blocking_turn: bool = False,
    queue_limit: int = DEFAULT_QUEUE_LIMIT,
    intake_mode: str = INTAKE_OFF,
    interactive: bool | None = None,
) -> int:
    """Interactive terminal chat session with slash commands (`/sync`, `/agents`, `/steer`, `/preset`, `/status`, `/resume`, `/clear`)."""
    if approval_mode not in SELECTABLE_CHAT_MODES:
        raise ValueError(f"неизвестный режим подтверждения: {approval_mode}")
    validated_limit = validate_queue_limit(queue_limit)
    if intake_mode not in INTAKE_CHOICES:
        raise ValueError(f"неизвестный режим intake: {intake_mode}")
    if initial_session_id is not None:
        if not isinstance(initial_session_id, str) or not SESSION_ID.fullmatch(initial_session_id):
            raise ValueError("недопустимое имя сессии")
        try:
            validate_session_path(Path(cfg.session.dir), initial_session_id)
        except SessionError as exc:
            raise ValueError(str(exc)) from exc
    # W045-08: the queue offer asks only on a real terminal; piped input queues without asking.
    ask_queue = (_stdin_is_tty() and input_fn is input) if interactive is None else bool(interactive)
    api = client or LocalOfflineSwarmdeckClient(cfg)
    state = ChatReplState(
        cfg=cfg,
        deps=deps,
        client=api,
        approval_mode=approval_mode,
        active_session_id=initial_session_id,
        confirm=_confirm_with(input_fn, out_fn),
        phase=phase if phase in (PHASE_PLAN, PHASE_BUILD) else PHASE_BUILD,
        plan_gate=_plan_review_with(input_fn, out_fn),
        cycle_snapshot_failed=lambda message: out_fn(message),
        intake_mode=intake_mode,
    )
    state_lock = threading.Lock()
    worker: WorkerController | None = None
    if not blocking_turn:
        def _on_worker_complete(wtask: WorkerTask, report: Report) -> None:
            with state_lock:
                state.active_session_id = getattr(report, "session", wtask.session_id)
                state.account_report(report)
                state.last_report = report
                state.live.drop(wtask.session_id)
                _absorb_plan_report(state, report, worker.say if worker is not None else out_fn)

        def _on_worker_error(wtask: WorkerTask, _exc: BaseException) -> None:
            state.live.drop(wtask.session_id)

        worker = WorkerController(
            run_task_fn=lambda c, d, t, s: run_task(c, d, t, s),
            out_fn=out_fn,
            queue_limit=validated_limit,
            on_complete=_on_worker_complete,
            on_error=_on_worker_error,
            on_state_change=lambda s: setattr(state, "worker_status", s),
        )
        state.worker = worker
        state.cycle_snapshot_failed = worker.say
    say = worker.say if worker is not None else out_fn

    say(
        f"sqwidix chat (model={cfg.model.model}, mode={state.approval_mode}, phase={state.phase}) — "
        "введите задачу или /help для списка команд."
    )
    keymap_notice = maybe_notify_keymap_conflicts()
    if keymap_notice:
        say(sanitize_terminal_output(keymap_notice))
    if cfg.server is not None:
        say("локальный offline-режим: раздел [server] не используется, задача выполняется этой машиной.")

    try:
        while True:
            try:
                raw = input_fn("sqwidix> ")
                if raw.startswith(CTRL_S_KEY):
                    state.interrupts = 0
                    dispatch_composer_input(state, raw[1:], key=CTRL_S_KEY, out_fn=say)
                    continue
                line = raw.strip()
                if not line:
                    continue
                state.interrupts = 0

                if not line.startswith("/"):
                    from ..layout_recovery import suggest

                    hint = suggest(line)
                    if hint is not None:
                        say(sanitize_terminal_output(f"Возможно, неверная раскладка: {hint.suggestion}"))
                if line.startswith("/"):
                    should_exit, code = _handle_slash(state, line, say, input_fn)
                    if should_exit:
                        return code
                    continue
            except EOFError:
                say("выход.")
                return 0
            except KeyboardInterrupt:
                if worker is not None and worker.state in ("running", "stopping"):
                    state.interrupts += 1
                    st = worker.status()
                    sid = st.session_id or state.active_session_id or "active"
                    if state.interrupts >= 2:
                        worker.stop(clear_queue=True, timeout=0.1)
                        say(f"\nпрервано; сессия {sid} сохранена (/resume {sid}).")
                        return 0
                    worker.request_stop(clear_queue=False, mode="interrupt", reason="user")
                    say(
                        format_interrupt_hint(
                            session_id=sid,
                            background_tasks=1,
                            worker_state=st.state,
                            queue_len=st.queue_len,
                        )
                    )
                    continue
                say("\nпрервано.")
                return 0

            display_line = state.paste_buffer.ingest(line) if state.paste_buffer.should_collapse(line) else line
            expanded_line = state.paste_buffer.expand(display_line).strip()

            if worker is not None:
                if worker.state != "idle":
                    _offer_queue(state, display_line, expanded_line, ask_queue, input_fn, say)
                    continue
                err = validate_task_text(expanded_line)
                if err is not None:
                    say(err)
                    continue
                if not deps.model.check():
                    say("модель недоступна: задача не начата")
                    return 2
                sid = new_session_id()
                with state_lock:
                    state.active_session_id = sid
                    _begin_cycle_turn(state, sid, say)
                    state.history.append(expanded_line)
                    task = _apply_pending_plan(state, expanded_line)
                    effective = state.effective_cfg()
                if state.intake_mode in INTAKE_MODES:
                    try:
                        task = intake_turn(effective, state, expanded_line, sid, input_fn, say)
                    except (IntakeError, EOFError) as exc:
                        say(f"intake прерван: {exc}")
                        continue
                ok, msg = worker.submit(
                    WorkerTask(
                        session_id=sid,
                        task_text=task,
                        display_text=display_line,
                        effective_cfg=effective,
                        turn_deps=state.worker_turn_deps(sid),
                    )
                )
                if not ok:
                    say(msg)
                continue

            # Run a synchronous task turn (`blocking_turn=True`)
            if not deps.model.check():
                say("модель недоступна: задача не начата")
                return 2

            sid = new_session_id()
            state.active_session_id = sid
            _begin_cycle_turn(state, sid, say)
            state.history.append(expanded_line)
            task = _apply_pending_plan(state, expanded_line)
            effective = state.effective_cfg()
            if state.intake_mode in INTAKE_MODES:
                try:
                    task = intake_turn(effective, state, expanded_line, sid, input_fn, say)
                except (IntakeError, EOFError) as exc:
                    say(f"intake прерван: {exc}")
                    continue
            try:
                report = run_task(effective, state.turn_deps(), task, sid)
            except KeyboardInterrupt:
                # Ctrl-C interrupts the turn (the session stays resumable); a second consecutive one leaves the REPL.
                state.interrupts += 1
                if state.interrupts >= 2:
                    say(f"\nпрервано; сессия {sid} сохранена (/resume {sid}).")
                    return 0
                say(format_interrupt_hint(session_id=sid))
                continue
            state.interrupts = 0
            state.account_report(report)
            state.last_report = report
            _absorb_plan_report(state, report, say)
            diff_note = render_chat_output(str(report.diff["note"]), kind="command") if report.diff and report.diff.get("note") else ""
            diff_line = f"\n{diff_note}" if diff_note else ""
            pause = f"  пауза: {report.pause_reason}" if report.pause_reason else ""
            safe_summary = render_chat_output(str(report.summary), kind="reply")
            say(
                f"итог: {safe_summary}\nсессия: {report.session}  шагов: {report.steps}  "
                f"фаза: {report.phase}{pause}  потрачено: {report.usd:.4f} USD  "
                f"токены: in={report.tokens_in} out={report.tokens_out}"
                f"{'  [partial]' if report.partial else ''}{diff_line}"
            )
    finally:
        if worker is not None:
            worker.stop(clear_queue=True, timeout=0.1)


def _offer_queue(state: ChatReplState, display: str, text: str, ask: bool,
                 input_fn: Callable[[str], str], out_fn: Callable[[str], None]) -> bool:
    """W045-08: a new task while the worker is busy is offered to the queue (Enter = yes).

    Non-interactive input (not a tty) queues without asking and says so. Same path as ``/queue <текст>``.
    """
    assert state.worker is not None
    err = validate_task_text(text)
    if err is not None:
        out_fn(err)
        return False
    if ask:
        try:
            answer = input_fn(QUEUE_OFFER_PROMPT).strip().lower()
        except EOFError:
            answer = "n"
        if answer not in ("", "y", "yes", "д", "да"):
            out_fn("задача не поставлена: воркер занят (/queue <текст> или /stop-worker).")
            return False
    else:
        out_fn("воркер занят — задача поставлена в очередь (как /queue).")
    sid = new_session_id()
    ok, msg = state.worker.enqueue(state.worker_task(sid, _apply_pending_plan(state, text), display))
    out_fn(sanitize_terminal_output(msg))
    return ok


def _begin_cycle_turn(state: ChatReplState, sid: str, out_fn: Callable[[str], None]) -> None:
    """S133-13: a simple-profile turn starts with a baseline workspace snapshot."""
    state.cycle_history = None
    if state.cfg.cycle.profile != "simple":
        return
    try:
        session_dir = validate_session_path(Path(state.cfg.session.dir), sid)
        history = SimpleCycleHistory(session_dir / "snapshots", Path(state.cfg.workspace.root))
        history.capture(0)
    except Exception as exc:  # noqa: BLE001 — snapshot errors never block the turn
        out_fn(f"snapshot_failed на шаге 0: {type(exc).__name__}")
        return
    state.cycle_history = history


def _simple_history_for(state: ChatReplState) -> SimpleCycleHistory | None:
    """Load the current turn's simple history (also after a REPL restart with --session)."""
    if state.cycle_history is not None:
        return state.cycle_history
    if not state.active_session_id or not SESSION_ID.fullmatch(state.active_session_id):
        return None
    try:
        session_dir = validate_session_path(Path(state.cfg.session.dir), state.active_session_id)
    except SessionError:
        return None
    root = session_dir / "snapshots"
    if not (root / "index.json").is_file():
        return None
    try:
        state.cycle_history = SimpleCycleHistory(root, Path(state.cfg.workspace.root))
    except Exception:  # noqa: BLE001 — an unavailable history is reported by the command
        return None
    return state.cycle_history


def _simple_resume_deps(state: ChatReplState, session_dir: Path, holder: dict[str, Any],
                        out_fn: Callable[[str], None]) -> Deps:
    """Simple-resume: история снимков создаётся и захватывается только после claim.

    Observer попадает в Session лишь внутри _resume_claimed, то есть уже под
    успешным HandoffStore.claim(); busy resume не создаёт каталог/snapshot.
    """
    deps = replace(state, cycle_history=None).turn_deps()
    previous = deps.observer

    def observe(seq: int, kind: str, summary: str) -> None:
        if previous is not None:
            previous(seq, kind, summary)
        if holder.get("failed"):
            return
        history = holder.get("history")
        if history is None:
            try:
                history = SimpleCycleHistory(session_dir / "snapshots", Path(state.cfg.workspace.root))
                if not history.entries:
                    history.capture(0)
                holder["history"] = history
            except Exception as exc:  # noqa: BLE001 — resume itself must still run
                holder["failed"] = True
                out_fn(f"snapshot_failed на шаге 0: {type(exc).__name__}")
                return
        try:
            history.capture(int(seq))
        except Exception as exc:  # noqa: BLE001 — best effort, the step must not fail
            if state.cycle_snapshot_failed is not None:
                state.cycle_snapshot_failed(f"snapshot_failed на шаге {seq}: {type(exc).__name__}")

    return replace(deps, observer=observe)


def _confirm_with(input_fn: Callable[[str], str], out_fn: Callable[[str], None]
                  ) -> Callable[[str, str], bool | str]:
    """S133-03/A1-Z2: меню once/always/reject; `y`/`n` старого вида продолжают работать."""
    def confirm(label: str, reason: str) -> bool | str:
        out_fn(f"требуется подтверждение: {label} ({reason})")
        try:
            return owner_answer(input_fn(CONFIRM_PROMPT))
        except EOFError:
            return False

    return confirm


def _plan_review_with(input_fn: Callable[[str], str], out_fn: Callable[[str], None]
                      ) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Owner review gate for a written plan (waiting_plan -> approve/revise/stop)."""
    def gate(payload: dict[str, Any]) -> dict[str, Any]:
        out_fn(f"план {payload.get('plan_id')} записан: {payload.get('plan_path')}")
        content = str(payload.get("plan_content") or "")
        if content:
            out_fn(content[:4000] + ("\n... (полный план в файле)" if len(content) > 4000 else ""))
        try:
            answer = input_fn("ревью плана: approve/revise/stop [approve]: ").strip().lower()
            if answer in ("", "a", "approve", "y", "yes", "да", "д"):
                return {"decision": "approve"}
            if answer in ("r", "revise", "доработать", "правки"):
                try:
                    note = input_fn("что доработать: ").strip()
                except EOFError:
                    note = ""
                return {"decision": "revise", "note": note}
        except EOFError:
            pass
        return {"decision": "stop"}

    return gate


def _absorb_plan_report(state: ChatReplState, report: Report, out_fn: Callable[[str], None]) -> None:
    """Keep the written plan for the explicit plan -> build transition (S139-18)."""
    rich = report.report if isinstance(report.report, dict) else None
    if rich and isinstance(rich.get("suggestions"), list):
        from ..summary_cards import format_suggestion_hints

        hint = format_suggestion_hints(rich["suggestions"])
        if hint:
            out_fn(sanitize_terminal_output(hint))
    if not rich or not rich.get("plan_path"):
        return
    approved = bool(rich.get("approved"))
    state.pending_plan = {
        "plan_id": rich.get("plan_id"),
        "plan_path": rich.get("plan_path"),
        "plan_content": rich.get("plan_content") or "",
        "summary": rich.get("summary") or "",
        "approved": approved,
        "used": False,
    }
    if approved:
        state.phase = PHASE_BUILD
        out_fn(f"план одобрен: {rich.get('plan_path')}; режим build — следующая задача применит план.")
    elif report.stop_reason == "waiting_plan":
        out_fn(f"план ждёт ревью: {rich.get('plan_path')}; /build — явный переход к реализации.")


def _split_goal_args(args: list[str]) -> tuple[str, list[str]]:
    objective: list[str] = []
    checks: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--check" and index + 1 < len(args):
            checks.append(args[index + 1])
            index += 2
            continue
        if token.startswith("--check="):
            checks.append(token.split("=", 1)[1])
            index += 1
            continue
        objective.append(token)
        index += 1
    return " ".join(objective).strip(), checks


def _handle_slash(state: ChatReplState, line: str, out_fn: Callable[[str], None],
                  input_fn: Callable[[str], str] | None = None) -> tuple[bool, int]:
    parts = line.split()
    cmd = parts[0].lower()
    args = parts[1:]

    if cmd in {"/exit", "/quit"}:
        out_fn("выход.")
        return True, 0

    if cmd == "/help":
        out_fn(
            "Доступные слэш-команды:\n"
            "  /status                    — текущая сессия, модель, режим, статус воркера, очередь, расход USD и токены\n"
            "  /queue [<текст>|clear]     — поставить задачу в очередь, показать очередь или очистить её\n"
            "  /stop-worker [--clear]     — остановить текущий фоновый воркер (--clear очищает очередь)\n"
            "  /mode <ultra|careful|smart|always|never|plan|build|architect> — режим подтверждения или фаза сессии\n"
            "  /intake <careful|ultra|off> — опрос перед задачей (по умолчанию off; режим подтверждения его не включает)\n"
            "  /plan                      — жёсткий read-only Plan-режим (только чтение и plan-файл)\n"
            "  /build [задача]            — режим реализации; одобренный план подставляется в задачу\n"
            "  /goal <objective> --check <contains:|regex:|absent:|exit:> — цель с независимым verifier\n"
            "  /goal off                  — снять цель\n"
            "  /goal-draft <objective> --check ... — карточка цели (read-only) с owner-gate\n"
            "  /agents [session_id]       — показать дерево субагентов (root, root.1...)\n"
            "  /steer <текст>             — отправить директиву активному воркеру (или /steer <agent> <текст> в --blocking-turn)\n"
            "  /preset save [имя]         — сохранить текущую сессию как пресет (~/.sqwidix/presets)\n"
            "  /preset load <имя> [--trust] [--overwrite] — новая сессия из пресета: разговор, инструкции, настройки\n"
            "  /preset list               — пресеты сессий\n"
            "  /checks <имя>              — запустить пресет проверок (pytest, typecheck, test, build)\n"
            "  /sync [staging_id]         — показать preview синхронизации рабочей папки\n"
            "  /memory inbox|import|export|search — локальная память и предложения\n"
            "  /resume save <tag>          — закладка текущей сессии\n"
            "  /resume <session_id>       — возобновить прерванную сессию с чекпоинта\n"
            "  /clear                     — сбросить активный контекст в REPL\n"
            "  /new                       — начать новую сессию\n"
            "  /model [имя|профиль]       — показать, переключить модель или применить LLM-профиль\n"
            "  /skills [list|install <имя> [project|global]] — скиллы: список, установка, поиск\n"
            "  /branch [имя|switch <имя>] — ветки чата (создать, переключить, список)\n"
            "  /undo [checkpoint_id]      — simple: предыдущий шаг; advanced: последний чекпоинт\n"
            "  /redo                      — simple: вперёд к следующему шагу\n"
            "  /rewind [list|<seq> [both|conversation|files]] — точки write-journal: разговор и/или файлы\n"
            "  /dict [термин=описание]    — словарь терминов проекта\n"
            "  /diff [staging_id]         — сводка локального diff скачанного staging\n"
            "  /btw <вопрос>              — разовый побочный вопрос без изменения истории и без инструментов\n"
            "  /keys [refresh]            — диагностика конфликтов горячих клавиш ОС и терминала\n"
            "  /quit, /exit               — выход из чата"
        )
        return False, 0

    if state.worker_busy() and _mutating_command(cmd, args):
        # W045-08: no file/context mutation while the background worker may be writing.
        out_fn(f"worker_busy: {cmd} недоступна, пока воркер работает; дождитесь завершения или /stop-worker")
        return False, 0

    if cmd == "/intake":
        if not args:
            out_fn(f"intake: {state.intake_mode} (доступно: {', '.join(INTAKE_CHOICES)})")
            return False, 0
        value = args[0].lower()
        if value not in INTAKE_CHOICES:
            out_fn(f"использование: /intake <{'|'.join(INTAKE_CHOICES)}>")
            return False, 0
        state.intake_mode = value
        out_fn(f"intake: {value}" + ("" if value == INTAKE_OFF else " — следующая задача начнётся с intake"))
        return False, 0

    if cmd == "/btw":
        question = line.split(maxsplit=1)[1].strip() if len(line.split(maxsplit=1)) > 1 else ""
        question = state.paste_buffer.expand(question).strip()
        if not question:
            out_fn("использование: /btw <вопрос> — разовый вопрос без изменения истории сессии")
            return False, 0
        if state.deps.model is None:
            out_fn("модель не настроена для /btw.")
            return False, 0
        ctx = load_session_btw_context(
            state.cfg.session.dir,
            state.active_session_id,
            fallback_history=state.history,
            system_prompt=state.btw_system_prompt,
            tool_schemas=state.btw_tool_schemas,
        )
        try:
            res = run_btw(
                question,
                model=state.deps.model,
                system_prompt=ctx.system_prompt,
                history=ctx.history,
                tool_schemas=ctx.tool_schemas,
                max_steps=DEFAULT_BTW_MAX_STEPS,
            )
        except Exception as exc:  # noqa: BLE001 — ephemeral /btw must never crash the REPL
            out_fn(f"ошибка /btw: {sanitize_terminal_output(redact(str(exc)))}")
            return False, 0
        safe_answer = render_chat_output(res.answer, kind="reply")
        out_fn(f"[btw] {safe_answer}")
        return False, 0

    if cmd == "/keys":
        refresh = bool(args and args[0].lower() in ("refresh", "--refresh", "reload"))
        snapshot = get_cached_keymap_conflicts(refresh=refresh, cache=state.keymap_cache)
        out_fn(sanitize_command_output(format_keymap_report(snapshot)))
        return False, 0

    if cmd == "/new":
        state.active_session_id = None
        state.cycle_history = None
        state.history.clear()
        out_fn("новая сессия: следующая строка начнёт новую задачу.")
        return False, 0

    if cmd == "/model":
        if args:
            name = args[0]
            if name in state.cfg.model_profiles:
                # S134-04: a saved profile is validated by the backend before it is
                # applied; a failed probe prints one clear line and changes nothing.
                from ..llm_profiles import switch_profile

                result = switch_profile(state.cfg, name)
                if not result.ok or result.model is None or result.config is None:
                    out_fn(f"LLM-профиль {name} не применён: {result.detail}")
                    return False, 0
                state.cfg = replace(state.cfg, model=result.config)
                state.deps = replace(state.deps, model=result.model)
                state.model_profile, state.model_override = name, None
                out_fn(f"LLM-профиль {name} применён: {result.config.model} ({result.detail})")
            else:
                state.model_override = args[0]
                state.model_profile = None
                out_fn(f"модель сессии переключена на: {state.model_override}")
        else:
            cur = state.model_override or state.cfg.model.model
            line = f"модель: {cur} (используйте /model <имя> для смены)"
            if state.model_profile:
                line = f"модель: {cur} (профиль {state.model_profile}; используйте /model <имя> для смены)"
            if state.cfg.model_profiles:
                from ..llm_profiles import describe_profiles

                line += f"\nпрофили: {describe_profiles(state.cfg)}"
            out_fn(line)
        return False, 0

    if cmd == "/skills":
        from ..skills_marketplace import (
            install_marketplace_skill,
            list_installed_skills,
            plan_marketplace_install,
            search_marketplace,
        )

        # S137-13: опциональный scope project|global; назначение печатается до записи.
        scope = "global"
        if args and args[0] in ("project", "global"):
            scope = args[0]
            args = args[1:]
        if args and args[0] == "install" and len(args) >= 3 and args[2] in ("project", "global"):
            scope = args[2]
        workspace = Path(state.cfg.workspace.root) if scope == "project" else None
        if not args or args[0] == "list":
            installed = list_installed_skills(scope=scope, workspace=workspace)
            if not installed:
                out_fn(f"установленных скиллов (scope={scope}) нет. Используйте /skills <запрос> для поиска.")
            else:
                out_fn(f"установленные скиллы (scope={scope}): " + ", ".join(str(s.get("name", "?")) for s in installed))
            return False, 0
        if args[0] == "install" and len(args) >= 2:
            try:
                plan = plan_marketplace_install(args[1], scope=scope, workspace=workspace)
                for line in plan.lines():  # до записи: владелец видит, куда пишем
                    out_fn(line)
                res = install_marketplace_skill(args[1], scope=scope, workspace=workspace)
                out_fn(f"скилл установлен: {res.name} ({', '.join(res.targets)})")
            except Exception as exc:  # noqa: BLE001
                out_fn(f"ошибка установки скилла: {redact(str(exc))}")
            return False, 0
        query = " ".join(args)
        try:
            found = search_marketplace(query, limit=5)
            if not found:
                out_fn(f"по запросу {query!r} скиллы не найдены.")
            else:
                out_fn("\n".join(f"- {s.name}: {s.description}" for s in found))
        except Exception as exc:  # noqa: BLE001
            out_fn(f"ошибка поиска скиллов: {redact(str(exc))}")
        return False, 0

    if cmd == "/branch":
        state.branches[state.active_branch] = list(state.history)
        if not args or args[0] == "list":
            names = ", ".join(f"*{b}" if b == state.active_branch else b for b in state.branches)
            out_fn(f"ветки чата: {names}")
            return False, 0
        if args[0] == "switch" and len(args) >= 2:
            target = args[1]
            if target not in state.branches:
                out_fn(f"ветка {target!r} не найдена.")
                return False, 0
            state.active_branch = target
            state.history = list(state.branches[target])
            out_fn(f"переключено на ветку {target} (сообщений: {len(state.history)})")
            return False, 0
        target = args[0]
        if target not in state.branches:
            state.branches[target] = list(state.history)
        state.active_branch = target
        state.history = list(state.branches[target])
        out_fn(f"активная ветка: {target} (сообщений: {len(state.history)})")
        return False, 0

    if cmd == "/undo":
        if state.cfg.cycle.profile == "simple":
            history = _simple_history_for(state)
            if history is None or not history.entries:
                out_fn("undo_unavailable: нет снапшота шага в этой сессии")
                return False, 0
            try:
                restored, deleted = history.undo()
            except (UndoUnavailable, UndoConflict) as exc:
                out_fn(redact(str(exc)))
                return False, 0
            except Exception as exc:  # noqa: BLE001 — команда не должна ронять REPL
                out_fn(f"undo недоступен: {type(exc).__name__}")
                return False, 0
            status = history.status()
            out_fn(f"undo выполнен: шаг={status['step']}, восстановлено={len(restored)}, "
                   f"удалено={len(deleted)}, можно redo={status['can_redo']}")
            return False, 0
        from ..patch import TurnCheckpointStore

        try:
            store = TurnCheckpointStore(Path(state.cfg.session.dir), Path(state.cfg.workspace.root))
            restored = store.undo(args[0] if args else None)
            out_fn(f"откат выполнен ({len(restored)} файл(ов)): {', '.join(restored)}")
        except Exception as exc:  # noqa: BLE001
            out_fn(f"undo недоступен: {redact(str(exc))}")
        return False, 0

    if cmd == "/redo":
        if state.cfg.cycle.profile != "simple":
            out_fn("redo_unavailable: redo доступен только в simple-профиле")
            return False, 0
        history = _simple_history_for(state)
        if history is None or not history.entries:
            out_fn("redo_unavailable: нет снапшота шага в этой сессии")
            return False, 0
        try:
            restored, deleted = history.redo()
        except (RedoUnavailable, RedoConflict) as exc:
            out_fn(redact(str(exc)))
            return False, 0
        except Exception as exc:  # noqa: BLE001
            out_fn(f"redo недоступен: {type(exc).__name__}")
            return False, 0
        status = history.status()
        out_fn(f"redo выполнен: шаг={status['step']}, восстановлено={len(restored)}, "
               f"удалено={len(deleted)}, можно undo={status['can_undo']}")
        return False, 0

    if cmd == "/rewind":
        if state.cfg.cycle.profile == "simple":
            out_fn("rewind_unavailable: rewind использует write-journal и доступен только в advanced-профиле "
                   "(в simple используйте /undo и /redo)")
            return False, 0
        # S132-12: выбор «разговор+файлы / только разговор / только файлы» поверх checkpoint.json
        # и write-journal receipts; S135-09: fork вместо удаления истории.
        from ..rewind import SessionRewind

        base = Path(state.cfg.session.dir)
        sid = state.active_session_id
        if not sid:
            items = list_non_empty_sessions(base)
            sid = items[-1]["session_id"] if items else None
        if not sid:
            out_fn("нет сессий: сначала выполните задачу.")
            return False, 0
        try:
            session_dir = validate_session_path(base, sid)
        except SessionError as exc:
            out_fn(f"rewind недоступен: {exc}")
            return False, 0

        def show_points(selectable: bool) -> None:
            out_fn(f"точки rewind сессии {sid} (новые сверху):")
            for index, point in enumerate(reversed(points), 1):
                conv = f"да ({point['conversation_messages']})" if point["conversation"] else "нет"
                prefix = f"[{index}] " if selectable else ""
                out_fn(f"  {prefix}seq={point['write_seq']}  шаг={point['step']}  "
                       f"файл={point.get('path') or '-'}  разговор={conv}")

        try:
            rewind = SessionRewind(session_dir, Path(state.cfg.workspace.root))
            points = rewind.points()
            if not points:
                out_fn(f"в сессии {sid} нет точек rewind (журнал записей пуст).")
                return False, 0
            if args and args[0].lower() == "list":
                show_points(selectable=False)
                return False, 0
            selected = None
            mode = ""
            if args:
                try:
                    seq = int(args[0])
                except ValueError:
                    out_fn("использование: /rewind [list|<seq> [both|conversation|files]]")
                    return False, 0
                selected = next((p for p in points if p["write_seq"] == seq), None)
                if selected is None:
                    out_fn(f"точки seq={seq} нет; /rewind list покажет доступные.")
                    return False, 0
                aliases = {"both": "both", "all": "both", "conversation": "task", "task": "task",
                           "talk": "task", "files": "files", "file": "files"}
                if len(args) > 1:
                    mode = aliases.get(args[1].lower(), "")
                    if not mode:
                        out_fn("режим: both (разговор+файлы), conversation (только разговор) или files (только файлы)")
                        return False, 0
            if input_fn is None:
                out_fn("выбор недоступен в этом режиме; используйте /rewind <seq> <both|conversation|files>.")
                return False, 0
            if selected is None:
                show_points(selectable=True)
                try:
                    choice = input_fn("номер точки (q — отмена): ").strip().lower()
                except EOFError:
                    choice = "q"
                if choice in ("q", ""):
                    out_fn("отменено.")
                    return False, 0
                if not choice.isdigit() or not 1 <= int(choice) <= len(points):
                    out_fn("неверный номер точки.")
                    return False, 0
                selected = points[len(points) - int(choice)]  # список показан новыми сверху
            if not mode:
                out_fn("что восстановить?\n  1) разговор+файлы\n  2) только разговор\n  3) только файлы")
                try:
                    choice = input_fn("вариант [1]: ").strip()
                except EOFError:
                    choice = ""
                mode = {"1": "both", "2": "task", "3": "files", "": "both"}.get(choice, "")
                if not mode:
                    out_fn("неверный вариант.")
                    return False, 0
            seq = int(selected["write_seq"])
            if mode in ("task", "both") and not selected["conversation"]:
                out_fn(f"для seq={seq} нет снимка разговора; доступен только /rewind {seq} files")
                return False, 0
            if mode in ("files", "both") and not selected["files_available"]:
                out_fn(f"для seq={seq} нет проверенных версий файлов; доступен только /rewind {seq} conversation")
                return False, 0
            affected = selected["tracked_files"]
            if mode in ("files", "both"):
                try:
                    affected = len(rewind.plan_files(seq))
                except Exception:  # noqa: BLE001 — предпросмотр не должен ломать подтверждение
                    pass
            try:
                answer = input_fn(f"применить rewind к seq={seq} ({mode}, файлов: {affected})? [y/N] ").strip().lower()
            except EOFError:
                answer = ""
            if answer not in ("y", "yes", "д", "да"):
                out_fn("отменено.")
                return False, 0
            outcome = rewind.restore(seq, mode)
            if mode in ("files", "both"):
                out_fn(f"файлы: восстановлено={len(outcome.restored)}, удалено={len(outcome.deleted)}, "
                       f"оставлено={len(outcome.kept)}, конфликтов={len(outcome.conflicts)}")
                if outcome.conflicts:
                    out_fn("конфликты (внешние правки не тронуты): " + ", ".join(outcome.conflicts))
            if outcome.fork:
                out_fn(f"разговор: fork {outcome.fork} (событие restore #{outcome.event_seq}); "
                       f"продолжить: /resume {outcome.fork}")
            else:
                out_fn(f"событие restore #{outcome.event_seq} добавлено в журнал; история не удалена.")
        except Exception as exc:  # noqa: BLE001 — команда не должна ронять REPL
            out_fn(f"rewind недоступен: {redact(str(exc))}")
        return False, 0

    if cmd == "/dict":
        if not args:
            if not state.dictionary:
                out_fn("словарь проекта пуст. Добавьте: /dict термин=определение")
            else:
                out_fn("\n".join(f"- {k}: {v}" for k, v in sorted(state.dictionary.items())))
            return False, 0
        raw = " ".join(args)
        if "=" in raw:
            term, desc = raw.split("=", 1)
            term, desc = term.strip(), desc.strip()
            if term:
                state.dictionary[term] = desc
                out_fn(f"словарь обновлён: {term} = {desc}")
                return False, 0
        val = state.dictionary.get(raw.strip())
        out_fn(f"{raw.strip()}: {val}" if val else f"термин {raw.strip()!r} не найден в словаре")
        return False, 0

    if cmd == "/diff":
        if state.cfg.server is None:
            out_fn("нет профиля [server]: сравнивать не с чем (harness sync diff требует скачанного staging).")
            return False, 0
        staging_id = args[0] if args else "chat-preview"
        try:
            from harness_remote.sync_transport import compute_local_diff

            diff = compute_local_diff(state.cfg, owner_id=state.cfg.server.owner_id, staging_id=staging_id)
            out_fn(f"diff ({staging_id}): новых={len(diff.added)}, изменено={len(diff.modified)}, "
                   f"конфликтов={len(diff.conflicts)}, без изменений={len(diff.unchanged)}")
        except ModuleNotFoundError:
            out_fn("команда /diff требует пакета sqwidix-remote (pip install 'sqwidix[remote]').")
        except Exception as exc:  # noqa: BLE001
            out_fn(f"ошибка diff: {redact(str(exc))}")
        return False, 0

    if cmd == "/clear":
        state.active_session_id = None
        state.cycle_history = None
        state.history.clear()
        # Keep accounting (and its per-session baseline) across context resets.
        out_fn("контекст чата очищен.")
        return False, 0

    if cmd == "/status":
        srv = state.cfg.server.server_id if state.cfg.server else "local"
        model_name = state.model_override or state.cfg.model.model
        # W045-09: one worker snapshot per line; live counters of the running session are added
        # on top of already accounted reports (replacement, not double counting).
        steps, tokens_in, tokens_out = state.last_steps, state.last_tokens_in, state.last_tokens_out
        if state.worker is not None:
            st = state.worker.status()
            if st.session_id and st.state != "idle":
                live_steps, live_in, live_out = state.live.get(st.session_id)
                prev = state.session_totals.get(st.session_id, (0.0, 0, 0, 0))
                steps += max(0, live_steps - prev[1])
                tokens_in += max(0, live_in - prev[2])
                tokens_out += max(0, live_out - prev[3])
            worker_part = (
                f" | worker: {st.state} | worker_session: {st.session_id or 'нет'}"
                f" | elapsed: {st.elapsed_s:.1f}s | queue: {st.queue_len}/{st.queue_limit}"
            )
            if st.last_error:
                worker_part += f" | last_error: {st.last_error}"
            elif st.last_summary:
                worker_part += f" | last_summary: {st.last_summary[:120]}"
        else:
            worker_part = " | worker: нет (--blocking-turn)"
        intake_part = f"intake: {state.intake_mode} | " if state.intake_mode != INTAKE_OFF else ""
        out_fn(
            f"сессия: {state.active_session_id or 'нет'} | модель: {model_name} | "
            f"режим: {state.approval_mode} | {intake_part}фаза: {state.phase} | ветка: {state.active_branch} | "
            f"цель: {'активна' if state.goal else 'нет'} | сервер: {srv} | "
            f"шагов: {steps} | расход: {state.last_usd:.4f} USD | "
            f"токены: in={tokens_in} out={tokens_out}"
            f"{worker_part}"
        )
        return False, 0

    if cmd == "/queue":
        if state.worker is None:
            out_fn("очередь недоступна в режиме --blocking-turn.")
            return False, 0
        rest_raw = line.split(maxsplit=1)[1].strip() if len(line.split(maxsplit=1)) > 1 else ""
        if not rest_raw:
            items = state.worker.list_queue()
            if not items:
                out_fn(f"очередь пуста (0/{state.worker.queue_limit}).")
            else:
                rows = [f"очередь ({len(items)}/{state.worker.queue_limit}):"]
                for pos, sid, preview in items:
                    rows.append(f"  {pos}. [{sid}] {sanitize_terminal_output(preview)}")
                out_fn("\n".join(rows))
            return False, 0
        if rest_raw.lower() == "clear":
            cleared = state.worker.clear_queue()
            out_fn(f"очередь очищена (удалено: {cleared}).")
            return False, 0
        rest = state.paste_buffer.expand(rest_raw).strip()
        err = validate_task_text(rest)
        if err is not None:
            out_fn(err)
            return False, 0
        sid = new_session_id()
        task = _apply_pending_plan(state, rest)
        _, msg = state.worker.enqueue(state.worker_task(sid, task, rest_raw))
        out_fn(msg)
        return False, 0

    if cmd == "/stop-worker":
        if state.worker is None:
            out_fn("воркер не запущен (режим --blocking-turn).")
            return False, 0
        clear_queue = "--clear" in args
        res = state.worker.stop(clear_queue=clear_queue)
        out_fn(res.message)
        return False, 0

    if cmd == "/mode":
        if not args:
            out_fn(f"режим подтверждения: {state.approval_mode}; фаза: {state.phase}. "
                   f"Доступно: {', '.join(sorted(SELECTABLE_CHAT_MODES | frozenset(MODE_PHASE_ALIASES)))}")
            return False, 0
        value = args[0].lower()
        if value in MODE_PHASE_ALIASES:
            state.phase = MODE_PHASE_ALIASES[value]
            out_fn(f"фаза сессии: {state.phase}")
            if state.phase == PHASE_PLAN:
                out_fn("plan: только чтение/поиск/web/ask_user/finish и единственная запись plan_write.")
            return False, 0
        if value not in SELECTABLE_CHAT_MODES:
            out_fn(f"укажите режим: {', '.join(sorted(SELECTABLE_CHAT_MODES | frozenset(MODE_PHASE_ALIASES)))}")
            return False, 0
        state.approval_mode = value
        out_fn(f"режим подтверждения: {state.approval_mode}")
        return False, 0

    if cmd == "/plan":
        state.phase = PHASE_PLAN
        out_fn("фаза plan: агент только читает и пишет план; реализация — после /build.")
        return False, 0

    if cmd == "/build":
        state.phase = PHASE_BUILD
        if state.pending_plan:
            out_fn(f"фаза build: следующая задача применит план {state.pending_plan.get('plan_path')}.")
        else:
            out_fn("фаза build: изменения разрешены.")
        return False, 0

    if cmd == "/goal":
        if not args or args[0] in ("status",):
            if state.goal is None:
                out_fn("цель не задана: /goal <objective> --check contains:<текст>")
            else:
                checks = "; ".join(check.raw for check in state.goal.checks)
                out_fn(f"цель: {state.goal.objective}\nпроверки: {checks}")
            return False, 0
        if args[0].lower() in ("off", "clear", "none"):
            state.goal = None
            out_fn("цель снята.")
            return False, 0
        objective, check_values = _split_goal_args(args)
        try:
            checks = parse_checks(check_values)
        except GoalError as exc:
            out_fn(f"ошибка цели: {exc}")
            return False, 0
        if not objective or not checks:
            out_fn("нужны objective и хотя бы одна --check (contains:/regex:/absent:/exit:).")
            return False, 0
        state.goal = GoalSpec(objective=objective, checks=checks, source="owner")
        out_fn(f"цель активна: {objective}\nпроверки: {'; '.join(c.raw for c in checks)}")
        return False, 0

    if cmd == "/goal-draft":
        objective, check_values = _split_goal_args(args)
        try:
            checks = parse_checks(check_values)
        except GoalError as exc:
            out_fn(f"ошибка черновика цели: {exc}")
            return False, 0
        if not objective or not checks:
            out_fn("нужны objective и хотя бы одна --check: /goal-draft <objective> --check contains:<текст>")
            return False, 0
        draft = GoalDraft()
        try:
            card = draft.draft(objective, check_values)
        except GoalError as exc:
            out_fn(f"ошибка черновика цели: {exc}")
            return False, 0
        out_fn(f"карточка цели [{card.idea_id}]: {card.title}\n"
               f"проверки: {'; '.join(card.checks)}\nриски: {'; '.join(card.risks)}\n"
               "черновик только для чтения; запуск — после явного выбора владельца.")
        answer = "n"
        if input_fn is not None:
            try:
                answer = input_fn("выбрать эту карточку цели и запустить? [y/N] ").strip().lower()
            except EOFError:
                answer = "n"
        if answer not in ("y", "yes", "д", "да"):
            out_fn("карточка не выбрана: цель не запущена (owner-gate).")
            return False, 0
        try:
            draft.select(card.idea_id)
            state.goal = draft.to_goal()
        except (IdeaSelectionRequiredError, GoalError) as exc:
            out_fn(f"ошибка owner-gate: {exc}")
            return False, 0
        out_fn(f"цель активирована из карточки: {state.goal.objective}")
        return False, 0

    if cmd == "/agents":
        sid = args[0] if args else state.active_session_id
        if not sid:
            out_fn("нет активной сессии; укажите /agents <session_id>.")
            return False, 0
        try:
            records = read_session_records(Path(state.cfg.session.dir), sid)
            out_fn(format_agent_tree(records))
        except SessionError as exc:
            out_fn(f"ошибка сессии: {exc}")
        return False, 0

    if cmd == "/steer":
        if state.worker is not None:
            rest = line.split(maxsplit=1)[1].strip() if len(line.split(maxsplit=1)) > 1 else ""
            rest = state.paste_buffer.expand(rest).strip()
            _, msg = state.worker.steer(rest)
            out_fn(sanitize_terminal_output(msg))
            return False, 0
        if len(args) < 2:
            out_fn("использование: /steer <agent_id> <текст директивы>")
            return False, 0
        agent_id = args[0]
        steer_text = " ".join(args[1:])
        sid = state.active_session_id or "active"
        try:
            res = state.client.steer_agent(sid, agent_id, steer_text)
        except (RuntimeError, OSError) as exc:
            out_fn(f"ошибка /steer: {redact(str(exc))}")
            return False, 0
        out_fn(f"steer отправлен агенту {res['agent']}: {res['text']}")
        return False, 0

    if cmd == "/checks" or (cmd == "/preset" and args and args[0] in ALLOWED_PRESETS):
        # W046-03 (Q3): пресеты проверок живут в /checks; `/preset <проверка>` — одну версию с предупреждением.
        if cmd == "/preset":
            print(PRESET_CHECKS_DEPRECATION, file=sys.stderr)
        if not args or args[0] not in ALLOWED_PRESETS:
            out_fn(f"доступные пресеты проверок: {', '.join(sorted(ALLOWED_PRESETS))}")
            return False, 0
        srv = state.cfg.server.server_id if state.cfg.server else "local"
        try:
            res = state.client.run_check_preset(srv, args[0])
        except (RuntimeError, OSError) as exc:
            out_fn(f"ошибка {cmd}: {redact(str(exc))}")
            return False, 0
        out_fn(f"пресет {res['preset']} на сервере {res['server_id']}: {res['status']}")
        return False, 0

    if cmd == "/preset":
        _session_preset_command(state, args, out_fn)
        return False, 0

    if cmd == "/sync":
        if state.cfg.server is None:
            out_fn("профиль [server] не задан в конфигурации.")
            return False, 0
        staging_id = args[0] if args else "chat-preview"
        try:
            from harness_remote.sync_preview import offline_upload_preview

            prev = offline_upload_preview(
                state.cfg,
                owner_id=state.cfg.server.owner_id,
                staging_id=staging_id,
            )
            out_fn(
                f"sync preview ({staging_id}): файлов={len(prev.files)}, "
                f"исключено={prev.excluded_count}, назначение={prev.destination}"
            )
        except ModuleNotFoundError:
            out_fn("команда /sync требует пакета sqwidix-remote (pip install 'sqwidix[remote]').")
        except Exception as exc:  # noqa: BLE001
            out_fn(f"ошибка preview: {exc}")
        return False, 0

    if cmd == "/memory":
        from ..memory_runtime import MemoryRuntime
        from ..memory_inbox import handle_memory_inbox_command

        operation = args[0] if args else ""
        enabled = state.memory_inbox_enabled
        if operation == "inbox" and args[1:] in (["on"], ["off"]):
            state.memory_inbox_enabled = args[1] == "on"
            out_fn(f"Memory inbox: {args[1]}")
            return False, 0
        if operation == "inbox" and not enabled:
            out_fn("Memory inbox выключен. Включить: /memory inbox on")
            return False, 0
        if operation not in {"inbox", "import", "export", "search"}:
            out_fn("/memory inbox|import|export|search <query>")
            return False, 0
        memory = None
        try:
            memory = MemoryRuntime.from_config(
                state.cfg, session_dir=Path(state.cfg.session.dir) / (state.active_session_id or "chat"),
            )
            mirror = memory.mirror(Path(state.cfg.workspace.root).resolve() / "MEMORY.md")
            if operation == "inbox":
                memory.inbox.enabled = enabled
                out_fn(sanitize_terminal_output(handle_memory_inbox_command(memory.inbox, " ".join(args[1:]))))
            elif operation == "export":
                mirror.export()
                out_fn("MEMORY.md экспортирован.")
            elif operation == "import":
                result = mirror.import_additive()
                out_fn(f"MEMORY.md: добавлено {result.added}, пропущено {result.skipped}.")
            elif len(args) > 1:
                for item in memory.search.search(" ".join(args[1:])):
                    out_fn(sanitize_terminal_output(str(item)))
        except (OSError, ValueError) as exc:
            out_fn(sanitize_terminal_output(f"Ошибка памяти: {exc}"))
        finally:
            if memory is not None:
                memory.close()
        return False, 0

    if cmd == "/resume":
        if len(args) == 2 and args[0] == "save":
            from ..rewind import SessionRewind

            sid = state.active_session_id
            if not sid or not SESSION_ID.fullmatch(sid):
                out_fn("Нет активной сессии.")
            elif state.worker is not None and state.worker.state != "idle":
                out_fn("worker_busy: дождитесь завершения воркера.")
            else:
                try:
                    SessionRewind(Path(state.cfg.session.dir) / sid,
                                  Path(state.cfg.workspace.root)).save_bookmark(args[1])
                    out_fn(sanitize_terminal_output(f"Закладка сохранена: {args[1]}"))
                except (OSError, ValueError, SessionError, ToolError) as exc:
                    out_fn(sanitize_terminal_output(f"Ошибка закладки: {exc}"))
            return False, 0
        if state.worker is not None and state.worker.state != "idle":
            out_fn("worker_busy: дождитесь завершения воркера или используйте /stop-worker")
            return False, 0
        if not args:
            out_fn("использование: /resume <session_id>")
            return False, 0
        sid = args[0]
        history = None
        deferred_history: dict[str, Any] = {}
        try:
            session_dir = validate_session_path(Path(state.cfg.session.dir), sid)
        except SessionError as exc:
            out_fn(f"ошибка сессии: {exc}")
            return False, 0
        simple_resume = state.cfg.cycle.profile == "simple" and (session_dir / "checkpoint.json").is_file()
        try:
            # Keep the current session and its undo stack together until resume succeeds.
            if simple_resume:
                deps = _simple_resume_deps(state, session_dir, deferred_history, out_fn)
            else:
                deps = replace(state, cycle_history=None).turn_deps()
            report = resume_task(state.effective_cfg(), deps, sid)
            history = deferred_history.get("history")
            state.active_session_id, state.cycle_history = sid, history
            state.account_report(report)
            state.last_report = report
            safe_summary = render_chat_output(str(report.summary), kind="reply")
            out_fn(
                f"возобновлено ({sid}): {safe_summary} [шагов={report.steps}, usd={report.usd:.4f}, "
                f"токены in={report.tokens_in} out={report.tokens_out}]"
                f"{'  [partial]' if report.partial else ''}"
            )
        except KeyboardInterrupt:
            out_fn(f"\nвозобновление {sid} прервано.")
        except SessionError as exc:
            out_fn(f"ошибка сессии: {exc}")
        return False, 0

    out_fn(f"неизвестная команда {cmd!r}; введите /help.")
    return False, 0


# ---- server-mode chat over the owner API (contract v1): independent input and event stream; EOF/Ctrl-C never cancel ----

POLL_SECONDS = 1.0  # journal polling period of the server chat watcher (tests lower it)

HELP = (
    "Серверный чат. Строка без / — новая задача (если ход не идёт) или указание корню (если идёт).\n"
    "  /status                 — логическое и физическое состояние, вопрос агента\n"
    "  /agents                 — дерево задач (root, root.N -> Task UUID)\n"
    "  /steer <agent> <текст>  — указание агенту: root, root.N или Task UUID\n"
    "  /resume <task-uuid>     — присоединиться к задаче (курсор события сохранён)\n"
    "  /answer <номер|текст>   — ответ агенту или intake; несколько ответов: 1) …; 2) …\n"
    "  /project <поручение>    — явно выбрать autonomous-project (обычно выбирается автоматически)\n"
    "  /approve /reject        — принять или отклонить подготовленный запуск\n"
    "  /retry [command-uuid]   — повторить создание по той же ревизии, без новой загрузки\n"
    "  /pause [причина] /unpause — пауза и снятие паузы корня\n"
    "  /cancel [tree]          — ЯВНАЯ отмена серверной задачи (закрытие чата её не отменяет)\n"
    "  /diff                   — сводка последнего результата (harness sync diff для подробностей)\n"
    "  /new                    — отвязаться от задачи, сбросить черновик и начать новый чат (следующая строка начнёт новую)\n"
    "  /mode <ultra|careful|smart|always|never> /help /quit"
)


def _is_owner_client_error(exc: BaseException) -> bool:
    mod = sys.modules.get("harness_remote.owner_client")
    return mod is not None and isinstance(exc, mod.OwnerClientError)


def _format_server_error(exc: BaseException) -> str:
    return describe(exc) if _is_owner_client_error(exc) else f"{type(exc).__name__}: {redact(str(exc))[:200]}"


class ServerChat:
    """Input and the event stream are independent: a watcher thread prints journal events while the main thread reads."""

    def __init__(self, cfg: Config, client: Any, out: Callable[[str], None], *, key_resolver: Any, known_hosts_lines: Any,
                 runner: Any, approval_mode: str = "smart", poll: float = 1.0, sleep: Callable[[float], None] = time.sleep) -> None:
        self.cfg, self.client, self.key_resolver, self.known_hosts_lines, self.runner = cfg, client, key_resolver, known_hosts_lines, runner
        self.store, self.mode, self.poll, self._sleep = StateStore(cfg), approval_mode, poll, sleep
        self._lock = threading.Lock()
        self._out = out
        self.task_id: str | None = None
        self.logical = self.physical = ""
        self.question: dict[str, Any] | None = None
        self.last_diff: dict[str, Any] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._starting = False
        self._draft: ProjectIntake | None = None
        self._approval_goal: str | None = None
        self._chat_session: str | None = None
        self._retry_id: str | None = None
        self._lifecycle_lock = threading.RLock()

    def say(self, text: str) -> None:
        with self._lock:
            self._out(text)

    # -- watcher ----------------------------------------------------------------------------------------------------
    def attach(self, task_id: str) -> None:
        with self._lifecycle_lock:
            self.detach()
            self.task_id, self._stop = task_id, threading.Event()
            self.logical = self.physical = ""
            self.question = None
            self._thread = threading.Thread(target=self._watch, args=(task_id, self._stop), daemon=True, name="harness-events")
            self._thread.start()

    def detach(self) -> None:
        """Stop WATCHING only. The server run is never touched here (close/EOF/Ctrl-C are not cancel)."""
        with self._lifecycle_lock:
            self._stop.set()
            thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread() and thread.ident is not None:
            thread.join(timeout=5)

    def busy(self) -> bool:
        return self._starting or (self.task_id is not None and self.logical not in TERMINAL)

    def _emit(self, obj: Mapping[str, Any]) -> None:
        if obj.get("type") in ("item.started",) and (obj.get("item") or {}).get("type") == "command_execution":
            return
        self.say(sanitize_terminal_output(human_line(obj)))

    def _watch(self, task_id: str, stop: threading.Event) -> None:
        retired = False
        disconnected = False
        while not stop.is_set():
            try:
                res = follow(self.client, task_id, self._emit, self.store, stop=stop, poll=self.poll, sleep=self._sleep,
                             until_terminal=False)
                if disconnected:
                    disconnected = False
                    self.say("связь с сервером восстановлена")
                self.logical, self.physical = res.logical, res.physical
                if res.run_ids and res.logical in TERMINAL and res.physical in QUIET and not retired:
                    retired = True
                    self._finish_notice(task_id, res)
                if res.logical not in TERMINAL:
                    self._check_question(task_id)
            except Exception as exc:  # noqa: BLE001 — the watcher must never take the input loop down
                if _is_owner_client_error(exc):
                    if not disconnected:
                        disconnected = True
                        self.say(f"связь потеряна ({describe(exc)}); задача на сервере продолжается, ввод доступен, повтор через {self.poll:g} с")
                else:
                    self.say(f"наблюдение остановлено: {type(exc).__name__}: {redact(str(exc))[:200]}")
                    return
            stop.wait(self.poll)

    def _finish_notice(self, task_id: str, res: FollowResult) -> None:
        try:
            summary = self.client.task_result(task_id) or {}
            phase = ProgressPhase.CANCELLED if str(res.logical) in ("cancelled", "canceled") else ProgressPhase.COMPLETED
            line = render_progress_line(
                phase,
                label=f"задача завершена ({res.logical}): {summary.get('summary', '')}",
                reason=str(summary.get("stop_reason") or res.logical) if phase is ProgressPhase.CANCELLED else "",
                session_id=task_id,
                links={"command": "/diff"} if res.run_ids else None,
            )
            self.say(line)
            state = self.store.load(task_id)
            rc, info = fetch_run_outputs(self.cfg, self.client, res.run_ids, key_resolver=self.key_resolver,
                                         known_hosts_lines=self.known_hosts_lines, runner=self.runner,
                                         base_hashes=state.get("base_hashes") or {},
                                         input_ref=state.get("workspace_revision") or "", sink=_LineSink(self.say))
            self.last_diff = info
            if info:
                self.say(f"результат: файлов={info['files']}, конфликтов={len(info.get('conflicts', []))}; /diff")
        except Exception as exc:  # noqa: BLE001
            self.say(f"результат не получен: {describe(exc) if _is_owner_client_error(exc) else type(exc).__name__}")

    def _check_question(self, task_id: str) -> None:
        q = self.client.task_question(task_id)
        if q is None:
            self.question = None
            return
        if self.question is None or self.question.get("question_id") != q.get("question_id"):
            self.question = q
            header = render_progress_line(
                ProgressPhase.QUESTION,
                label=f"вопрос агента [{self.mode}]: {q.get('question') or q.get('text')}",
                session_id=task_id,
                next_action="/answer <номер|текст>",
            )
            from . import render_question_block
            self.say(header + "\n" + render_question_block(q) + "\n  ответ: /answer <номер|текст>")

    # -- commands ---------------------------------------------------------------------------------------------------
    def new_turn(self, text: str, *, force_project: bool = False) -> None:
        if self._starting:
            self.say("задача ещё запускается")
            return
        if self._retry_id:
            self.say(f"есть сохранённый запуск; /retry {self._retry_id} или /new")
            return
        if self._approval_goal is not None:
            self.say("ожидаю /approve или /reject; для нового поручения — /new")
            return
        if self._draft:
            try:
                resolved = self._draft.resolve(text)
                resolved.goal(self.mode)  # validate before replacing the pending draft
                self._draft = resolved
                self._ready()
            except ValueError as exc:
                self.say(str(exc))
            return
        draft = ProjectIntake.choose(text, force=force_project)
        self._draft = draft
        if draft.questions:
            self.say("autonomous-project: нужны только эти уточнения (загрузки и задачи ещё нет):\n" +
                     "\n".join(f"{i}) {q}" for i, q in enumerate(draft.questions, 1)))
            return
        try:
            self._ready()
        except ValueError as exc:
            self._draft = None
            self.say(str(exc))

    def _ready(self) -> None:
        assert self._draft is not None
        goal = self._draft.goal(self.mode)
        if self._draft.requires_confirmation(self.mode):
            self._approval_goal = goal
            self.say(f"Подтвердите загрузку рабочей папки и запуск (режим {self.mode}):\n{goal}\n/approve или /reject")
            return
        self._start_new(goal)

    def _profile(self) -> dict[str, str]:
        server, owner = self.cfg.server, self.cfg.owner
        if server is None or owner is None:
            raise ValueError("для запуска нужен профиль [server] и [owner]")
        return {"node_id": server.require_node_id(), "owner_id": server.owner_id, "api_base": owner.api_base}

    def _start_new(self, goal: str) -> None:
        self._draft = None
        self._approval_goal = None
        self._launch(goal=goal)

    def _launch(self, *, goal: str = "", command_id: str | None = None) -> None:
        with self._lifecycle_lock:
            self._starting = True

        def go() -> None:
            try:
                profile = self._profile()
                cid = command_id or str(uuid.uuid4())
                if command_id:
                    record = self.store.load(cid)
                    if record.get("kind") != "chat-launch" or record.get("profile") != profile:
                        raise ValueError("сохранённый запуск для этого профиля не найден")
                else:
                    record = self._prepare_launch(cid, goal, profile)
                    if record is None:
                        return
                with self._lifecycle_lock:
                    self._retry_id = cid
                self._submit_launch(cid, record)
            except Exception as exc:  # noqa: BLE001
                self.say(f"ошибка запуска: {_format_server_error(exc)}")
                with self._lifecycle_lock:
                    retry_id = self._retry_id
                if retry_id:
                    self.say(f"сохранён тот же запуск: /retry {retry_id}")
            finally:
                with self._lifecycle_lock:
                    self._starting = False

        threading.Thread(target=go, daemon=True, name="harness-start").start()

    def _prepare_launch(self, cid: str, goal: str, profile: dict[str, str]) -> dict[str, Any] | None:
        from harness_remote.sync_transport import snapshot_source
        from ..upload_client import run_upload

        label = "run-" + cid.replace("-", "")[:24]
        owner_id = profile["owner_id"]
        snap = snapshot_source(self.cfg, owner_id=owner_id, staging_id=label)
        try:
            base_hashes = {e.path: e.sha256 for e in snap.entries}
            self.say(f"загрузка рабочей папки: файлов={snap.files_count}")
            out = run_upload(self.cfg, self.client, owner_id=owner_id, staging_label=label,
                             key_resolver=self.key_resolver, known_hosts_lines=self.known_hosts_lines or [],
                             runner=self.runner, snapshot=snap)
        finally:
            snap.cleanup()
        if not out.active or not out.workspace_revision:
            self.say(f"загрузка не активна (state={out.state}); задача не создана")
            return None
        if self._chat_session is None:
            self._chat_session = self.client.create_chat_session("sqwidix chat")
        record = dict(kind="chat-launch", profile=profile, goal=goal, chat_session_id=self._chat_session,
                      workspace_revision=out.workspace_revision, base_hashes=base_hashes)
        self.store.save(cid, record)  # durable payload before the first POST; no retry can resnapshot
        self.say(f"команда запуска: {cid}")
        return record

    def _submit_launch(self, cid: str, record: dict[str, Any]) -> None:
        chat, revision = record["chat_session_id"], record["workspace_revision"]
        created = self.client.create_task(cid, record["goal"], node_id=record["profile"]["node_id"],
                                          chat_session_id=chat, workspace_revision=revision)
        task_id = created["task_id"]
        self.store.update(task_id, command_id=cid, workspace_revision=revision, base_hashes=record["base_hashes"])
        self.store.update(cid, task_id=task_id)
        self._chat_session = chat
        replay = " (повтор: та же задача)" if created.get("replayed") else ""
        self.attach(task_id)
        self._retry_id = None
        self.say(f"задача {task_id} запущена на сервере{replay}")

    def _need_task(self) -> str | None:
        if self.task_id is None:
            self.say("нет активной задачи: введите задачу или /resume <task-uuid>")
        return self.task_id

    def _labels(self) -> dict[str, str]:
        tree = self.client.task_tree(self._need_task() or "")
        root = tree["tree"]
        mapping = {"root": root["task_id"]}
        for n, child in enumerate(root.get("children") or [], 1):
            mapping[f"root.{n}"] = child["task_id"]
        return mapping

    def command(self, line: str) -> tuple[bool, int]:
        parts = line.split(maxsplit=2)
        cmd, args = parts[0].lower(), parts[1:]
        try:
            return self._command(cmd, args, line)
        except ValueError as exc:
            self.say(f"ошибка {cmd}: {redact(str(exc))}")
        except Exception as exc:
            if _is_owner_client_error(exc):
                self.say(f"ошибка {cmd}: {describe(exc)}")
            else:
                raise
        return False, 0

    def _command(self, cmd: str, args: list[str], line: str) -> tuple[bool, int]:
        if cmd in ("/quit", "/exit"):
            return True, 0
        if cmd == "/help":
            self.say(HELP)
        elif cmd == "/mode":
            if args and args[0] in SELECTABLE_CHAT_MODES:
                if self._approval_goal is not None:
                    self.say("сначала /approve или /reject; режим подготовленного запуска не меняется")
                else:
                    self.mode = args[0]
            self.say(f"режим подтверждения: {self.mode}")
        elif cmd == "/project":
            text = line.partition(" ")[2].strip()
            if not text or self.busy() or self._draft or self._retry_id:
                self.say("/project <поручение> доступна только для нового хода; при необходимости /new")
            else:
                self.new_turn(text, force_project=True)
        elif cmd == "/approve":
            if self._approval_goal is not None:
                self._start_new(self._approval_goal)
            else:
                self.say("нет запуска на подтверждении")
        elif cmd == "/reject":
            if self._draft:
                self._draft = None
                self._approval_goal = None
                self.say("черновик отклонён; загрузки и задачи нет")
            else:
                self.say("нет черновика на рассмотрении")
        elif cmd == "/retry":
            if self.busy() or self._draft:
                self.say("/retry доступна только без активного хода или черновика")
            else:
                cid = str(uuid.UUID(args[0])) if args else self._retry_id
                if cid:
                    self._launch(command_id=cid)
                else:
                    self.say("укажите /retry <command-uuid>")
        elif cmd == "/new":
            if self._starting:
                self.say("задача ещё запускается")
                return False, 0
            self.detach()
            self.task_id = None
            self._draft, self._approval_goal = None, None
            self._chat_session, self._retry_id = None, None
            self.say("новая сессия: следующая строка начнёт новую серверную задачу (прежняя продолжается)")
        elif cmd == "/skills":
            from ..skills_marketplace import install_marketplace_skill, list_installed_skills, plan_marketplace_install, search_marketplace

            # S137-13: назначение печатается до записи. Серверный чат знает только global-кэш:
            # рабочая папка проекта живёт на сервере, локальный scope=project здесь неприменим.
            scope_tokens = [args[index] for index in (0, 2) if index < len(args)
                            and args[index] in ("project", "global")]
            if "project" in scope_tokens:
                self.say("scope=project доступен в локальном чате и CLI (harness skills install --scope project), "
                         "где есть рабочая папка проекта; в серверном чате — только global")
                return False, 0
            args = [token for token in args if token not in ("project", "global")]
            if not args or args[0] == "list":
                installed = list_installed_skills()
                self.say(
                    "установленные скиллы (scope=global): " + ", ".join(str(s.get("name", "?")) for s in installed)
                    if installed else "установленных скиллов нет. Используйте /skills <запрос> для поиска."
                )
            elif args[0] == "install" and len(args) >= 2:
                try:
                    for line in plan_marketplace_install(args[1]).lines():  # до записи: куда пишем
                        self.say(line)
                    res = install_marketplace_skill(args[1])
                    self.say(f"скилл установлен: {res.name} ({', '.join(res.targets)})")
                except Exception as exc:  # noqa: BLE001
                    self.say(f"ошибка установки скилла: {redact(str(exc))}")
            else:
                query = " ".join(args)
                try:
                    found = search_marketplace(query, limit=5)
                    self.say("\n".join(f"- {s.name}: {s.description}" for s in found) if found else f"по запросу {query!r} скиллы не найдены.")
                except Exception as exc:  # noqa: BLE001
                    self.say(f"ошибка поиска скиллов: {redact(str(exc))}")
        elif cmd == "/diff":
            if not self.last_diff:
                self.say("результата пока нет")
            else:
                d = self.last_diff
                self.say(f"run {d['run_id']}: staging={d['staging_id']} добавлено={d.get('added')} изменено={d.get('modified')} "
                         f"конфликты={d.get('conflicts')}\nподробно: harness sync diff --staging-id {d['staging_id']}")
        elif cmd == "/status":
            if self._draft:
                self.say("intake: " + ("ожидаю /approve или /reject" if self._approval_goal is not None else "ожидаю ответ владельца"))
                return False, 0
            if self._retry_id:
                self.say(f"команда запуска: {self._retry_id}; для повтора /retry")
            task = self._need_task()
            if task:
                control = self.client.task_control(task)
                self.logical, self.physical = control["logical"].get("state", ""), control["physical"].get("state", "")
                self.say(f"задача {task}: логически={self.logical} (rev {control['logical'].get('revision')}) "
                         f"физически={self.physical} режим={self.mode}"
                         + (f" | вопрос: {self.question.get('question')}" if self.question else ""))
        elif cmd == "/agents":
            if self._need_task():
                self.say("\n".join(f"{k} -> {v}" for k, v in self._labels().items()))
        elif cmd == "/steer":
            if len(args) < 2:
                self.say("использование: /steer <agent> <текст>")
                return False, 0
            task = self._need_task()
            if task:
                target = self._labels().get(args[0], args[0]) if args[0] != "root" else task
                text = line.split(maxsplit=2)[2]
                self.say(self.steer(target, text))
        elif cmd == "/resume":
            if self._starting or self._draft or self._retry_id:
                self.say("сначала завершите текущий запуск или сбросьте его через /new")
            elif not args:
                self.say("использование: /resume <task-uuid>")
            else:
                self.client.get_task(args[0])  # validates the id and ownership before attaching
                self.attach(str(uuid.UUID(args[0])))
                self.say(f"присоединён к задаче {self.task_id}; события продолжаются с сохранённого курсора")
        elif cmd == "/answer":
            text = line.partition(" ")[2].strip()
            if self._draft:
                self.new_turn(text)
            else:
                self.answer(text)
        elif cmd == "/pause":
            task = self._need_task()
            if task:
                snap = self.client.get_task(task)
                self.client.pause_task(task, str(uuid.uuid4()), str(snap["revision"]), line.partition(" ")[2].strip() or "owner pause")
                self.say("пауза запрошена")
        elif cmd == "/unpause":
            task = self._need_task()
            if task:
                snap = self.client.get_task(task)
                holds = [h for h in snap.get("holds") or [] if h.get("kind") == "owner"]
                if not holds:
                    self.say("нет паузы владельца")
                else:
                    self.client.resume_task(task, str(uuid.uuid4()), str(snap["revision"]), holds[0]["hold_id"])
                    self.say("продолжение запрошено")
        elif cmd == "/cancel":
            task = self._need_task()
            if task:
                snap = self.client.get_task(task)
                self.client.cancel_task(task, str(uuid.uuid4()), str(snap["revision"]), subtree=bool(args and args[0] == "tree"))
                self.say("отмена запрошена; физическая остановка — отдельно (/status)")
        else:
            self.say(f"неизвестная команда {cmd!r}; введите /help")
        return False, 0

    def steer(self, task: str, text: str) -> str:
        """Durable override id first, then POST: a lost response is repeated with the SAME id (no duplicate steer)."""
        override = str(uuid.uuid4())
        key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"steer:{task}:{override}"))
        self.store.update(key, task_id=task, override_id=override, text_sha256=hashlib.sha256(text.encode()).hexdigest())
        try:
            receipt = self.client.steer(task, text, override_id=override)
        except Exception as exc:
            if not _is_owner_client_error(exc) or not getattr(exc, "outcome_unknown", False):
                raise
            return (f"результат неизвестен ({describe(exc)}); проверьте /status или повторите ТЕМ ЖЕ override_id={override} "
                    f"через harness sessions steer --override-id")
        return f"указание принято сервером (override {receipt['override_id']}, pending={receipt['pending']}); применение подтвердит событие steer_applied"

    def answer(self, text: str) -> None:
        task = self._need_task()
        if not task:
            return
        q = self.question or self.client.task_question(task)
        if q is None:
            self.say("агент ничего не спрашивает")
            return
        snap = self.client.get_task(task)
        choice = None
        free = None
        if text.isdigit() and 1 <= int(text) <= len(q.get("choices") or []):
            choice = q["choices"][int(text) - 1]["choice_id"]
        else:
            free = text
        if choice is None and not free:
            self.say("укажите номер варианта или текст")
            return
        self.client.answer_task(task, str(uuid.uuid4()), str(snap["revision"]), q["question_id"], choice_id=choice, text=free)
        self.question = None
        self.say("ответ отправлен")


class _LineSink:
    """Adapter so `fetch_run_outputs` can report into the REPL output."""

    json_mode = False

    def __init__(self, say: Callable[[str], None]) -> None:
        self._say = say

    def event(self, obj: Mapping[str, Any]) -> None:
        if obj.get("type") == "item.completed" and (obj.get("item") or {}).get("type") == "file_change":
            item = obj["item"]
            self._say(f"файлы результата: {len(item.get('changes', []))}, статус={item.get('status')}")

    def diag(self, text: str) -> None:
        self._say(text)

    def final(self, text: str) -> None:
        pass


def run_server_repl(cfg: Config, client: Any, *, input_fn: Callable[[str], str] = input,
                    out_fn: Callable[[str], None] = print, approval_mode: str = "smart", key_resolver: Any = None,
                    known_hosts_lines: Any = None, runner: Any = None, attach_task: str | None = None,
                    poll: float | None = None) -> int:
    """Server chat loop. EOF / Ctrl-C-Ctrl-C leave the server run untouched (exit 0)."""
    import subprocess

    poll = POLL_SECONDS if poll is None else poll
    chat = ServerChat(cfg, client, out_fn, key_resolver=key_resolver, known_hosts_lines=known_hosts_lines,
                      runner=runner or subprocess.run, approval_mode=approval_mode, poll=poll)
    chat.say(f"sqwidix chat (сервер, mode={approval_mode}) — введите задачу или /help.")
    if attach_task:
        chat.attach(attach_task)
        chat.say(f"присоединён к задаче {attach_task}")
    interrupts = 0
    try:
        while True:
            try:
                line = input_fn("sqwidix> ").strip()
                interrupts = 0
                if not line:
                    continue
                if line.startswith("/"):
                    done, code = chat.command(line)
                    if done:
                        return code
                    continue
                if chat._starting:
                    chat.say("задача ещё запускается")
                elif chat.busy() and chat.task_id:
                    chat.say(chat.steer(chat.task_id, line))
                else:
                    chat.new_turn(line)
            except EOFError:
                chat.say("выход (серверная задача продолжается).")
                return 0
            except KeyboardInterrupt:
                interrupts += 1
                if interrupts >= 2:
                    chat.say("\nпрервано (серверная задача продолжается).")
                    return 0
                chat.say("\nход прерван в клиенте (серверная задача продолжается); Ctrl-C ещё раз — выход. Отмена — только /cancel.")
    finally:
        chat.detach()
