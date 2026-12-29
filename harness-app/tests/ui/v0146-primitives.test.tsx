// @vitest-environment jsdom
// W046-15 + feedModel + StudioShell slots: own SVG icons, 8-color squid avatars, toggle, A20 budgets and step grouping.
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import Icon, { ICON_NAMES } from "../../src/renderer/components/icons";
import SquidAvatar, { SQUID_COLORS, squidColor } from "../../src/renderer/components/SquidAvatar";
import Toggle from "../../src/renderer/components/Toggle";
import { SUBAGENT_COLORS } from "../../src/shared/subagents";
import { messages } from "../../src/renderer/i18n/messages";
import {
  ACCESS_MODES,
  budgetLabel,
  customBudget,
  editStats,
  formatDuration,
  groupLabel,
  groupSteps,
  launchForMode,
  modeRisk,
  needsFullAccessConfirm,
  nextMode,
  roleTitle,
  sanitizeBudget,
  shortAge,
  waitingForDecision,
} from "../../src/renderer/shell/feedModel";

afterEach(cleanup);

describe("W046-15 visual primitives (own SVG icons, squid avatars, toggle, i18n)", () => {
  it("renders every own 16px SVG icon without lucide-react classes", () => {
    const { container } = render(
      <div>
        {ICON_NAMES.map((name) => (
          <Icon key={name} name={name} />
        ))}
      </div>,
    );
    const svgs = container.querySelectorAll("svg.sq-icon");
    expect(svgs.length).toBe(ICON_NAMES.length);
    expect(svgs.length).toBeGreaterThanOrEqual(35);
    for (const svg of svgs) {
      expect(svg.getAttribute("viewBox")).toBe("0 0 16 16");
      expect(svg.classList.contains("lucide")).toBe(false);
      expect(svg.childElementCount).toBeGreaterThan(0);
    }
  });

  it("renders SquidAvatar across all 8 palette colours, deterministic hash fallback, and mono watermark", () => {
    expect(Object.keys(SQUID_COLORS).sort()).toEqual([...SUBAGENT_COLORS].sort());
    expect(squidColor("teal")).toBe("teal");
    expect(squidColor(null, "scout")).toBe(squidColor(undefined, "scout"));

    const { container, rerender } = render(<SquidAvatar color="violet" label="Security" />);
    const svg = container.querySelector("svg.sq-squid")!;
    expect(svg.getAttribute("data-color")).toBe("violet");
    expect(svg.getAttribute("aria-label")).toBe("Security");
    expect(svg.querySelectorAll("circle").length).toBe(3); // halo + 2 eyes

    rerender(<SquidAvatar mono size={120} />);
    expect(container.querySelector("svg.sq-squid")!.getAttribute("data-color")).toBe("mono");
  });

  it("toggles role=switch with accessible state", () => {
    const onChange = vi.fn();
    render(<Toggle checked={false} onChange={onChange} label="Inject AGENTS.md" />);
    const sw = screen.getByRole("switch", { name: "Inject AGENTS.md" });
    expect(sw.getAttribute("aria-checked")).toBe("false");
    fireEvent.click(sw);
    expect(onChange).toHaveBeenCalledWith(true);
  });

  it("defines both en and ru strings for every shell.* and cycle.* key", () => {
    for (const [key, entry] of Object.entries(messages)) {
      if (!key.startsWith("shell.") && !key.startsWith("cycle.")) continue;
      expect(entry.en.trim().length, `${key}.en`).toBeGreaterThan(0);
      expect(entry.ru.trim().length, `${key}.ru`).toBeGreaterThan(0);
    }
  });
});

