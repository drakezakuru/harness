"""S133-11: structured finish summary cards and safe static HTML rendering."""

from __future__ import annotations

import difflib
import json
import math
import time
from collections.abc import Mapping, Sequence
from html import escape
from pathlib import Path
from typing import Any

from .safety import redact

CARD_VERSION = 1
SUMMARY_CARD_FILENAME = "summary-card.json"

MAX_SUMMARY_CHARS = 4000
MAX_LIST_ITEMS = 32
MAX_ITEM_CHARS = 500
MAX_TABLE_ROWS = 20
MAX_TABLE_COLS = 8
MAX_CELL_CHARS = 500
MAX_KPIS = 8
MAX_CARD_BYTES = 65536
MAX_SUGGESTIONS = 2
MAX_ACTION_BUTTONS = 6
CARD_IFRAME_SANDBOX = "allow-scripts"

VALID_STATUSES = frozenset({"finish", "partial", "stopped", "error"})
VALID_ACTION_STATUSES = frozenset({"blocked", "denied_by_user", "ran_failed", "unknown", "ok"})
_USER_DENIED_OUTCOMES = frozenset({"denied", "rejected", "deny", "reject", "denied_by_user", "user_denied"})
_USER_BLOCKERS = frozenset({"user", "user_denied", "approval_denied"})
_PROTECTED_KPI_LABELS = ("steps", "seconds", "usd")
_PROTECTED_KPI_SET = frozenset(_PROTECTED_KPI_LABELS)
_ERROR_STOP_REASONS = frozenset({
    "crash",
    "model_error",
    "protocol_errors",
    "invalid_role_result",
    "verification_failed",
    "invalid_limit",
    "error",
})

