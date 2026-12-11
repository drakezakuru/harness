"""S138-10: docs/harness/РАСШИРЕНИЯ.md сверяется с фактическим кодом (fail-closed)."""

from __future__ import annotations

import re
from pathlib import Path

from sqwidix.actions import ACTIONS
from sqwidix.cli_parser import _build_parser
from sqwidix.handoff import TERMINAL_STATUSES
from sqwidix.hooks import VALID_HOOK_EVENTS

DOC = Path(__file__).resolve().parents[2] / "docs" / "harness" / "РАСШИРЕНИЯ.md"
_CODE_SPAN = re.compile(r"^`([^`]+)`$")


def _section(heading: str) -> list[list[str]]:
    text = DOC.read_text(encoding="utf-8")
    match = re.search(rf"^## {re.escape(heading)}[^\n]*$", text, re.MULTILINE)
    assert match, f"в РАСШИРЕНИЯ.md нет секции «{heading}»"
    rest = text[match.end():]
    end = re.search(r"^## ", rest, re.MULTILINE)
    body = rest[: end.start()] if end else rest
    rows: list[list[str]] = []
    for line in body.splitlines():
        line = line.strip()
        if not line.startswith("|") or set(line) <= {"|", "-", " ", ":"}:
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        rows.append(cells)
    return rows[1:]  # header


def _names(rows: list[list[str]]) -> set[str]:
    names: set[str] = set()
    for cells in rows:
        span = _CODE_SPAN.match(cells[0]) if cells else None
        assert span, f"первая колонка должна быть одним code-span: {cells!r}"
        names.add(span.group(1))
    return names


def test_documented_actions_match_actions_table():
    rows = _section("Действия агента")
    assert _names(rows) == set(ACTIONS)
    for name, spec in ACTIONS.items():
        cells = next(row for row in rows if _CODE_SPAN.match(row[0]).group(1) == name)
        assert cells[1] == ("порт" if spec.handler == "port" else "цикл"), name


def test_documented_hooks_match_valid_hook_events():
    assert _names(_section("Хуки")) == set(VALID_HOOK_EVENTS)


def test_documented_commands_match_cli_parser():
    parser = _build_parser()
    commands: set[str] = set()
    for action in parser._actions:
        if action.__class__.__name__ == "_SubParsersAction":
            commands |= set(action.choices)
    assert _names(_section("Команды CLI")) == commands


def test_documented_statuses_match_terminal_statuses():
    assert _names(_section("Терминальные статусы")) == {status.value for status in TERMINAL_STATUSES}
