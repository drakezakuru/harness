"""Панель метрик задач (L8-METRICS): HTML-срез по классу/модели и сравнение режимов.

`render_task_metrics_html` — чистая функция над отчётом `collect_task_metrics`: те же числа,
что отдаёт `GET /api/task-metrics`, в виде открываемой в браузере страницы. Страницу отдаёт
`GET /api/task-metrics/view`; основной React-клиент использует JSON-отчёт. Неизвестные
значения показываются прочерком, а не нулём; все подставляемые
строки экранируются.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from html import escape
from typing import Any

from swarmdeck.services.task_metrics import is_partial_metric

NA_CELL = '<td class="na">—</td>'

_CLASS_HEADERS = (
    "Класс", "Задачи", "Решено", "Pass@1", "Цена решения, $", "Токены in", "Токены out",
    "Wall-clock, с", "Доля координации", "Артефакты, байт", "Шагов в среднем",
)
_MODEL_HEADERS = (
    "Модель", "Задачи", "Pass@1", "Цена решения, $", "Токены in", "Токены out",
    "Wall-clock, с", "Доля координации",
)
_MODE_HEADERS = (
    "Класс", "Single: задачи", "Single: pass@1", "Single: цена", "Single: токены in",
    "Single: wall", "Single: координация", "Multi: задачи", "Multi: pass@1",
    "Multi: цена", "Multi: токены in", "Multi: wall", "Multi: координация",
    "Δ pass@1", "Δ цена", "Δ токены in", "Δ wall", "Δ координация", "Δ артефакты",
)


def _shown(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "да" if value else "нет"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def _cell(value: Any, *, percent: bool = False, signed: bool = False, partial: bool = False) -> str:
    if value is None:
        return NA_CELL
    if percent:
        text = f"{float(value) * 100:+.1f} %" if signed else f"{float(value) * 100:.1f} %"
    elif signed and isinstance(value, (int, float)):
        text = f"{float(value):+g}"
    else:
        text = _shown(value)
    return f"<td>{escape(text)}{' (частично)' if partial else ''}</td>"


def _usage_cell(row: Mapping[str, Any], field: str) -> str:
    return _cell(row.get(field), partial=is_partial_metric(row, field))


def _table(name: str, caption: str, headers: Iterable[str], rows: Iterable[str]) -> str:
    head = "".join(f"<th>{escape(str(column))}</th>" for column in headers)
    body = "".join(rows)
    return (
        f'<table data-slice="{escape(name, quote=True)}">'
        f"<caption>{escape(caption)}</caption><thead><tr>{head}</tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


def _class_rows(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    return [
        "<tr>" + "".join((
            _cell(row.get("task_class")),
            _cell(row.get("tasks")),
            _cell(row.get("solved")),
            _cell(row.get("pass_at_1"), percent=True),
            _usage_cell(row, "cost_per_solved_usd"),
            _usage_cell(row, "tokens_in_total"),
            _usage_cell(row, "tokens_out_total"),
            _cell(row.get("wall_clock_avg_sec")),
            _cell(row.get("coordination_share"), percent=True),
            _cell(row.get("artifact_bytes_total")),
            _cell(row.get("steps_avg")),
        )) + "</tr>"
        for row in rows
    ]


def _model_rows(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    return [
        "<tr>" + "".join((
            _cell(row.get("model")),
            _cell(row.get("tasks")),
            _cell(row.get("pass_at_1"), percent=True),
            _usage_cell(row, "cost_per_solved_usd"),
            _usage_cell(row, "tokens_in_total"),
            _usage_cell(row, "tokens_out_total"),
            _cell(row.get("wall_clock_avg_sec")),
            _cell(row.get("coordination_share"), percent=True),
        )) + "</tr>"
        for row in rows
    ]


def _empty_mode() -> str:
    return "".join(NA_CELL for _ in range(6))


def _mode_cells(entry: Mapping[str, Any] | None) -> str:
    if entry is None:
        return _empty_mode()
    return "".join((
        _cell(entry.get("tasks")),
        _cell(entry.get("pass_at_1"), percent=True),
        _usage_cell(entry, "cost_per_solved_usd"),
        _usage_cell(entry, "tokens_in_total"),
        _cell(entry.get("wall_clock_avg_sec")),
        _cell(entry.get("coordination_share"), percent=True),
    ))


def _mode_rows(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    rendered: list[str] = []
    for row in rows:
        delta = row.get("delta") or {}
        rendered.append("<tr>" + "".join((
            _cell(row.get("task_class")),
            _mode_cells(row.get("single")),
            _mode_cells(row.get("multi")),
            _cell(delta.get("pass_at_1"), percent=True, signed=True),
            _cell(delta.get("cost_per_solved_usd"), signed=True),
            _cell(delta.get("tokens_in_total"), signed=True),
            _cell(delta.get("wall_clock_avg_sec"), signed=True),
            _cell(delta.get("coordination_share"), percent=True, signed=True),
            _cell(delta.get("artifact_bytes_total"), signed=True),
        )) + "</tr>")
    return rendered


STYLE = (
    "body{font:14px/1.5 system-ui,sans-serif;margin:2rem;color:#20242b;background:#fff}"
    "table{border-collapse:collapse;margin:0 0 2rem;width:100%}"
    "caption{text-align:left;font-weight:600;padding:.5rem 0}"
    "th,td{border:1px solid #d5dae2;padding:.35rem .5rem;text-align:right;white-space:nowrap}"
    "th:first-child,td:first-child{text-align:left}thead{background:#f3f5f8}"
    ".na,.note{color:#7b8494}"
)


def render_task_metrics_html(report: Mapping[str, Any]) -> str:
    """Собирает страницу панели из отчёта метрик; `—` означает «нет данных», а не ноль."""
    days = _shown(report.get("window_days"))
    task_class = _shown(report.get("task_class")) if report.get("task_class") else "все"
    generated = _shown(report.get("generated_at"))
    header = (
        "<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>Метрики задач — SwarmDeck</title>"
        f"<style>{STYLE}</style></head><body><h1>Метрики задач</h1>"
        f"<p>Окно: {escape(days)} дн. · Класс: {escape(task_class)} · "
        f"Сформировано: {escape(generated)} · <a href=\"/api/task-metrics\">JSON</a></p>"
    )
    by_class = _table(
        "by_class", "По классу задач", _CLASS_HEADERS, _class_rows(report.get("by_class") or ()),
    )
    by_model = _table(
        "by_model", "По модели", _MODEL_HEADERS, _model_rows(report.get("by_model") or ()),
    )
    comparison = _table(
        "mode_comparison", "Сравнение режимов на одном классе (multi − single)",
        _MODE_HEADERS, _mode_rows(report.get("mode_comparison") or ()),
    )
    footer = (
        '<p class="note">«—» — нет данных или неизвестное значение; pass@1 считается только '
        "по задачам первой попытки; провалы и отмены входят в агрегаты. "
        "«Частично» — показаны только известные данные; дельта для неполной группы не рассчитывается.</p>"
        "</body></html>"
    )
    return header + by_class + by_model + comparison + footer