_SAFE_HTML_HEAD = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>Sqwidix Summary Card</title>
<style>
:root { color-scheme: light dark; font: 1rem/1.5 system-ui, sans-serif }
body { margin: 0; padding: 1rem }
section { margin: 1rem auto; max-width: 52rem; overflow-wrap: anywhere }
h2, p { margin: 0 0 .5rem }
p, li { white-space: pre-wrap }
dl { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(10rem, 100%), 1fr)); gap: .75rem; margin: 0 }
dt { font-size: .85rem; opacity: .75 }
dd { font-size: 1.4rem; font-weight: 650; font-variant-numeric: tabular-nums; margin: 0 0 .5rem }
table { width: 100%; border-collapse: collapse; table-layout: fixed }
th, td { vertical-align: top; padding: .55rem .4rem; border-top: 1px solid GrayText; text-align: start }
thead th { border-top: none; border-bottom: 1px solid GrayText }
ul { margin: 0; padding-inline-start: 1.4rem }
</style></head><body>"""


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _truncate_str(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    if limit <= 0:
        return "", True
    if limit == 1:
        return "…", True
    return text[: limit - 1] + "…", True


def _scalar_to_str(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    if type(value) is float and math.isfinite(value):
        return str(value)
    return None


def _clean_text(value: str) -> str:
    return redact(value).strip()


def _iter_source_items(source: Any) -> list[str]:
    if source is None:
        return []
    raw_items = source if isinstance(source, (list, tuple)) else (source,)
    out: list[str] = []
    for item in raw_items:
        text = _scalar_to_str(item)
        if text is None:
            continue
        cleaned = _clean_text(text)
        if cleaned:
            out.append(cleaned)
    return out


def _extract_list(
    sources: Sequence[Any],
    *,
    max_items: int = MAX_LIST_ITEMS,
    max_chars: int = MAX_ITEM_CHARS,
    dedup: bool = False,
) -> tuple[list[str], bool]:
    collected: list[str] = []
    for src in sources:
        collected.extend(_iter_source_items(src))
    if dedup:
        collected = list(dict.fromkeys(collected))
    truncated = False
    if len(collected) > max_items:
        collected = collected[:max_items]
        truncated = True
    result: list[str] = []
    for item in collected:
        clipped, was_clipped = _truncate_str(item, max_chars)
        if was_clipped:
            truncated = True
        result.append(clipped)
    return result, truncated


def _extract_table(raw_table: Any) -> tuple[dict[str, Any], bool]:
    if not isinstance(raw_table, Mapping):
        return {"columns": [], "rows": []}, False
    truncated = False
    columns: list[str] = []
    raw_cols = raw_table.get("columns")
    if isinstance(raw_cols, (list, tuple)):
        for col in raw_cols:
            text = _scalar_to_str(col)
            if text is None:
                continue
            cleaned = _clean_text(text)
            columns.append(cleaned)
        if len(columns) > MAX_TABLE_COLS:
            columns = columns[:MAX_TABLE_COLS]
            truncated = True
        clipped_cols: list[str] = []
        for col in columns:
            clipped, was_clipped = _truncate_str(col, MAX_CELL_CHARS)
            if was_clipped:
                truncated = True
            clipped_cols.append(clipped)
        columns = clipped_cols

    rows: list[list[str]] = []
    raw_rows = raw_table.get("rows")
    if isinstance(raw_rows, (list, tuple)):
        col_limit = len(columns) if columns else MAX_TABLE_COLS
        row_items = [r for r in raw_rows if isinstance(r, (list, tuple))]
        if len(row_items) > MAX_TABLE_ROWS:
            row_items = row_items[:MAX_TABLE_ROWS]
            truncated = True
        for row in row_items:
            row_cells = list(row)
            if len(row_cells) > col_limit:
                row_cells = row_cells[:col_limit]
                truncated = True
            cells: list[str] = []
            for cell in row_cells:
                text = _scalar_to_str(cell)
                cleaned = _clean_text(text) if text is not None else ""
                clipped, was_clipped = _truncate_str(cleaned, MAX_CELL_CHARS)
                if was_clipped:
                    truncated = True
                cells.append(clipped)
            if columns and len(cells) < len(columns):
                cells.extend([""] * (len(columns) - len(cells)))
            rows.append(cells)
    return {"columns": columns, "rows": rows}, truncated


def _extract_metrics(report: Any, seconds: float | int | None) -> dict[str, int | float]:
    raw_steps = _field(report, "steps", 0)
    steps = raw_steps if type(raw_steps) is int and raw_steps >= 0 else 0

    raw_sec = seconds if seconds is not None else _field(report, "seconds", _field(report, "elapsed_s", 0))
    if type(raw_sec) is int and raw_sec >= 0:
        sec_val: int | float = raw_sec
    elif type(raw_sec) is float and math.isfinite(raw_sec) and raw_sec >= 0:
        sec_val = round(raw_sec, 3)
    else:
        sec_val = 0

    raw_usd = _field(report, "usd", 0.0)
    if type(raw_usd) in (int, float) and math.isfinite(raw_usd) and raw_usd >= 0:
        usd_val = round(float(raw_usd), 6)
    else:
        usd_val = 0.0

    return {"steps": steps, "seconds": sec_val, "usd": usd_val}


def _extract_kpis(raw_report: Any, metrics: Mapping[str, int | float]) -> tuple[list[dict[str, Any]], bool]:
    kpis: list[dict[str, Any]] = [
        {"label": label, "value": metrics[label]}
        for label in _PROTECTED_KPI_LABELS
    ]
    seen_labels = set(_PROTECTED_KPI_SET)
    truncated = False

    if isinstance(raw_report, Mapping):
        raw_kpis = raw_report.get("kpis")
        if isinstance(raw_kpis, (list, tuple)):
            for item in raw_kpis:
                if not isinstance(item, Mapping):
                    continue
                raw_label = item.get("label")
                if not isinstance(raw_label, str):
                    continue
                label = _clean_text(raw_label)
                if not label:
                    continue
                label, lbl_clipped = _truncate_str(label, MAX_ITEM_CHARS)
                if lbl_clipped:
                    truncated = True
                if label.lower() in seen_labels:
                    continue

                raw_val = item.get("value")
                if type(raw_val) is bool or type(raw_val) is int:
                    val: Any = raw_val
                elif type(raw_val) is float:
                    if not math.isfinite(raw_val):
                        continue
                    val = raw_val
                elif isinstance(raw_val, str):
                    cleaned_val = _clean_text(raw_val)
                    val, val_clipped = _truncate_str(cleaned_val, MAX_ITEM_CHARS)
                    if val_clipped:
                        truncated = True
                else:
                    continue

                seen_labels.add(label.lower())
                kpis.append({"label": label, "value": val})

    if len(kpis) > MAX_KPIS:
        kpis = kpis[:MAX_KPIS]
        truncated = True
    return kpis, truncated


def classify_action_status(event: Mapping[str, Any]) -> str:
    """H08-S06-05: derive action status strictly from host event metadata.

    Valid statuses:
      - "blocked": blocked before execution by policy/sandbox/guard (`blocked_by` / `host_status`)
      - "denied_by_user": user rejected approval (`approval_outcome` / `host_status`)
      - "ran_failed": executed with non-zero exit code (`exit_code != 0` / `host_status`)
      - "unknown": no exit code or interrupted (`interrupted=True` or missing `exit_code`)
      - "ok": executed cleanly (`exit_code == 0` / `host_status`)

    NEVER reads untrusted output text (`output`, `stdout`, `stderr`, `text`, `result`,
    `message`, `note`, `summary`, `tool_output`, `mcp_output`, `subagent_output`) or
    `"BLOCKED:"` prefixes inside tool/MCP/subagent output.
    """
    if not isinstance(event, Mapping):
        return "unknown"

    host_meta = event.get("host_meta")
    meta: Mapping[str, Any] = host_meta if isinstance(host_meta, Mapping) else event

    def _host_val(key: str) -> Any:
        if key in meta:
            return meta.get(key)
        if meta is not event:
            return event.get(key)
        return None

    approval = _host_val("approval_outcome")
    if isinstance(approval, str) and approval.strip().lower() in _USER_DENIED_OUTCOMES:
        return "denied_by_user"

    blocked_by = _host_val("blocked_by")
    if isinstance(blocked_by, str) and blocked_by.strip():
        if blocked_by.strip().lower() in _USER_BLOCKERS:
            return "denied_by_user"
        return "blocked"

    host_status = _host_val("host_status")
    if isinstance(host_status, str):
        norm = host_status.strip().lower()
        if norm in VALID_ACTION_STATUSES:
            return norm

    if _host_val("interrupted") is True:
        return "unknown"

    exit_code = _host_val("exit_code")
    if type(exit_code) is int:
        return "ok" if exit_code == 0 else "ran_failed"

    return "unknown"


def summarize_action_receipts(
    events: Sequence[Mapping[str, Any]] | None,
    *,
    max_items: int = MAX_LIST_ITEMS,
) -> list[dict[str, Any]]:
    """Convert host action events into sanitized receipt rows using host metadata only (H08-S06-05)."""
    if not events:
        return []
    receipts: list[dict[str, Any]] = []
    for raw in events:
        if not isinstance(raw, Mapping):
            continue
        status = classify_action_status(raw)
        action_name = raw.get("action") or raw.get("tool") or "action"
        action_str = _truncate_str(_clean_text(str(action_name)), MAX_ITEM_CHARS)[0] or "action"
        item: dict[str, Any] = {
            "action": action_str,
            "status": status,
        }
        step = raw.get("step")
        if type(step) is int and step >= 0:
            item["step"] = step
        host_meta = raw.get("host_meta") if isinstance(raw.get("host_meta"), Mapping) else raw
        exit_code = host_meta.get("exit_code") if "exit_code" in host_meta else raw.get("exit_code")
        if type(exit_code) is int:
            item["exit_code"] = exit_code
        blocked_by = host_meta.get("blocked_by") if "blocked_by" in host_meta else raw.get("blocked_by")
        if isinstance(blocked_by, str) and blocked_by.strip():
            item["blocked_by"] = _truncate_str(_clean_text(blocked_by), MAX_ITEM_CHARS)[0]
        approval = host_meta.get("approval_outcome") if "approval_outcome" in host_meta else raw.get("approval_outcome")
        if isinstance(approval, str) and approval.strip():
            item["approval_outcome"] = _truncate_str(_clean_text(approval), MAX_ITEM_CHARS)[0]
        host_status = host_meta.get("host_status") if "host_status" in host_meta else raw.get("host_status")
        if isinstance(host_status, str) and host_status.strip().lower() in VALID_ACTION_STATUSES:
            item["host_status"] = host_status.strip().lower()
        receipts.append(item)
        if len(receipts) >= max_items:
            break
    return receipts


def _derive_status(outer: Mapping[str, Any], payload: Mapping[str, Any], report: Any) -> str:
    rep_reason = _field(report, "stop_reason", None)
    if isinstance(rep_reason, str) and rep_reason.strip():
        stop_reason = rep_reason.strip()
    else:
        param_reason = payload.get("stop_reason") or outer.get("stop_reason")
        stop_reason = param_reason.strip() if isinstance(param_reason, str) and param_reason.strip() else "finish"

    is_partial = (
        _field(report, "partial", False) is True
        or payload.get("partial", False) is True
        or outer.get("partial", False) is True
    )
    is_aborted = (
        _field(report, "aborted", False) is True
        or payload.get("aborted", False) is True
        or outer.get("aborted", False) is True
    )

    if stop_reason == "finish":
        return "partial" if (is_partial or is_aborted) else "finish"
    if stop_reason in _ERROR_STOP_REASONS or "error" in stop_reason or "crash" in stop_reason or "fail" in stop_reason:
        return "error"
    return "stopped"


def _copy_card(card: Mapping[str, Any]) -> dict[str, Any]:
    raw_table = card.get("table")
    table_cols = list(raw_table.get("columns", [])) if isinstance(raw_table, Mapping) and isinstance(raw_table.get("columns"), list) else []
    table_rows = (
        [list(r) for r in raw_table.get("rows", []) if isinstance(r, list)]
        if isinstance(raw_table, Mapping) and isinstance(raw_table.get("rows"), list)
        else []
    )
    raw_kpis = card.get("kpis")
    kpis = [dict(k) for k in raw_kpis if isinstance(k, Mapping)] if isinstance(raw_kpis, list) else []
    raw_metrics = card.get("metrics")
    metrics = dict(raw_metrics) if isinstance(raw_metrics, Mapping) else {"steps": 0, "seconds": 0, "usd": 0.0}
    out = {
        "version": card.get("version", CARD_VERSION),
        "session": str(card.get("session", "")),
        "status": str(card.get("status", "finish")),
        "summary": str(card.get("summary", "")),
        "changes": list(card.get("changes", [])) if isinstance(card.get("changes"), list) else [],
        "evidence": list(card.get("evidence", [])) if isinstance(card.get("evidence"), list) else [],
        "limitations": list(card.get("limitations", [])) if isinstance(card.get("limitations"), list) else [],
        "assumptions": list(card.get("assumptions", [])) if isinstance(card.get("assumptions"), list) else [],
        "kpis": kpis,
        "table": {"columns": table_cols, "rows": table_rows},
        "metrics": metrics,
        "generated_at": str(card.get("generated_at", "")),
        "truncated": bool(card.get("truncated", False)),
    }
    for key in ("diff", "not_checked"):
        if isinstance(card.get(key), list):
            out[key] = list(card[key])
    if "actions" in card and isinstance(card.get("actions"), list):
        out["actions"] = [dict(a) for a in card["actions"] if isinstance(a, Mapping)]
    if "suggestions" in card and isinstance(card.get("suggestions"), list):
        out["suggestions"] = [dict(s) for s in card["suggestions"] if isinstance(s, Mapping)]
    if "action_buttons" in card and isinstance(card.get("action_buttons"), list):
        out["action_buttons"] = [dict(b) for b in card["action_buttons"] if isinstance(b, Mapping)]
    return out


def _serialize_card(card: Mapping[str, Any]) -> str:
    return json.dumps(card, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _trim_string_to_budget(card: dict[str, Any], field: str, max_bytes: int = MAX_CARD_BYTES) -> None:
    text = str(card.get(field, ""))
    if not text:
        return
    lo, hi = 0, len(text)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate, _ = _truncate_str(text, mid)
        card[field] = candidate
        if len(_serialize_card(card).encode("utf-8")) <= max_bytes:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    card[field] = best


def _enforce_size_limit(card: Mapping[str, Any], max_bytes: int = MAX_CARD_BYTES) -> dict[str, Any]:
    out = _copy_card(card)
    if len(_serialize_card(out).encode("utf-8")) <= max_bytes:
        return out

    out["truncated"] = True
    if len(_serialize_card(out).encode("utf-8")) <= max_bytes:
        return out

    # 1. Trim table rows, then columns.
    rows = out["table"]["rows"]
    while rows and len(_serialize_card(out).encode("utf-8")) > max_bytes:
        rows.pop()
    if len(_serialize_card(out).encode("utf-8")) > max_bytes and out["table"]["columns"]:
        out["table"]["columns"] = []

    # 1b. Trim action receipts, suggestions, and action buttons if present.
    if isinstance(out.get("actions"), list):
        while out["actions"] and len(_serialize_card(out).encode("utf-8")) > max_bytes:
            out["actions"].pop()
    if isinstance(out.get("suggestions"), list):
        while out["suggestions"] and len(_serialize_card(out).encode("utf-8")) > max_bytes:
            out["suggestions"].pop()
    if isinstance(out.get("action_buttons"), list):
        while out["action_buttons"] and len(_serialize_card(out).encode("utf-8")) > max_bytes:
            out["action_buttons"].pop()

    # 2. Trim list sections from the largest/last entries.
    list_fields = ("evidence", "changes", "assumptions", "limitations", "diff", "not_checked")
    while len(_serialize_card(out).encode("utf-8")) > max_bytes:
        non_empty = [name for name in list_fields if out.get(name)]
        if not non_empty:
            break
        widest = max(non_empty, key=lambda name: sum(len(x.encode("utf-8")) for x in out[name]))
        out[widest].pop()

    # 3. Trim custom KPIs first, then remaining KPIs if still over budget.
    while len(out["kpis"]) > len(_PROTECTED_KPI_LABELS) and len(_serialize_card(out).encode("utf-8")) > max_bytes:
        out["kpis"].pop()
    while out["kpis"] and len(_serialize_card(out).encode("utf-8")) > max_bytes:
        out["kpis"].pop()

    # 4. Trim summary to fit UTF-8 byte budget.
    if len(_serialize_card(out).encode("utf-8")) > max_bytes:
        _trim_string_to_budget(out, "summary", max_bytes)

    # 5. Extreme fallback: trim session identifier if still over budget.
    if len(_serialize_card(out).encode("utf-8")) > max_bytes:
        _trim_string_to_budget(out, "session", max_bytes)

    return out


def build_suggestion_chips(
    raw_suggestions: Sequence[Mapping[str, Any]] | None,
    *,
    max_items: int = MAX_SUGGESTIONS,
) -> list[dict[str, Any]]:
    """H08-S02-08: sanitize 1-2 non-blocking next-action suggestion chips."""
    if not raw_suggestions:
        return []
    limit = max(0, min(int(max_items), MAX_SUGGESTIONS))
    if limit == 0:
        return []
    chips: list[dict[str, Any]] = []
    for raw in raw_suggestions:
        if not isinstance(raw, Mapping):
            continue
        raw_label = _scalar_to_str(raw.get("label"))
        raw_prompt = _scalar_to_str(raw.get("prompt"))
        if raw_label is None or raw_prompt is None:
            continue
        label = _truncate_str(_clean_text(raw_label), MAX_ITEM_CHARS)[0]
        prompt = _truncate_str(_clean_text(raw_prompt), MAX_ITEM_CHARS)[0]
        if not label or not prompt:
            continue
        raw_desc = _scalar_to_str(raw.get("description"))
        description = _truncate_str(_clean_text(raw_desc), MAX_ITEM_CHARS)[0] if raw_desc else ""
        chips.append({
            "label": label,
            "description": description,
            "prompt": prompt,
            "blocking": False,
        })
        if len(chips) >= limit:
            break
    return chips


def format_suggestion_hints(
    suggestions: Sequence[Mapping[str, Any]] | None,
) -> str:
    """H08-S02-08: format non-blocking next-action text hints for `sqwidix chat`."""
    chips = build_suggestion_chips(suggestions)
    if not chips:
        return ""
    lines = ["Next actions (optional):"]
    for idx, chip in enumerate(chips, start=1):
        desc = f" — {chip['description']}" if chip["description"] else ""
        lines.append(f"  {idx}. {chip['label']}{desc} [{chip['prompt']}]")
    return "\n".join(lines)


def build_card_action_buttons(
    raw_buttons: Sequence[Mapping[str, Any]] | None,
    *,
    max_items: int = MAX_ACTION_BUTTONS,
) -> list[dict[str, Any]]:
    """H08-S04-09: sanitize human-gesture-verified action buttons for summary cards."""
    if not raw_buttons:
        return []
    limit = max(0, min(int(max_items), MAX_ACTION_BUTTONS))
    if limit == 0:
        return []
    buttons: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_buttons, start=1):
        if not isinstance(raw, Mapping):
            continue
        raw_label = _scalar_to_str(raw.get("label"))
        raw_payload = _scalar_to_str(raw.get("payload"))
        if raw_label is None or raw_payload is None:
            continue
        label = _truncate_str(_clean_text(raw_label), MAX_ITEM_CHARS)[0]
        payload = _truncate_str(_clean_text(raw_payload), MAX_ITEM_CHARS)[0]
        if not label or not payload:
            continue
        raw_id = _scalar_to_str(raw.get("id"))
        btn_id = _truncate_str(_clean_text(raw_id), MAX_ITEM_CHARS)[0] if raw_id else f"action-{idx}"
        if not btn_id:
            btn_id = f"action-{idx}"
        buttons.append({
            "id": btn_id,
            "label": label,
            "payload": payload,
            "requires_human_gesture": True,
        })
        if len(buttons) >= limit:
            break
    return buttons


def _text_lines(raw: bytes | None) -> list[str] | None:
    if raw is None:
        return []
    try:
        return raw.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return None  # бинарный файл: строки не считаются


MAX_DELTA_LINES = 5000  # больше — тип изменения без подсчёта строк (карточка не должна тормозить finish)


def _line_delta(before: list[str], after: list[str]) -> tuple[int, int] | None:
    if len(before) > MAX_DELTA_LINES or len(after) > MAX_DELTA_LINES:
        return None
    added = removed = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        if tag in {"replace", "delete"}:
            removed += i2 - i1
        if tag in {"replace", "insert"}:
            added += j2 - j1
    return added, removed


def changes_from_write_journal(session_dir: Path, *, max_items: int = MAX_LIST_ITEMS) -> list[str]:
    """W045-06: `changes` из журнала записей сессии (`writes.jsonl` + `versions/`).

    Одна строка на путь: тип (`create`/`edit`/`delete`) и, если обе версии сохранены
    и текстовые, число добавленных/удалённых строк между первой и последней версией.
    Битый или отсутствующий журнал — пустой список (карточка не должна ронять finish).
    """
    from .port import ToolError
    from .write_journal import WriteJournal, read_version_blob

    try:
        records = WriteJournal(Path(session_dir)).records
    except (OSError, ToolError, ValueError):
        return []
    first: dict[str, Any] = {}
    last: dict[str, Any] = {}
    for record in records:
        if record.phase != "after":
            continue
        first.setdefault(record.rel_path, record)
        last[record.rel_path] = record
    out: list[str] = []
    for rel, start in first.items():
        end = last[rel]
        if start.before_sha256 is None and end.after_sha256 is not None:
            kind = "create"
        elif end.after_sha256 is None:
            kind = "delete"
        else:
            kind = "edit"
        delta = ""
        if start.versioned and end.versioned:
            try:
                before = read_version_blob(session_dir, start.before_sha256) if start.before_sha256 else None
                after = read_version_blob(session_dir, end.after_sha256) if end.after_sha256 else None
                old_lines, new_lines = _text_lines(before), _text_lines(after)
                counted = (_line_delta(old_lines, new_lines)
                           if old_lines is not None and new_lines is not None else None)
                if counted is not None:
                    delta = f" (+{counted[0]} -{counted[1]})"
            except (OSError, ToolError, ValueError):
                delta = ""
        text = _clean_text(f"{rel}: {kind}{delta}")
        if text:
            out.append(text)
        if len(out) >= max_items:
            break
    return out


def card_from_finish(
    params: Mapping[str, Any] | None,
    report: Any | None = None,
    session_id: str = "",
    *,
    seconds: float | int | None = None,
    generated_at: str | None = None,
    action_events: Sequence[Mapping[str, Any]] | None = None,
    suggestions: Sequence[Mapping[str, Any]] | None = None,
    action_buttons: Sequence[Mapping[str, Any]] | None = None,
    session_changes: Sequence[str] | None = None,
    session_evidence: Sequence[str] | None = None,
    session_checks: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a schema-v1 finish summary card from trusted Report metrics and redacted fields.

    W045-06: `session_changes`/`session_evidence` — факты сессии (журнал записей и
    успешные проверки после них); идут первыми, заявленное моделью — после, без дублей.
    """
    outer = params if isinstance(params, Mapping) else {}
    inner = outer.get("params")
    payload = inner if isinstance(inner, Mapping) and "summary" not in outer else outer

    raw_session = session_id or _field(report, "session", "")
    clean_session = _clean_text(str(raw_session)) if raw_session is not None else ""

    raw_summary = payload.get("summary")
    if not isinstance(raw_summary, str) or not raw_summary.strip():
        rep_summary = _field(report, "summary", "")
        raw_summary = rep_summary if isinstance(rep_summary, str) else ""
    summary, summary_truncated = _truncate_str(_clean_text(raw_summary), MAX_SUMMARY_CHARS)

    raw_report = payload.get("report")
    if raw_report is None or raw_report == "":
        raw_report = _field(report, "report", "")

    truncated = summary_truncated
    if isinstance(raw_report, Mapping):
        changes, t_chg = _extract_list([raw_report.get("changes")])
        evidence, t_evd = _extract_list([raw_report.get("evidence")])
        truncated = truncated or t_chg or t_evd
    elif isinstance(raw_report, str):
        changes = []
        evidence, t_evd = _extract_list([raw_report])
        truncated = truncated or t_evd
    else:
        changes = []
        evidence = []
    if session_changes:
        changes, t_chg = _extract_list([list(session_changes), changes], dedup=True)
        truncated = truncated or t_chg
    if session_evidence:
        evidence, t_evd = _extract_list([list(session_evidence), evidence], dedup=True)
        truncated = truncated or t_evd

    rep_limitations = _field(report, "limitations", "")
    has_explicit_lim = (
        "limitations" in payload
        or "limitations" in outer
        or (isinstance(raw_report, Mapping) and "limitations" in raw_report)
    )
    # loop.py defaults Report.limitations to the plain-string report when no limitations param was given;
    # avoid duplicating that plain-text evidence into limitations unless limitations was provided or differs.
    include_rep_lim = has_explicit_lim or not (isinstance(raw_report, str) and rep_limitations == raw_report)
    lim_sources: list[Any] = [
        payload.get("limitations"),
        outer.get("limitations") if outer is not payload else None,
        raw_report.get("limitations") if isinstance(raw_report, Mapping) else None,
        rep_limitations if include_rep_lim else None,
    ]
    limitations, t_lim = _extract_list(lim_sources, dedup=True)
    truncated = truncated or t_lim

    assump_sources: list[Any] = [
        payload.get("assumptions"),
        outer.get("assumptions") if outer is not payload else None,
        raw_report.get("assumptions") if isinstance(raw_report, Mapping) else None,
        _field(report, "assumptions", None),
    ]
    assumptions, t_asm = _extract_list(assump_sources, dedup=True)
    truncated = truncated or t_asm

    table, t_tbl = _extract_table(raw_report.get("table") if isinstance(raw_report, Mapping) else None)
    metrics = _extract_metrics(report, seconds)
    kpis, t_kpi = _extract_kpis(raw_report, metrics)
    truncated = truncated or t_tbl or t_kpi

    ts = generated_at if isinstance(generated_at, str) and generated_at else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    card: dict[str, Any] = {
        "version": CARD_VERSION,
        "session": clean_session,
        "status": _derive_status(outer, payload, report),
        "summary": summary,
        "changes": changes,
        "evidence": evidence,
        "limitations": limitations,
        "assumptions": assumptions,
        "kpis": kpis,
        "table": table,
        "metrics": metrics,
        "generated_at": _clean_text(ts),
        "truncated": truncated,
    }
    if session_changes is not None:
        card["diff"], cut = _extract_list([list(session_changes)], dedup=True)
        card["truncated"] |= cut
    if session_checks is not None:
        # The core card is written before any separate sidecar verification.
        # An allowlist describes possible checks, not successful executions.
        card["not_checked"], cut = _extract_list([sorted(session_checks) or ["нет квитанций запуска проверок ядром"]])
        card["truncated"] |= cut
    raw_actions = action_events
    if raw_actions is None:
        rep_actions = _field(report, "action_events", None)
        if isinstance(rep_actions, Sequence) and not isinstance(rep_actions, (str, bytes)):
            raw_actions = rep_actions
    if raw_actions is not None:
        card["actions"] = summarize_action_receipts(raw_actions)

    raw_suggestions = suggestions
    if raw_suggestions is None:
        cand = payload.get("suggestions")
        if cand is None and isinstance(raw_report, Mapping):
            cand = raw_report.get("suggestions")
        if isinstance(cand, Sequence) and not isinstance(cand, (str, bytes)):
            raw_suggestions = cand
    if raw_suggestions is not None:
        built_chips = build_suggestion_chips(raw_suggestions)
        if built_chips:
            card["suggestions"] = built_chips

    raw_buttons = action_buttons
    if raw_buttons is None:
        cand_btn = payload.get("action_buttons")
        if cand_btn is None and isinstance(raw_report, Mapping):
            cand_btn = raw_report.get("action_buttons")
        if isinstance(cand_btn, Sequence) and not isinstance(cand_btn, (str, bytes)):
            raw_buttons = cand_btn
    if raw_buttons is not None:
        built_buttons = build_card_action_buttons(raw_buttons)
        if built_buttons:
            card["action_buttons"] = built_buttons

    return _enforce_size_limit(card)


