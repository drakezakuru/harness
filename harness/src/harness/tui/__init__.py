"""Terminal UI, formatters, control-plane client, and interactive chat REPL for `harness` CLI.

Built from reverse-engineering practices (Codex CLI, Claude CLI, ZCode):
- Compact step & JEV verdict badges (`allow`, `almost-no (2/3)`, `block`);
- Clickable file references `path/to/file.py:42`;
- Interactive REPL (`harness chat`) with slash commands:
  `/sync`, `/agents`, `/steer`, `/preset`, `/status`, `/resume`, `/clear`, `/mode`, `/model`, `/diff`, `/compact`, `/new`,
  `/help`, `/quit`, `/exit`;
- Control-plane client (`SwarmdeckClient` protocol + `HttpSwarmdeckClient`) for unified `backend/swarmdeck`
  operations (server status, worker lifecycle, check presets, staging cleanup, steering).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ..check_catalog import CHECK_PRESETS as ALLOWED_PRESETS
from ..config import Config, read_secret_file
from ..observability import agent_events, agent_summaries
from ..safety import APPROVAL_MODES, SELECTABLE_CHAT_MODES, redact

_FILE_REF_RE = re.compile(r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8})(?::(\d+))?")


def format_file_ref(path: str, line: int | None = None) -> str:
    """Format a workspace-relative path with optional 1-based line number (`path/to/file.py:42`)."""
    clean = path.strip().lstrip("./") or path.strip()
    if line is not None and line > 0:
        return f"{clean}:{line}"
    return clean


def format_jev_badge(record: Mapping[str, Any]) -> str:
    """Render compact JEV verdict badge from a session/JEV record."""
    note = str(record.get("note") or "")
    label = str(record.get("label") or "")
    streak = record.get("streak")
    if "блок" in note or label == "нет" or record.get("allowed") is False:
        return "[JEV: block]"
    if "почти-нет" in note or label == "почти-нет":
        s_val = streak if isinstance(streak, int) and streak > 0 else 1
        return f"[JEV: almost-no ({s_val}/3)]"
    if label == "да":
        return "[JEV: allow]"
    return "[JEV: ok]"


_DISPLAY_LABEL_LIMIT = 64
_UNKNOWN_RECORD_TEXT = "неизвестная запись (тип не поддерживается; содержимое не отображается)"
_ACTION_RECORD_KINDS: frozenset[str] = frozenset({
    "step",
    "repeated_action",
    "tool_timeout",
    "background_start",
    "floor_denied",
})
_ACTION_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,31}\Z")


def _safe_display_text(value: Any, *, limit: int = _DISPLAY_LABEL_LIMIT) -> str:
    """Redact secrets, scrub non-printable/control characters and bound display text."""
    if not isinstance(value, str):
        return ""
    scrubbed = "".join(ch if ch.isprintable() else " " for ch in value)
    return redact(scrubbed).strip()[:limit]


def _safe_display_token(value: Any, *, limit: int = _DISPLAY_LABEL_LIMIT) -> str:
    """Safe bounded label for one field, falling back to `unknown` instead of raw data."""
    return _safe_display_text(value, limit=limit) or "unknown"


def _safe_display_depth(value: Any) -> str:
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 1000:
        return str(value)
    return "unknown"


def format_step_line(record: Mapping[str, Any]) -> str:
    """Format a single `session.jsonl` record for terminal display."""
    kind = record.get("kind")
    agent = _safe_display_text(record.get("agent", "root"))
    prefix = f"[{agent}] " if agent and agent != "root" else ""
    if kind == "start":
        return f"{prefix}старт задачи: {redact(str(record.get('task', '')))}"
    if kind == "resume":
        return f"{prefix}возобновление с шага {record.get('from_step', 0)}"
    if kind == "agent_started":
        role_text = _safe_display_token(record.get("role"))
        depth_text = _safe_display_depth(record.get("depth"))
        return f"{prefix}агент запущен (role={role_text}, depth={depth_text}): {redact(str(record.get('goal', '')))}"
    if kind == "report":
        stop_text = _safe_display_token(record.get("stop_reason"))
        part = " [partial]" if record.get("partial") else ""
        return (
            f"{prefix}отчёт ({stop_text}){part}: "
            f"{redact(str(record.get('summary', '')))} "
            f"[шагов={record.get('steps', 0)}, usd={float(record.get('usd', 0.0)):.4f}]"
        )
    if kind == "protocol_error":
        return f"{prefix}шаг {record.get('step', '?')}  ошибка протокола: {redact(str(record.get('error', '')))}"
    if kind == "progress_heartbeat":
        usd_val = record.get("usd")
        usd_str = "usd=?" if usd_val is None else f"usd={float(usd_val):.4f}"
        phase = record.get("phase") or "run"
        model = f" ({record['model']})" if record.get("model") else ""
        return (
            f"{prefix}пульс шаг {record.get('step', '?')} · {phase}{model} · {usd_str} · "
            f"{redact(str(record.get('what', '')))}"
        )
    if kind == "breakage_report":
        deliv = "delivered" if record.get("delivered") else f"delivery_failed({record.get('reason', 'no_publisher')})"
        return (
            f"{prefix}поломка [{record.get('source', '?')}] {record.get('cause', '?')} ({deliv}): "
            f"{redact(str(record.get('detail', '')))}"
        )
    if kind == "note":
        # Allowlisted historical note kind: bounded and redacted, never raw record JSON.
        return f"{prefix}заметка: {redact(str(record.get('text', '')))[:300]}"
    action = record.get("action")
    action_kind = kind is None or (isinstance(kind, str) and kind in _ACTION_RECORD_KINDS)
    if action and action_kind and isinstance(action, str) and _ACTION_NAME_RE.fullmatch(action):
        badge = format_jev_badge(record)
        raw_step = record.get("step", "?")
        if isinstance(raw_step, int) and not isinstance(raw_step, bool) and 0 <= raw_step <= 1_000_000_000:
            step_text = str(raw_step)
        elif isinstance(raw_step, str) and raw_step.isdigit() and len(raw_step) <= 12:
            step_text = raw_step
        else:
            step_text = "?"
        note = redact(str(record.get("note", "ok")))[:300]
        return f"{prefix}шаг {step_text}  {action:<18} {note} {badge}"
    return f"{prefix}{_UNKNOWN_RECORD_TEXT}"


def format_progress_state(phase: str, *, wait_reason: str = "", cancel_reason: str = "", model: str = "") -> str:
    """Distinct single-line progress status for question, child_work, model_wait, cancelled, finished (P2-5)."""
    if phase == "question":
        return f"ожидание ответа владельца: {redact(wait_reason or 'требуется ввод')}"
    if phase == "child_work":
        return f"работа субагента: {redact(wait_reason or 'выполняется')}"
    if phase == "model_wait":
        m = f" ({model})" if model else ""
        return f"ожидание модели{m}: {redact(wait_reason or 'в очереди')}"
    if phase == "cancelled":
        return f"отменено: {redact(cancel_reason or 'по запросу')}"
    if phase == "finished":
        return f"завершено: {redact(wait_reason or 'готово')}"
    return f"фаза {phase}: {redact(wait_reason)}" if wait_reason else f"фаза {phase}"


def render_question_block(question: Mapping[str, Any], *, width: int = 88) -> str:
    """Render a question with option previews/notes side by side (S139-01).

    Accepts both the local `Question.to_public_dict()` shape (`options`) and the
    server DTO (`choices`). All text is treated as untrusted and redacted.
    """
    import textwrap

    width = max(40, int(width))
    lines: list[str] = []
    header = redact(str(question.get("header") or ""))
    text = redact(str(question.get("text") or question.get("question") or ""))
    prefix = f"[{header}] " if header else ""
    lines.append(textwrap.fill(prefix + text, width=width, subsequent_indent="  ") or "вопрос")

    batch = question.get("questions")
    if isinstance(batch, list) and batch:
        for index, item in enumerate(batch, 1):
            if not isinstance(item, Mapping):
                continue
            sub = {**item, "header": item.get("header", ""), "text": item.get("text", "")}
            rows = render_question_block(sub, width=max(30, width - 4)).splitlines()
            if not rows:
                continue
            lines.append(f"{index}) {rows[0]}")
            lines.extend(f"   {row}" for row in rows[1:])
    else:
        raw_options = question.get("options") or question.get("choices") or []
        options = [item for item in raw_options if isinstance(item, Mapping)]
        previews = [redact(str(item.get("preview") or "")) for item in options]
        if options and any(previews):
            cells: list[list[str]] = []
            for index, item in enumerate(options, 1):
                label = redact(str(item.get("label") or item.get("choice_id") or "?"))
                notes = redact(str(item.get("notes") or item.get("description") or ""))
                cell = [textwrap.fill(f"{index}) {label}", width=20)]
                if notes:
                    cell.extend(textwrap.wrap(f"заметка: {notes}", width=20))
                preview = redact(str(item.get("preview") or "")).strip()
                if preview:
                    cell.append("")
                    cell.extend(textwrap.wrap(preview, width=20) or [""])
                cells.append(cell)
            lines.extend(_side_by_side(cells, width))
        else:
            for index, item in enumerate(options, 1):
                label = redact(str(item.get("label") or item.get("choice_id") or "?"))
                notes = redact(str(item.get("notes") or item.get("description") or ""))
                suffix = f" — {notes}" if notes else ""
                lines.append(textwrap.fill(f"{index}) {label}{suffix}", width=width, subsequent_indent="   "))
        notes = redact(str(question.get("notes") or ""))
        if notes:
            lines.append(textwrap.fill(f"заметка владельца: {notes}", width=width))
        hints = []
        if question.get("multiple"):
            hints.append("можно выбрать несколько (номера через запятую)")
        if question.get("custom") is True:
            hints.append("допускается свой ответ")
        if question.get("background"):
            hints.append("фон: агент продолжит, ответ будет подхвачен позже")
        if hints:
            lines.append("· " + "; ".join(hints))
    return "\n".join(lines)


def _side_by_side(cells: list[list[str]], width: int, *, gap: int = 3) -> list[str]:
    """Join 2..4 option cells horizontally, wrapping was already applied to each cell."""
    count = max(1, len(cells))
    column = max(16, (width - gap * (count - 1)) // count)
    height = max(len(cell) for cell in cells)
    rows: list[str] = []
    for row in range(height):
        parts = []
        for cell in cells:
            value = cell[row] if row < len(cell) else ""
            parts.append(value[:column].ljust(column))
        rows.append((" " * gap).join(parts).rstrip())
    return rows


class ProgressDeduplicator:
    """Avoids flooding chat with identical consecutive wait lines while updating state."""

    def __init__(self) -> None:
        self._last: str | None = None

    def next_line(self, line: str) -> str | None:
        if line == self._last:
            return None
        self._last = line
        return line


def format_agent_tree(records: Iterable[Mapping[str, Any]]) -> str:
    """Render agent tree summary (`root`, `root.1`, ...) from session records."""
    summaries = agent_summaries(records)
    if not summaries:
        return "Субагентов пока нет."
    lines: list[str] = []
    for item in summaries:
        agent_id = item["agent"]
        depth = item["depth"] if isinstance(item["depth"], int) else agent_id.count(".")
        indent = "  " * depth
        role = item["role"] or "unknown"
        phase = item["phase"]
        steps = item["steps"]
        stop = f" ({item['stop_reason']})" if item.get("stop_reason") else ""
        goal = redact(str(item["goal"] or ""))[:60]
        lines.append(f"{indent}• {agent_id} [{role}] — {phase}{stop} · шагов: {steps}" + (f" · {goal}" if goal else ""))
    return "\n".join(lines)


class SwarmdeckClient(Protocol):
    """The existing control-plane interface, also implemented by injected adapters."""

    def server_status(self, server_id: str) -> dict[str, Any]: ...
    def worker_control(self, server_id: str, action: str) -> dict[str, Any]: ...
    def run_check_preset(self, server_id: str, preset: str) -> dict[str, Any]: ...
    def clean_staging(self, server_id: str, keep: int = 3) -> dict[str, Any]: ...
    def steer_agent(self, session_or_task_id: str, agent_id: str, text: str) -> dict[str, Any]: ...


def __getattr__(name: str) -> Any:
    if name == "HttpSwarmdeckClient":
        from harness_remote.owner_client import HttpSwarmdeckClient

        return HttpSwarmdeckClient
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class LocalOfflineSwarmdeckClient:
    """Deterministic local/offline control-plane adapter when no live HTTP server is injected."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.worker_state = "running"
        self.steers: list[dict[str, str]] = []

    def server_status(self, server_id: str) -> dict[str, Any]:
        usage = shutil.disk_usage(Path(self.cfg.workspace.root) if Path(self.cfg.workspace.root).exists() else Path("."))
        return {
            "server_id": server_id,
            "host": self.cfg.server.host if self.cfg.server else "localhost",
            "worker": self.worker_state,
            "cpu_load": 0.15,
            "ram_used_mb": 512,
            "ram_total_mb": 8192,
            "disk_free_gb": round(usage.free / (1024**3), 2),
        }

    def worker_control(self, server_id: str, action: str) -> dict[str, Any]:
        if action not in {"start", "stop", "restart"}:
            raise ValueError(f"неизвестное действие воркера: {action}")
        self.worker_state = "stopped" if action == "stop" else "running"
        return {"server_id": server_id, "action": action, "worker": self.worker_state, "ok": True}

    def run_check_preset(self, server_id: str, preset: str) -> dict[str, Any]:
        if preset not in ALLOWED_PRESETS:
            raise ValueError(f"недопустимый пресет проверки: {preset}")
        return {"server_id": server_id, "preset": preset, "status": "queued", "ok": True}

    def clean_staging(self, server_id: str, keep: int = 3) -> dict[str, Any]:
        root = Path(self.cfg.workspace.root)
        staging = root / ".harness-staging" / "downloads"
        removed = 0
        if staging.is_dir():
            dirs = sorted([d for d in staging.iterdir() if d.is_dir()], key=lambda p: p.stat().st_mtime, reverse=True)
            for old in dirs[max(keep, 0):]:
                shutil.rmtree(old, ignore_errors=True)
                removed += 1
        return {"server_id": server_id, "keep": keep, "removed": removed, "ok": True}

    def steer_agent(self, session_or_task_id: str, agent_id: str, text: str) -> dict[str, Any]:
        clean = redact(text)
        entry = {"session": session_or_task_id, "agent": agent_id, "text": clean}
        self.steers.append(entry)
        session_dir = Path(self.cfg.session.dir) / session_or_task_id
        if session_dir.is_dir():
            with open(session_dir / "steer.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return {"ok": True, **entry}


@dataclass
class DoctorCheck:
    """`status`: ok | fail | warn (stale/unverified/unknown are shown honestly and never counted as readiness)."""

    name: str
    ok: bool
    detail: str
    status: str | None = None
    exit_code: int | None = None  # process exit code a failed check maps to (None: generic partial = 1)

    @property
    def state(self) -> str:
        return self.status or ("ok" if self.ok else "fail")


@dataclass
class DoctorReport:
    checks: list[DoctorCheck] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Only `fail` makes the report not ok; `warn` (stale/unverified) is displayed but is not a failure."""
        return all(c.state != "fail" for c in self.checks)

    def format(self) -> str:
        lines = ["=== harness doctor ==="]
        for c in self.checks:
            mark = {"ok": "OK", "fail": "FAIL"}.get(c.state, c.state.upper())
            lines.append(f"[{mark}] {c.name}: {c.detail}")
        lines.append(f"итог: {'всё исправно' if self.ok else 'обнаружены проблемы'}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        """Stable machine form: `checks.<id>` = {status, detail}; ids are the check names (dot-separated)."""
        return {
            "schema": "harness.doctor.v1",
            "ok": self.ok,
            "checks": {c.name: {"status": c.state, "detail": redact(c.detail)} for c in self.checks},
        }

    def summary(self) -> str:
        """Only the non-ok lines and the verdict."""
        lines = [f"[{c.state.upper()}] {c.name}: {c.detail}" for c in self.checks if c.state != "ok"]
        lines.append(f"итог: {'всё исправно' if self.ok else 'обнаружены проблемы'}")
        return "\n".join(lines)


def run_doctor(
    cfg: Config,
    *,
    model_check: Callable[[], bool] | None = None,
    jev_check: Callable[[], bool] | None = None,
    key_resolver: Callable[[str], str | os.PathLike[str]] | None = None,
    known_hosts_lines: Sequence[str] | None = None,
    owner_client: Any | None = None,
    now: Callable[[], float] | None = None,
    metrics_max_age_s: float = 600.0,
) -> DoctorReport:
    """Inspect config, secret file permissions (0600), workspace/session boundaries, model, JEV, and server profile."""
    report = DoctorReport()

    # 1. Workspace & Session boundary check
    work = Path(os.path.abspath(cfg.workspace.root))
    sess = Path(os.path.abspath(cfg.session.dir))
    boundary_ok = work != sess and sess not in work.parents and work not in sess.parents
    report.checks.append(
        DoctorCheck(
            "workspace_boundary",
            boundary_ok,
            f"workspace={cfg.workspace.root}, session={cfg.session.dir}"
            if boundary_ok
            else "каталог сессий пересекается с рабочей папкой",
        )
    )

    # 2. Secret files (0600)
    for label_name, key_file in (("model.key_file", cfg.model.key_file), ("notify.key_file", cfg.notify.key_file if cfg.notify else None)):
        if not key_file:
            report.checks.append(DoctorCheck(label_name, True, "не задан (опционально)"))
            continue
        try:
            read_secret_file(key_file)
            report.checks.append(DoctorCheck(label_name, True, "файл существует, права 0600"))
        except Exception as exc:  # noqa: BLE001
            report.checks.append(DoctorCheck(label_name, False, str(exc)))

    # 3. Binary dependencies (rsync / ssh)
    for binary in ("rsync", "ssh"):
        found = shutil.which(binary) is not None
        if found:
            report.checks.append(DoctorCheck(f"bin.{binary}", True, "найден в PATH"))
        elif cfg.server is None:
            report.checks.append(DoctorCheck(f"bin.{binary}", True, f"{binary} не найден (опционально для локального режима)", status="warn"))
        else:
            report.checks.append(DoctorCheck(f"bin.{binary}", False, f"{binary} не найден"))

    # 4. Model availability
    if model_check is not None:
        m_ok = bool(model_check())
        report.checks.append(DoctorCheck("model", m_ok, f"{cfg.model.model} ({'доступна' if m_ok else 'недоступна'})"))

    # 5. JEV bridge availability
    if jev_check is not None:
        j_ok = bool(jev_check())
        report.checks.append(DoctorCheck("jev", j_ok, f"{cfg.jev.url} ({'доступен' if j_ok else 'недоступен'})"))

    # 6. Server profile & pinned fingerprint
    if cfg.server is not None:
        report.checks.append(
            DoctorCheck(
                "server.profile",
                True,
                f"{cfg.server.rsync_address}:{cfg.server.workspace} ({cfg.server.fingerprint})",
            )
        )
        try:
            from harness_remote.sync_transport import TransportError, select_pinned_known_hosts, verify_ssh_key_file
        except ModuleNotFoundError:
            report.checks.append(DoctorCheck(
                "server.remote_plugin", False,
                "профиль [server] требует пакета sqwidix-remote (pip install 'sqwidix[remote]')",
            ))
        else:
            if key_resolver is not None:
                try:
                    verify_ssh_key_file(key_resolver(cfg.server.key_ref))
                    report.checks.append(DoctorCheck("server.ssh_key", True, "локальный SSH-ключ проверен (0600)"))
                except TransportError as exc:
                    report.checks.append(DoctorCheck("server.ssh_key", False, str(exc)))
            if known_hosts_lines is not None:
                try:
                    select_pinned_known_hosts(known_hosts_lines, cfg.server.fingerprint)
                    report.checks.append(DoctorCheck("server.known_hosts", True, "отпечаток сервера подтверждён в known_hosts"))
                except TransportError as exc:
                    report.checks.append(DoctorCheck("server.known_hosts", False, str(exc)))

    if owner_client is not None:
        _server_checks(report, cfg, owner_client, now=now, metrics_max_age_s=metrics_max_age_s)
    return report


def _operations_checks(report: DoctorReport, client: Any, node_id: str) -> None:
    """Server-measured sources kept apart: the observed worker service state (`unavailable` is NOT `stopped`) and the
    check/cleanup capabilities. Each line carries the server's own `observed_at`/`measured_at`, never the client's clock."""
    from harness_remote.owner_client import OwnerClientError, UnsupportedOwnerOperation

    probe = getattr(client, "node_operations", None)
    if probe is None:
        return
    try:
        data = probe(node_id)
    except OwnerClientError as exc:
        if exc.status == 404:
            report.checks.append(DoctorCheck("server.worker", True, "сервер не предоставляет операции узла (unsupported)", status="warn"))
            return
        code = getattr(exc, "code", type(exc).__name__)
        report.checks.append(DoctorCheck("server.worker", False, f"{code}" + (f" (HTTP {exc.status})" if exc.status else "")))
        return
    except UnsupportedOwnerOperation:
        report.checks.append(DoctorCheck("server.worker", True, "сервер не предоставляет операции узла (unsupported)", status="warn"))
        return
    worker, measured = data["worker"], data["measured_at"]
    if worker.get("supported") is not True:
        report.checks.append(DoctorCheck(
            "server.worker", True, f"управление службой не поддержано сервером; состояние неизвестно (unavailable) | measured_at={measured}",
            status="warn"))
    elif worker.get("state") == "active":
        report.checks.append(DoctorCheck("server.worker", True, f"служба active | observed_at={worker.get('observed_at')} measured_at={measured}"))
    elif worker.get("state") == "unavailable":
        report.checks.append(DoctorCheck(
            "server.worker", True, f"состояние службы не наблюдаемо (unavailable, это не stopped) | measured_at={measured}", status="warn"))
    else:
        report.checks.append(DoctorCheck(
            "server.worker", False, f"служба {worker.get('state')} | observed_at={worker.get('observed_at')} measured_at={measured}"))
    for name, key in (("server.checks", "checks"), ("server.cleanup", "cleanup")):
        cap = data[key]
        report.checks.append(DoctorCheck(
            name, True, ("доступно" if cap.get("supported") else f"недоступно ({cap.get('reason')})") + f" | measured_at={measured}",
            status=None if cap.get("supported") else "warn"))


def _server_checks(report: DoctorReport, cfg: Config, client: Any, *, now: Callable[[], float] | None,
                   metrics_max_age_s: float) -> None:
    """Server-side observations, kept apart from the local ones: owner session, node profile, latest node metrics.

    Latest node metrics are a resource observation (age shown, stale -> warn); they are NOT evidence that the model
    or JEV works, so those two stay `unverified` until the server exposes real readiness evidence."""
    import time
    from datetime import datetime

    from harness_remote.owner_client import OwnerClientError

    def failed(name: str, exc: Exception, *, classified: bool = False) -> None:
        from ..client_session import classify

        code = getattr(exc, "code", type(exc).__name__)
        status = getattr(exc, "status", None)
        report.checks.append(DoctorCheck(name, False, f"{code}" + (f" (HTTP {status})" if status else ""),
                                         exit_code=classify(exc)[0] if classified else None))

    try:
        session = client.session()
        report.checks.append(DoctorCheck("server.auth", True, f"сессия владельца активна до {session.get('expires_at')}"))
    except OwnerClientError as exc:
        failed("server.auth", exc, classified=True)
        return
    try:
        node_id = cfg.server.require_node_id() if cfg.server is not None else None
    except Exception:  # noqa: BLE001 — ProfileError: a label without a UUID mapping
        node_id = None
    if node_id is None:
        report.checks.append(DoctorCheck("server.node", False, "[server].node_id (UUID узла) не задан"))
        return
    try:
        node = client.server_status(node_id)
        fp_ok = cfg.server is not None and node.get("fingerprint") in (None, cfg.server.fingerprint)
        usable = node.get("enabled") is True and node.get("approval_state") == "active"
        detail = (f"enabled={node.get('enabled')} approval={node.get('approval_state')} "
                  f"fingerprint={'совпадает' if node.get('fingerprint') else 'не закреплён'}")
        report.checks.append(DoctorCheck("server.node", bool(fp_ok and usable), detail if fp_ok else "отпечаток узла не совпадает с профилем"))
    except OwnerClientError as exc:
        failed("server.node", exc)
    try:
        metrics = client.latest_metrics(node_id)
    except OwnerClientError as exc:
        failed("server.metrics", exc)
    else:
        if metrics is None:
            report.checks.append(DoctorCheck("server.metrics", True, "метрик ещё нет (unverified)", status="warn"))
        else:
            age = None
            try:
                age = (now() if now else time.time()) - datetime.fromisoformat(str(metrics["at"])).timestamp()
            except (KeyError, ValueError, TypeError):
                pass
            if age is None:
                report.checks.append(DoctorCheck("server.metrics", True, "время метрик неизвестно (unverified)", status="warn"))
            elif age > metrics_max_age_s:
                report.checks.append(DoctorCheck("server.metrics", True, f"устарели: {int(age)} с назад (stale)", status="warn"))
            else:
                report.checks.append(DoctorCheck(
                    "server.metrics", True, f"свежие: {int(age)} с назад; это ресурсы узла, не готовность модели/JEV"))
    _operations_checks(report, client, node_id)
    report.checks.append(DoctorCheck("server.model", True, "нет серверного свидетельства готовности модели (unverified)", status="warn"))
    report.checks.append(DoctorCheck("server.jev", True, "нет серверного свидетельства готовности JEV (unverified)", status="warn"))
