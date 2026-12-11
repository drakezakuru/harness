#!/usr/bin/env python3
"""Merge all harness-study slot proposals.json into the 0.1.4.0 registry.

Machine source of truth: docs/sqwidix-v0.1.3.{2..9}/proposals.json produced by
the slot branches. This script never edits those files; it only reads them and
regenerates the consolidated registry:

  docs/sqwidix-v0.1.4.0/proposals-registry.json  — items + provenance
  docs/sqwidix-v0.1.4.0/PROPOSALS-REGISTRY.md    — human summary

Owner decisions are applied from a decisions file (id -> decision), never by
hand-editing the registry:

  python3 merge_registry.py --decisions decisions.json

Usage:
  python3 merge_registry.py [--decisions FILE]

Exit codes: 0 ok, 1 invalid slot data or decisions.
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]  # docs/sqwidix-v0.1.4.0/merge_registry.py -> repo root
OUT_DIR = Path(__file__).resolve().parent
DEFERRED_DIR = REPO_ROOT / "docs/sqwidix-deferred"
BASE = "2f3ccc2"
SLOTS = [
    ("0.1.3.2", "harness-study/0.1.3.2-codex-gemini", "OpenAI Codex CLI, Google Gemini CLI"),
    ("0.1.3.3", "harness-study/0.1.3.3-opencode-flecten", "opencode, flecten (AGPL: UX only)"),
    ("0.1.3.4", "harness-study/0.1.3.4-openhands-goose", "OpenHands, goose"),
    ("0.1.3.5", "harness-study/0.1.3.5-aider-cline", "Aider, Cline"),
    ("0.1.3.6", "harness-study/0.1.3.6-swe-agent", "SWE-agent, mini-swe-agent"),
    ("0.1.3.7", "harness-study/0.1.3.7-qwen-kilo", "Qwen Code, Kilo Code"),
    ("0.1.3.8", "harness-study/0.1.3.8-dsh-hermes", "DeepSeek Harness, Hermes"),
    ("0.1.3.9", "harness-study/0.1.3.9-selfaudit", "ZCode self-audit, Codebuff"),
]
REQUIRED = {"id", "area", "change", "risk", "license", "source", "status"}
RISKS = {"low", "medium", "high"}
STATUSES = {"take", "skip", "ours-better"}
DECISIONS = {"accepted", "rejected", "deferred", "keep"}


def slot_commit(folder: str) -> str:
    """Last commit that touched the slot folder (the slot's own docs commit)."""
    out = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "log", "--format=%H", "-1", "--", folder],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    return out[:12]


def load_slots() -> list[dict]:
    items: list[dict] = []
    for version, branch, harnesses in SLOTS:
        folder = f"docs/sqwidix-v{version}"
        path = REPO_ROOT / folder / "proposals.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"FAIL: {path}: {exc}", file=sys.stderr)
            sys.exit(1)
        if not isinstance(data, list) or not data:
            print(f"FAIL: {path}: not a non-empty array", file=sys.stderr)
            sys.exit(1)
        for entry in data:
            missing = REQUIRED - set(entry)
            if missing:
                print(f"FAIL: {path}: {entry.get('id')}: missing {sorted(missing)}", file=sys.stderr)
                sys.exit(1)
            if entry["risk"] not in RISKS or entry["status"] not in STATUSES:
                print(f"FAIL: {path}: {entry['id']}: bad risk/status", file=sys.stderr)
                sys.exit(1)
            items.append({
                "id": entry["id"],
                "slot": version,
                "area": entry["area"],
                "change": entry["change"],
                "risk": entry["risk"],
                "license": entry["license"],
                "source": entry["source"],
                "status": entry["status"],
                "decision": None,
            })
    return items


def apply_decisions(items: list[dict], decisions: dict[str, str]) -> int:
    known = {item["id"] for item in items}
    unknown = set(decisions) - known
    if unknown:
        print(f"FAIL: decisions for unknown ids: {sorted(unknown)}", file=sys.stderr)
        sys.exit(1)
    applied = 0
    for item in items:
        decision = decisions.get(item["id"])
        if decision is None:
            continue
        if decision not in DECISIONS:
            print(f"FAIL: {item['id']}: bad decision {decision!r}", file=sys.stderr)
            sys.exit(1)
        item["decision"] = decision
        applied += 1
    return applied


def counts(items: list[dict], key: str) -> dict[str, int]:
    result: dict[str, int] = {}
    for item in items:
        result[str(item[key])] = result.get(str(item[key]), 0) + 1
    return dict(sorted(result.items()))