def card_to_json(card: Mapping[str, Any]) -> str:
    """Serialize a summary card deterministically as UTF-8 JSON within <= 64 KiB."""
    safe_card = _enforce_size_limit(card)
    return _serialize_card(safe_card)


def _esc(value: Any) -> str:
    text = _scalar_to_str(value)
    if text is None:
        text = str(value) if value is not None else ""
    return escape(redact(text), quote=True)


def render_html(card: Mapping[str, Any]) -> str:
    """Render a summary card as an inert, CSP-protected HTML document with escaped data only."""
    status = str(card.get("status", "finish"))
    if status not in VALID_STATUSES:
        status = "finish"
    truncated_flag = bool(card.get("truncated", False))
    heading = f"Summary ({status})" + (" [truncated]" if truncated_flag else "")

    parts: list[str] = [_SAFE_HTML_HEAD, "<section>"]
    parts.append(f"<h2>{_esc(heading)}</h2>")

    meta_bits: list[str] = []
    session = card.get("session")
    if isinstance(session, str) and session.strip():
        meta_bits.append(f"session: {session.strip()}")
    generated_at = card.get("generated_at")
    if isinstance(generated_at, str) and generated_at.strip():
        meta_bits.append(f"generated_at: {generated_at.strip()}")
    if meta_bits:
        parts.append(f"<p>{_esc(' | '.join(meta_bits))}</p>")

    summary = card.get("summary")
    summary_text = summary if isinstance(summary, str) else ""
    parts.append(f"<p>{_esc(summary_text)}</p>")
    parts.append("</section>")

    raw_kpis = card.get("kpis")
    if isinstance(raw_kpis, list) and raw_kpis:
        kpi_items: list[str] = []
        for item in raw_kpis:
            if not isinstance(item, Mapping):
                continue
            label = item.get("label")
            val = item.get("value")
            if not isinstance(label, str) or not label.strip():
                continue
            val_str = _scalar_to_str(val)
            if val_str is None:
                continue
            kpi_items.append(f"<dt>{_esc(label.strip())}</dt><dd>{_esc(val_str)}</dd>")
        if kpi_items:
            parts.append("<section><h2>KPIs</h2><dl>")
            parts.extend(kpi_items)
            parts.append("</dl></section>")

    if isinstance(card.get("diff"), list) and card["diff"]:
        parts.append("<details><summary>File changes</summary><ul>")
        parts.extend(f"<li>{_esc(line)}</li>" for line in card["diff"] if isinstance(line, str))
        parts.append("</ul></details>")

    for key, title in (
        ("changes", "Changes"),
        ("evidence", "Evidence"),
        ("not_checked", "Not checked"),
        ("limitations", "Limitations"),
        ("assumptions", "Assumptions"),
    ):
        raw_items = card.get(key)
        if not isinstance(raw_items, list) or not raw_items:
            continue
        rendered_items: list[str] = []
        for item in raw_items:
            text = _scalar_to_str(item)
            if text is not None and text.strip():
                rendered_items.append(f"<li>{_esc(text.strip())}</li>")
        if rendered_items:
            parts.append(f"<section><h2>{title}</h2><ul>")
            parts.extend(rendered_items)
            parts.append("</ul></section>")

    raw_table = card.get("table")
    if isinstance(raw_table, Mapping):
        cols = raw_table.get("columns") if isinstance(raw_table.get("columns"), list) else []
        rows = raw_table.get("rows") if isinstance(raw_table.get("rows"), list) else []
        if cols or rows:
            parts.append("<section><h2>Table</h2><table>")
            if cols:
                parts.append("<thead><tr>")
                for col in cols:
                    col_text = _scalar_to_str(col) or ""
                    parts.append(f"<th>{_esc(col_text)}</th>")
                parts.append("</tr></thead>")
            if rows:
                parts.append("<tbody>")
                for row in rows:
                    if not isinstance(row, (list, tuple)):
                        continue
                    parts.append("<tr>")
                    for cell in row:
                        cell_text = _scalar_to_str(cell) or ""
                        parts.append(f"<td>{_esc(cell_text)}</td>")
                    parts.append("</tr>")
                parts.append("</tbody>")
            parts.append("</table></section>")

    raw_actions = card.get("actions")
    if isinstance(raw_actions, list) and raw_actions:
        action_rows: list[str] = []
        for act in raw_actions:
            if not isinstance(act, Mapping):
                continue
            status = act.get("status")
            if status not in VALID_ACTION_STATUSES:
                status = classify_action_status(act)
            name = _scalar_to_str(act.get("action")) or "action"
            action_rows.append(f"<li>{_esc(name)}: {_esc(status)}</li>")
        if action_rows:
            parts.append("<section><h2>Actions</h2><ul>")
            parts.extend(action_rows)
            parts.append("</ul></section>")

    parts.append("</body></html>")
    return "".join(parts)


