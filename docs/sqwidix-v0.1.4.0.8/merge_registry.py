#!/usr/bin/env python3
"""Validate and merge 50-harness audit slots S01..S10 into docs/sqwidix-v0.1.4.0.8/.

Generates:
  - docs/sqwidix-v0.1.4.0.8/MARKET-MATRIX.md        (all 50 harnesses capability matrix)
  - docs/sqwidix-v0.1.4.0.8/proposals-registry.json (all proposals + harnesses metadata)
  - docs/sqwidix-v0.1.4.0.8/PROPOSALS-REGISTRY.md   (human-readable consolidated registry)
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

OUT_DIR = Path(__file__).resolve().parent
SLOTS_DIR = OUT_DIR / "slots"
SLOT_IDS = [f"S{i:02d}" for i in range(1, 11)]

AGENT_FIELDS = {
    "name",
    "repo",
    "category",
    "license",
    "ux_only",
    "stars",
    "pushed_at",
    "latest_version",
    "ui_surfaces",
    "protocol",
    "sandbox",
    "approvals",
    "checkpoints",
    "subagents",
    "memory",
    "providers",
    "hooks_plugins_cron",
    "audit_excess",
}
PROPOSAL_REQUIRED = {"id", "area", "change", "risk", "license", "source", "status"}
RISKS = {"low", "medium", "high"}
STATUSES = {"take", "skip", "ours-better"}
DECISIONS = {"accepted", "rejected", "deferred", "keep"}

# Strict non-permissive license markers requiring ux_only=True
RESTRICTED_RE = re.compile(r"(agpl|gpl|lgpl|fsl|proprietary|commercial|custom|source-available|unknown)", re.IGNORECASE)
PERMISSIVE_RE = re.compile(r"\b(mit|apache-2\.0|bsd|isc|unlicense|0bsd)\b", re.IGNORECASE)


def md_cell(text: object, limit: int = 180) -> str:
    s = str(text).replace("|", "\\|").replace("\n", " ").strip()
    if limit and len(s) > limit:
        return s[: limit - 1].rstrip() + "…"
    return s


def load_all() -> tuple[list[dict], list[dict], list[dict]]:
    slots_meta: list[dict] = []
    harnesses: list[dict] = []
    proposals: list[dict] = []
    seen_repos: set[str] = set()
    seen_ids: set[str] = set()

    for slot_id in SLOT_IDS:
        md_path = SLOTS_DIR / f"{slot_id}.md"
        json_path = SLOTS_DIR / f"{slot_id}.json"
        if not md_path.is_file() or not json_path.is_file():
            raise SystemExit(f"FAIL: missing slot artifacts for {slot_id}")

        data = json.loads(json_path.read_text(encoding="utf-8"))
        if data.get("slot") != slot_id:
            raise SystemExit(f"FAIL: {json_path}: slot mismatch {data.get('slot')!r}")

        slot_harnesses = data.get("harnesses")
        slot_proposals = data.get("proposals")
        if not isinstance(slot_harnesses, list) or len(slot_harnesses) != 5:
            raise SystemExit(f"FAIL: {json_path}: expected 5 harnesses, got {len(slot_harnesses or [])}")
        if not isinstance(slot_proposals, list) or not slot_proposals:
            raise SystemExit(f"FAIL: {json_path}: empty proposals")

        for h in slot_harnesses:
            missing = AGENT_FIELDS - set(h)
            if missing:
                raise SystemExit(f"FAIL: {json_path}: harness {h.get('name')} missing {sorted(missing)}")
            repo_key = str(h["repo"]).lower()
            if repo_key in seen_repos:
                raise SystemExit(f"FAIL: duplicate repo {h['repo']} in {slot_id}")
            seen_repos.add(repo_key)
            lic = str(h["license"])
            if RESTRICTED_RE.search(lic) and not PERMISSIVE_RE.search(lic) and not h["ux_only"]:
                raise SystemExit(f"FAIL: {json_path}: {h['name']} ({lic}) MUST have ux_only=true")
            harnesses.append({"slot": slot_id, **h})

        for p in slot_proposals:
            missing = PROPOSAL_REQUIRED - set(p)
            if missing:
                raise SystemExit(f"FAIL: {json_path}: proposal {p.get('id')} missing {sorted(missing)}")
            if p["risk"] not in RISKS or p["status"] not in STATUSES:
                raise SystemExit(f"FAIL: {json_path}: {p['id']} invalid risk/status")
            if p["id"] in seen_ids:
                raise SystemExit(f"FAIL: duplicate proposal id {p['id']}")
            seen_ids.add(p["id"])
            proposals.append({"slot": slot_id, **p, "decision": None})

        slots_meta.append(
            {
                "slot": slot_id,
                "date": data.get("date", "2026-12-14"),
                "base_sha": data.get("base_sha", "f8b0c68"),
                "harnesses": [h["name"] for h in slot_harnesses],
                "proposal_count": len(slot_proposals),
            }
        )

    return slots_meta, harnesses, proposals


def apply_decisions(proposals: list[dict], decisions_path: Path | None) -> int:
    if not decisions_path or not decisions_path.exists():
        return 0
    raw = json.loads(decisions_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "decisions" in raw:
        raw = raw["decisions"]
    if not isinstance(raw, dict):
        raise SystemExit("FAIL: decisions.json must be a mapping id -> decision")
    known = {p["id"] for p in proposals}
    unknown = set(raw) - known
    if unknown:
        raise SystemExit(f"FAIL: unknown proposal ids in decisions: {sorted(unknown)}")
    applied = 0
    for p in proposals:
        d = raw.get(p["id"])
        if d is None:
            continue
        if d not in DECISIONS:
            raise SystemExit(f"FAIL: {p['id']}: invalid decision {d!r}")
        p["decision"] = d
        applied += 1
    return applied


def render_market_matrix(harnesses: list[dict], now: str) -> str:
    flagships = sum(1 for h in harnesses if h["category"] == "flagship")
    niches = len(harnesses) - flagships
    ux_only = sum(1 for h in harnesses if h["ux_only"])
    lines = [
        "# Sqwidix #8 — Сводная таблица 50 харнессов («кто на рынке и что у них есть»)",
        "",
        f"- **Сгенерировано машинно:** {now} скриптом `merge_registry.py`.",
        f"- **Всего харнессов:** **{len(harnesses)}** (`flagship`: {flagships}, `niche`: {niches}, `UX-only`: {ux_only}).",
        "- **База сравнения:** Sqwidix `v0.1.4.0.7` (`0.1.11`, Electron-only десктоп, 9-командное ядро + `sqwidix-remote`, `sqwidix web`, `sqwidix cron`, talker/worker `sqwidix chat`, policy/permissions, compare, plugins).",
        "",
        "## Состав и лицензии (50/50)",
        "",
        "| # | Слот | Харнесс | Репозиторий | Категория | Лицензия | UX-only | ★ | Обновлён | Версия |",
        "|---|---|---|---|---|---|---|---:|---|---|",
    ]
    for idx, h in enumerate(harnesses, 1):
        lines.append(
            f"| {idx} | [{h['slot']}](./slots/{h['slot']}.md) | {md_cell(h['name'], 40)} | `{h['repo']}` "
            f"| {h['category']} | {md_cell(h['license'], 30)} | {'да' if h['ux_only'] else 'нет'} "
            f"| {h['stars']} | {h['pushed_at']} | `{md_cell(h['latest_version'], 24)}` |"
        )
    lines.extend(
        [
            "",
            "## Матрица возможностей",
            "",
            "| # | Харнесс | Интерфейсы | Протокол / режим | Sandbox | Approvals | Чекпоинты | Субагенты | Память | Провайдеры | Hooks / Plugins / Cron |",
            "|---|---|---|---|---|---|---|---|---|---|---|",
        ]
    )
    for idx, h in enumerate(harnesses, 1):
        lines.append(
            f"| {idx} | {md_cell(h['name'], 32)} | {md_cell(h['ui_surfaces'], 95)} | {md_cell(h['protocol'], 95)} "
            f"| {md_cell(h['sandbox'], 95)} | {md_cell(h['approvals'], 95)} | {md_cell(h['checkpoints'], 95)} "
            f"| {md_cell(h['subagents'], 95)} | {md_cell(h['memory'], 95)} | {md_cell(h['providers'], 95)} "
            f"| {md_cell(h['hooks_plugins_cron'], 95)} |"
        )
    lines.extend(
        [
            "",
            "## Аудит лишнего по слотам (что убрать / не тащить в Sqwidix)",
            "",
            "| Слот | Харнесс | Что Sqwidix делает лучше / что не стоит тащить |",
            "|---|---|---|",
        ]
    )
    for h in harnesses:
        lines.append(f"| {h['slot']} | {md_cell(h['name'], 32)} | {md_cell(h['audit_excess'], 160)} |")
    lines.append("")
    return "\n".join(lines)


def count_by(items: list[dict], key: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for item in items:
        k = str(item[key])
        out[k] = out.get(k, 0) + 1
    return dict(sorted(out.items()))


def render_registry_md(slots_meta: list[dict], harnesses: list[dict], proposals: list[dict], now: str) -> str:
    total = count_by(proposals, "status")
    risks = count_by(proposals, "risk")
    lines = [
        "# Sqwidix #8 — Консолидированный реестр предложений (50 харнессов, S01–S10)",
        "",
        f"- **Сгенерировано машинно:** {now} (`merge_registry.py`).",
        f"- **Охват:** {len(harnesses)} харнессов в {len(slots_meta)} слотах.",
        f"- **Всего предложений:** **{len(proposals)}** (`take`: **{total.get('take', 0)}**, "
        f"`skip`: **{total.get('skip', 0)}**, `ours-better`: **{total.get('ours-better', 0)}**).",
        "- **Риски:** " + ", ".join(f"`{k}={v}`" for k, v in risks.items()) + ".",
        "- **Лицензии и A20:** все кодовые предложения извлечены только из MIT/Apache-2.0/BSD; идеи из AGPL/FSL/GPL/проприетарных продуктов отмечены `UX-only` без копирования кода; бюджеты только `seconds`/`steps` (без лимитов токенов).",
        "",
        "## Сводка по слотам",
        "",
        "| Слот | Харнессы | Предложений | take | skip | ours-better | Детальный аудит |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for sm in slots_meta:
        sid = sm["slot"]
        sp = [p for p in proposals if p["slot"] == sid]
        sc = count_by(sp, "status")
        lines.append(
            f"| {sid} | {md_cell(', '.join(sm['harnesses']), 90)} | {len(sp)} | {sc.get('take', 0)} "
            f"| {sc.get('skip', 0)} | {sc.get('ours-better', 0)} | [{sid}.md](./slots/{sid}.md) |"
        )
    lines.append(
        f"| **Итого** | **50 харнессов** | **{len(proposals)}** | **{total.get('take', 0)}** "
        f"| **{total.get('skip', 0)}** | **{total.get('ours-better', 0)}** | — |"
    )
    lines.append("")

    for sid in SLOT_IDS:
        sp = [p for p in proposals if p["slot"] == sid]
        lines.append(f"## Слот {sid}")
        lines.append("")
        lines.append("| ID | Область | Изменение | Риск | Лицензия | Источник | Рекомендация | Решение |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for p in sp:
            lines.append(
                f"| `{p['id']}` | {md_cell(p['area'], 40)} | {md_cell(p['change'], 220)} "
                f"| {p['risk']} | {md_cell(p['license'], 35)} | {md_cell(p['source'], 60)} "
                f"| {p['status']} | {p['decision'] or '—'} |"
            )
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    decisions_path: Path | None = None
    if len(sys.argv) >= 3 and sys.argv[1] == "--decisions":
        decisions_path = Path(sys.argv[2])
    elif (OUT_DIR / "decisions.json").exists():
        decisions_path = OUT_DIR / "decisions.json"

    slots_meta, harnesses, proposals = load_all()
    applied = apply_decisions(proposals, decisions_path)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    registry = {
        "generated": now,
        "base_sha": "f8b0c68",
        "generator": "docs/sqwidix-v0.1.4.0.8/merge_registry.py",
        "harness_count": len(harnesses),
        "proposal_count": len(proposals),
        "slots": slots_meta,
        "harnesses": harnesses,
        "items": proposals,
    }
    (OUT_DIR / "proposals-registry.json").write_text(
        json.dumps(registry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (OUT_DIR / "MARKET-MATRIX.md").write_text(render_market_matrix(harnesses, now), encoding="utf-8")
    (OUT_DIR / "PROPOSALS-REGISTRY.md").write_text(
        render_registry_md(slots_meta, harnesses, proposals, now), encoding="utf-8"
    )
    total = count_by(proposals, "status")
    print(
        f"OK: {len(harnesses)} harnesses, {len(proposals)} proposals "
        f"(take={total.get('take', 0)}, skip={total.get('skip', 0)}, ours-better={total.get('ours-better', 0)}); "
        f"decisions applied={applied}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
