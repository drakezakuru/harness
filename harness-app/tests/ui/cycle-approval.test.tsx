// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider } from "../../src/renderer/cycle/store";
import PermissionCard from "../../src/renderer/cycle/components/PermissionCard";

afterEach(cleanup);

function makePermissionTransport(risk: "low" | "high") {
  const transport = new FakeCycleTransport();
  transport.startCycle({
    cycleId: `c-p-${risk}`,
    folderId: `f-${risk}`,
    folderToken: `sha256:${risk}`,
    folderName: "perm-repo",
    draft: {
      goal: "Approve tool",
      preset: "custom",
      role: "lead",
      permission: "ask",
      planBeforeEdit: false,
      deadlineKind: "minutes",
      deadlineMinutes: 10,
      network: "denied",
      usageTracked: false,
      overrideBadge: false,
    },
    scenario: { emitPermission: true, permissionRisk: risk },
  });
  return transport;
}

describe("PermissionCard 4-scope approval", () => {
  it("shows all 4 scopes for low/medium risk and accepts denial note", async () => {
    const transport = makePermissionTransport("low");
    render(
      <LanguageProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake">
          <PermissionCard />
        </CycleProvider>
      </LanguageProvider>,
    );

    expect(screen.getByRole("button", { name: "Allow once" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Allow session" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Allow project (7d)" })).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Denial note"), { target: { value: "Not needed yet" } });
    fireEvent.click(screen.getByRole("button", { name: "Deny" }));

    await waitFor(() => expect(transport.listAll()[0]?.state).toBe("running"));
    expect(transport.listAll()[0]?.steps.at(-1)?.note).toBe("deny: Not needed yet");
  });

  it("hides persistent scopes for high-risk permissions", () => {
    const transport = makePermissionTransport("high");
    render(
      <LanguageProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake">
          <PermissionCard />
        </CycleProvider>
      </LanguageProvider>,
    );

    expect(screen.getByRole("button", { name: "Allow once" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Deny" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Allow session" })).toBeNull();
    expect(screen.queryByRole("button", { name: /Allow project/ })).toBeNull();
    expect(screen.getByRole("note").textContent).toMatch(/high-risk/);
  });
});
