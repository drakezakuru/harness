// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import {
  APPROVAL_MODES,
  CYCLE_PHASES,
  engineApprovalForLaunch,
  isApprovalMode,
  parseApprovalMode,
  permissionForLaunch,
} from "../../src/shared/cycle-launch";
import { ENGINE_MODE, PERMISSION_MODES, parsePermissionMode, permissionLabel } from "../../src/shared/permissions";
import { ACCESS_MODES, launchForMode, modeRisk } from "../../src/renderer/shell/feedModel";


describe("Access modes of the composer → contract 4 (W046-06, W046-07)", () => {
  it("keeps the canonical wire enums and rejects `never` on every path", () => {
    expect(PERMISSION_MODES).toEqual(["read_only", "ask", "full"]);
    expect(ENGINE_MODE).toEqual({ read_only: "careful", ask: "careful", full: "ultra" });
    expect(() => parsePermissionMode("never")).toThrow(/permission must be one of read_only, ask, full/);
    expect(APPROVAL_MODES).toEqual(["careful", "smart", "ultra", "always"]);
    expect(CYCLE_PHASES).toEqual(["plan", "build"]);
    expect(isApprovalMode("never")).toBe(false);
    expect(() => parseApprovalMode("never")).toThrow(/approval must be one of careful, smart, ultra, always/);
    expect(permissionLabel("read_only", "ru")).toBe("только чтение (read-only)");
  });

  it("offers exactly the four owner-facing modes and never `never`", () => {
    expect(ACCESS_MODES).toEqual(["plan", "careful", "smart", "ultra"]);
    expect(ACCESS_MODES.map(modeRisk)).toEqual(["none", "none", "mid", "hi"]);
    expect(launchForMode("plan")).toEqual({ approval: "careful", phase: "plan" });
    expect(launchForMode("careful")).toEqual({ approval: "careful", phase: "build" });
    expect(launchForMode("smart")).toEqual({ approval: "smart", phase: "build" });
    expect(launchForMode("ultra")).toEqual({ approval: "ultra", phase: "build" });
  });

  it("does not lower the permission of a plan launch: approve can start the build (owner decision 2026-12-19)", () => {
    expect(permissionForLaunch({ approval: "careful", phase: "plan" })).toBe("ask");
    expect(permissionForLaunch({ approval: "smart", phase: "plan" })).toBe("ask");
    expect(permissionForLaunch({ approval: "ultra", phase: "plan" })).toBe("full");
    expect(engineApprovalForLaunch({ approval: "smart", phase: "plan" })).toBe("smart");
  });
});