def md_cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def render_md(items: list[dict]) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines: list[str] = []
    lines.append("# Реестр предложений серии 0.1.3.2–0.1.3.9 (сборка 0.1.4.0)")
    lines.append("")
    lines.append(f"- База серии: `{BASE}`; слоты зафиксированы в ветках `harness-study/*`.")
    lines.append(f"- Сгенерировано машинно `merge_registry.py` {now}; ручная правка реестра запрещена.")
    lines.append(f"- Всего предложений: {len(items)}. Решения владельца проставляются только через "
                 "`--decisions decisions.json` (id → accepted/rejected/deferred).")
    lines.append("")
    lines.append("## Сводка")
    lines.append("")
    lines.append("| Слот | Харнессы | Предложений | take | skip | ours-better | коммит слота |")
    lines.append("|---|---|---|---|---|---|---|")
    for version, _branch, harnesses in SLOTS:
        slot_items = [i for i in items if i["slot"] == version]
        c = counts(slot_items, "status")
        lines.append(
            f"| {version} | {md_cell(harnesses)} | {len(slot_items)} "
            f"| {c.get('take', 0)} | {c.get('skip', 0)} | {c.get('ours-better', 0)} "
            f"| `{slot_commit(f'docs/sqwidix-v{version}')}` |"
        )
    total = counts(items, "status")
    lines.append(f"| **итого** | — | **{len(items)}** | **{total.get('take', 0)}** "
                 f"| **{total.get('skip', 0)}** | **{total.get('ours-better', 0)}** | — |")
    lines.append("")
    risk_total = counts(items, "risk")
    lines.append(f"Риски по всему реестру: " + ", ".join(f"{k}={v}" for k, v in risk_total.items()) + ".")
    decided = counts([i for i in items if i["decision"]], "decision")
    lines.append(f"Решения владельца: {decided.get('accepted', 0)} accepted, "
                 f"{decided.get('rejected', 0)} rejected, {decided.get('deferred', 0)} deferred, "
                 f"{decided.get('keep', 0)} keep (у нас лучше — без изменений), "
                 f"{sum(1 for i in items if not i['decision'])} без решения.")
    lines.append("")
    for version, _branch, harnesses in SLOTS:
        slot_items = [i for i in items if i["slot"] == version]
        lines.append(f"## Слот {version} — {harnesses}")
        lines.append("")
        lines.append("| id | область | изменение | риск | лицензия | источник | рекомендация | решение |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for item in slot_items:
            lines.append(
                f"| `{item['id']}` | {md_cell(item['area'])} | {md_cell(item['change'])} "
                f"| {item['risk']} | {md_cell(item['license'])} | {md_cell(item['source'])} "
                f"| {item['status']} | {item['decision'] or '—'} |"
            )
        lines.append("")
    lines.append("## Как обновить")
    lines.append("")
    lines.append("```bash")
    lines.append("python3 docs/sqwidix-v0.1.4.0/merge_registry.py --decisions docs/sqwidix-v0.1.4.0/decisions.json")
    lines.append("```")
    lines.append("")
    return "\n".join(lines)


def render_backlog(items: list[dict]) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    deferred = [i for i in items if i["decision"] == "deferred"]
    lines: list[str] = []
    lines.append("# Отложенные предложения серии 0.1.3.2–0.1.3.9")
    lines.append("")
    lines.append(f"Сгенерировано машинно `docs/sqwidix-v0.1.4.0/merge_registry.py` {now}. "
                 "Ручная правка запрещена: источник — решения владельца в "
                 "`docs/sqwidix-v0.1.4.0/decisions.json`.")
    lines.append("")
    lines.append("Сюда попадает всё, что владелец решил **не применять в 0.1.4.0**, но и не отклонять. "
                 "Каждое предложение остаётся в реестре (`PROPOSALS-REGISTRY.md`) со статусом "
                 "`deferred`; здесь — рабочая очередь для следующих версий серии (0.1.4.1+).")
    lines.append("")
    lines.append(f"Всего отложено: **{len(deferred)}**.")
    lines.append("")
    for version, _branch, harnesses in SLOTS:
        slot_items = [i for i in deferred if i["slot"] == version]
        if not slot_items:
            continue
        lines.append(f"## Слот {version} — {harnesses}")
        lines.append("")
        lines.append("| id | область | изменение | риск | лицензия | источник |")
        lines.append("|---|---|---|---|---|---|")
        for item in slot_items:
            lines.append(
                f"| `{item['id']}` | {md_cell(item['area'])} | {md_cell(item['change'])} "
                f"| {item['risk']} | {md_cell(item['license'])} | {md_cell(item['source'])} |"
            )
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    decisions: dict[str, str] = {}
    args = sys.argv[1:]
    if args and args[0] == "--decisions":
        if len(args) < 2:
            print("FAIL: --decisions requires a file", file=sys.stderr)
            return 1
        decisions_path = Path(args[1])
        if decisions_path.exists():
            try:
                decisions = json.loads(decisions_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                print(f"FAIL: decisions file: {exc}", file=sys.stderr)
                return 1
        else:
            print(f"NOTE: decisions file {decisions_path} missing; registry generated without decisions.")
    items = load_slots()
    applied = apply_decisions(items, decisions)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    registry = {
        "generated": now,
        "base": BASE,
        "generator": "docs/sqwidix-v0.1.4.0/merge_registry.py",
        "slots": [
            {"version": v, "branch": b, "harnesses": h, "commit": slot_commit(f"docs/sqwidix-v{v}")}
            for v, b, h in SLOTS
        ],
        "items": items,
    }
    (OUT_DIR / "proposals-registry.json").write_text(
        json.dumps(registry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (OUT_DIR / "PROPOSALS-REGISTRY.md").write_text(render_md(items), encoding="utf-8")
    DEFERRED_DIR.mkdir(parents=True, exist_ok=True)
    (DEFERRED_DIR / "BACKLOG.md").write_text(render_backlog(items), encoding="utf-8")
    total = counts(items, "status")
    print(f"OK registry: {len(items)} items "
          f"(take={total.get('take', 0)}, skip={total.get('skip', 0)}, ours-better={total.get('ours-better', 0)}); "
          f"decisions applied: {applied}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
