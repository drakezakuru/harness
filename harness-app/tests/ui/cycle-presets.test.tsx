// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { CYCLE_PRESETS, filterCheckPresets, matchCheckPresetCommand, resolvePresetMode } from "../../src/renderer/cycle/presets";


describe("Check presets reach the composer through `/` (W046-05, Q4)", () => {
  it("defines the 5 canonical presets with slash names", () => {
    expect(CYCLE_PRESETS.map((p) => [p.id, p.slug])).toEqual([
      ["custom", "custom"],
      ["bugfix", "bugfix"],
      ["refactor", "refactor"],
      ["audit", "audit"],
      ["migration", "migration"],
    ]);
  });

  it("filters presets for the `/` menu by slug, id or localized label", () => {
    expect(filterCheckPresets("", "ru").map((p) => p.id)).toEqual(["custom", "bugfix", "refactor", "audit", "migration"]);
    expect(filterCheckPresets("/mig", "en").map((p) => p.id)).toEqual(["migration"]);
    expect(filterCheckPresets("аудит", "ru").map((p) => p.id)).toEqual(["audit"]);
    expect(filterCheckPresets("zzz", "en")).toEqual([]);
  });

  it("parses a leading preset command and leaves the goal text intact", () => {
    expect(matchCheckPresetCommand("/bugfix Fix the parser race")).toEqual({ preset: expect.objectContaining({ id: "bugfix" }), goal: "Fix the parser race" });
    expect(matchCheckPresetCommand("/AUDIT")).toEqual({ preset: expect.objectContaining({ id: "audit" }), goal: "" });
    expect(matchCheckPresetCommand("/custom anything")).toBeNull(); // «Свой» is the current mode, not a preset
    expect(matchCheckPresetCommand("/unknown goal")).toBeNull();
    expect(matchCheckPresetCommand("just a goal")).toBeNull();
  });

  it("never escalates the access mode above the owner's current one (permission monotonicity)", () => {
    // `/migration` recommends full access; under «Спрашивать перед правками» it stays careful.
    expect(resolvePresetMode("migration", "careful")).toEqual({ mode: "careful", phase: "plan", capped: true });
    expect(resolvePresetMode("migration", "plan")).toEqual({ mode: "plan", phase: "plan", capped: true });
    expect(resolvePresetMode("migration", "ultra")).toEqual({ mode: "ultra", phase: "plan", capped: false });
    // `/audit` is read-only: it is a plan, and it never widens the current mode.
    expect(resolvePresetMode("audit", "smart")).toEqual({ mode: "plan", phase: "plan", capped: false });
    // `/bugfix` and `/refactor` plan first and keep «ask before changes».
    expect(resolvePresetMode("bugfix", "careful")).toEqual({ mode: "careful", phase: "plan", capped: false });
    // under full access `/refactor` narrows to «ask before changes» (not capped: it never widens)
    expect(resolvePresetMode("refactor", "ultra")).toEqual({ mode: "careful", phase: "plan", capped: false });
    // `/custom` keeps the owner's mode exactly as chosen.
    expect(resolvePresetMode("custom", "smart")).toEqual({ mode: "smart", phase: "build", capped: false });
  });
});