_INTERACTIVE_HTML_HEAD = (
    _SAFE_HTML_HEAD.replace(
        "content=\"default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'\"",
        "content=\"default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'\"",
    ).replace(
        "</style></head><body>",
        "button.sq-action-btn{margin:.25rem .4rem .25rem 0;padding:.4rem .75rem;border:1px solid GrayText;border-radius:.4rem;background:transparent;color:inherit;cursor:pointer;font:inherit}</style></head><body>",
    )
)

_GESTURE_ACTION_SCRIPT = (
    "<script>"
    "(function(){"
    "document.addEventListener('click',function(e){"
    "if(!e||e.isTrusted!==true){return;}"
    "var ua=typeof navigator!=='undefined'?navigator.userActivation:null;"
    "if(ua&&ua.isActive===false){return;}"
    "var b=e.target&&e.target.closest&&e.target.closest('button[data-action-id]');"
    "if(!b){return;}"
    "var id=b.getAttribute('data-action-id')||'';"
    "var payload=b.getAttribute('data-action-payload')||'';"
    "if(!id||!payload){return;}"
    "parent.postMessage({type:'sqwidix.card.action',id:id,payload:payload,isTrusted:true,userGesture:true},'*');"
    "});"
    "})();"
    "</script>"
)


def render_interactive_html(
    card: Mapping[str, Any],
    *,
    action_buttons: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    """H08-S04-09: render a summary card for `sandbox=\"allow-scripts\"` (NO `allow-same-origin`).

    Action buttons dispatch `sqwidix.card.action` via `postMessage` ONLY when `event.isTrusted === true`
    (human gesture verified). When no action buttons are present, falls back to inert `render_html(card)`.
    """
    raw_buttons = action_buttons if action_buttons is not None else card.get("action_buttons")
    buttons = (
        build_card_action_buttons(raw_buttons)
        if isinstance(raw_buttons, Sequence) and not isinstance(raw_buttons, (str, bytes))
        else []
    )
    if not buttons:
        return render_html(card)

    base = render_html(card)
    html_doc = base.replace(_SAFE_HTML_HEAD, _INTERACTIVE_HTML_HEAD, 1)
    btn_markup = [
        "<section aria-label=\"Actions\"><h2>Actions</h2><div>",
        *[
            (
                f"<button type=\"button\" class=\"sq-action-btn\" "
                f"data-action-id=\"{_esc(btn['id'])}\" "
                f"data-action-payload=\"{_esc(btn['payload'])}\" "
                f"data-requires-human-gesture=\"true\">"
                f"{_esc(btn['label'])}</button>"
            )
            for btn in buttons
        ],
        "</div></section>",
        _GESTURE_ACTION_SCRIPT,
        "</body></html>",
    ]
    return html_doc[:-len("</body></html>")] + "".join(btn_markup)