describe("shell/feedModel (access modes, A20 budgets, durations, step grouping)", () => {
  it("maps the 4 access modes to contract 4 approval/phase and only gates escalation into ultra", () => {
    expect(ACCESS_MODES).toEqual(["plan", "careful", "smart", "ultra"]);
    expect(launchForMode("plan")).toEqual({ approval: "careful", phase: "plan" });
    expect(launchForMode("careful")).toEqual({ approval: "careful", phase: "build" });
    expect(launchForMode("smart")).toEqual({ approval: "smart", phase: "build" });
    expect(launchForMode("ultra")).toEqual({ approval: "ultra", phase: "build" });
    expect(ACCESS_MODES.map(modeRisk)).toEqual(["none", "none", "mid", "hi"]);
    expect(nextMode("plan")).toBe("careful");
    expect(nextMode("ultra")).toBe("plan");
    expect(needsFullAccessConfirm("smart", "ultra")).toBe(true);
    expect(needsFullAccessConfirm("ultra", "ultra")).toBe(false);
    expect(needsFullAccessConfirm("plan", "smart")).toBe(false);
  });

  it("enforces A20 budgets (seconds and steps only, never tokens)", () => {
    expect(customBudget(30, "minutes")).toEqual({ seconds: 1800 });
    expect(customBudget(2, "hours")).toEqual({ seconds: 7200 });
    expect(customBudget(24, "hours")).toEqual({ seconds: 86_400 });
    expect(customBudget(25, "hours")).toBeNull();
    expect(customBudget(1440, "minutes")).toEqual({ seconds: 86_400 });
    expect(customBudget(1441, "minutes")).toBeNull();
    expect(customBudget(200, "steps")).toEqual({ steps: 200 });
    expect(customBudget(10_000, "steps")).toEqual({ steps: 10_000 });
    expect(customBudget(10_001, "steps")).toBeNull();
    expect(customBudget(0, "steps")).toBeNull();
    expect(customBudget(-1, "steps")).toBeNull();
    expect(customBudget(1.5, "steps")).toBeNull();
    expect(customBudget(0, "minutes")).toBeNull();
    expect(customBudget(20_000, "steps")).toBeNull();
    expect(sanitizeBudget({ seconds: 1800, tokens: 5000, max_tokens: 1000 })).toEqual({ seconds: 1800 });
    expect(sanitizeBudget({ seconds: 0, steps: 0 })).toEqual({});
    expect(sanitizeBudget({ seconds: 86_401, steps: 10_001 })).toEqual({});
    expect(sanitizeBudget({ seconds: 120, steps: 50, tokens: 999, max_tokens: 999 })).toEqual({ seconds: 120, steps: 50 });
    expect(budgetLabel({}, "ru")).toBe("без лимита");
    expect(budgetLabel({ seconds: 1800 }, "ru")).toBe("30 мин");
    expect(budgetLabel({ seconds: 7200 }, "en")).toBe("2 h");
    expect(budgetLabel({ steps: 200 }, "ru")).toBe("200 шагов");
  });

  it("groups consecutive tool steps and formats compact durations", () => {
    const groups = groupSteps([
      { step: 1, action: "run_command", phase: "completed", note: "rg a" },
      { step: 2, action: "run_command", phase: "completed", note: "rg b" },
      { step: 3, action: "run_command", phase: "completed", note: "ls" },
      { step: 4, action: "read", phase: "completed", note: "a.py" },
      { step: 5, action: "write_file", phase: "started", note: "presets.py +48" },
    ]);
    expect(groups.map((g) => [g.kind, g.count])).toEqual([
      ["cmd", 3],
      ["read", 1],
      ["edit", 1],
    ]);
    expect(groupLabel(groups[0]!, "ru")).toBe("Выполнил 3 команды");
    expect(groupLabel(groups[0]!, "en")).toBe("Ran 3 commands");
    expect(groupLabel(groups[2]!, "ru")).toBe("Правит");
    expect(editStats("harness/presets.py +48 -2")).toEqual({ path: "harness/presets.py", added: 48, removed: 2 });
    expect(formatDuration(72_000, "ru")).toBe("1 мин 12 с");
    expect(formatDuration(4_000, "en")).toBe("4s");
    expect(shortAge(1_000_000, 1_000_000 + 30_000, "ru")).toBe("сейчас");
    expect(shortAge(1_000_000, 1_000_000 + 180_000, "en")).toBe("3m");
    expect(roleTitle("scout", "ru")).toBe("Разведчик");
    expect(waitingForDecision({ state: "waiting_user", pendingQuestions: [], pendingPermission: null, pendingPlan: null })).toBe(true);
  });

  it("treats only nonterminal waiting or pending runs as decision-blocking", () => {
    const question = { question_id: "q-keep", text: "Keep this question open", step: 1, branch: "main", source: "root" };
    const permission = { permission_id: "p-keep", action: "write", reason: "Keep this request", risk: "high" as const, files: ["a.ts"], expires_at: "2099-01-01T00:00:00Z" };
    const plan = { plan_id: "pl-keep", summary: "Keep this plan", files_planned: ["a.ts"] };
    expect(waitingForDecision(null)).toBe(false);
    expect(waitingForDecision({ state: "waiting_plan", pendingQuestions: [], pendingPermission: null, pendingPlan: plan })).toBe(true);
    expect(waitingForDecision({ state: "waiting_plan", pendingQuestions: [], pendingPermission: null, pendingPlan: null })).toBe(true);
    expect(waitingForDecision({ state: "waiting_user", pendingQuestions: [question], pendingPermission: null, pendingPlan: null })).toBe(true);
    expect(waitingForDecision({ state: "waiting_user", pendingQuestions: [], pendingPermission: permission, pendingPlan: null })).toBe(true);
    expect(waitingForDecision({ state: "running", pendingQuestions: [question], pendingPermission: null, pendingPlan: null })).toBe(true);
    expect(waitingForDecision({ state: "running", pendingQuestions: [], pendingPermission: permission, pendingPlan: null })).toBe(true);
    expect(waitingForDecision({ state: "running", pendingQuestions: [], pendingPermission: null, pendingPlan: plan })).toBe(true);
    expect(waitingForDecision({ state: "waiting_permission", pendingQuestions: [], pendingPermission: permission, pendingPlan: null })).toBe(true);
    expect(waitingForDecision({ state: "waiting_permission", pendingQuestions: [], pendingPermission: null, pendingPlan: null })).toBe(true);
    for (const state of ["stopped", "completed", "error", "crashed"] as const) {
      expect(waitingForDecision({ state, pendingQuestions: [question], pendingPermission: permission, pendingPlan: plan })).toBe(false);
    }
  });
});
