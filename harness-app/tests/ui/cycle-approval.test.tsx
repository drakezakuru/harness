// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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
    launch: { text: "Approve tool", approval: "careful", phase: "build", budget: { seconds: 600 }, project: null },
    scenario: { emitPermission: true, permissionRisk: risk },
  });
  return transport;
}

const card = () => screen.getByRole("region", { name: "Permission request" });

describe("PermissionCard (decision card in the composer area, W046-09)", () => {
  it("shows all 4 scopes for low/medium risk; «what to do instead» is a denial with a note", async () => {
    const transport = makePermissionTransport("low");
    render(
      <LanguageProvider><CycleProvider fakeTransport={transport} initialEngineMode="fake"><PermissionCard /></CycleProvider></LanguageProvider>,
    );

    for (const name of [/^1\.\s*Allow$/, /^2\.\s*Allow edits in this folder/, /^3\.\s*Allow in this project/, /^4\.\s*Deny/]) {
      expect(within(card()).getByRole("radio", { name })).toBeTruthy();
    }
    expect(within(card()).getByRole("radio", { name: /^1\.\s*Allow$/ }).getAttribute("aria-checked")).toBe("true");
    // Nothing is sent before the owner confirms: the card only highlights the safest scope.
    expect(transport.listAll()[0]?.state).toBe("waiting_permission");

    fireEvent.change(screen.getByLabelText("Tell the model what to do instead…"), { target: { value: "Not needed yet" } });
    fireEvent.click(within(card()).getByRole("button", { name: "Allow" }));

    await waitFor(() => expect(transport.listAll()[0]?.state).toBe("running"));
    expect(transport.listAll()[0]?.steps.at(-1)?.note).toBe("deny: Not needed yet");
  });

  it("hides persistent scopes for high-risk permissions; Esc denies", async () => {
    const transport = makePermissionTransport("high");
    render(
      <LanguageProvider><CycleProvider fakeTransport={transport} initialEngineMode="fake"><PermissionCard /></CycleProvider></LanguageProvider>,
    );

    expect(within(card()).getByRole("radio", { name: /^1\.\s*Allow/ })).toBeTruthy();
    expect(within(card()).getByRole("radio", { name: /^2\.\s*Deny/ })).toBeTruthy();
    expect(screen.queryByRole("radio", { name: /Allow edits in this folder/ })).toBeNull();
    expect(screen.queryByRole("radio", { name: /Allow in this project/ })).toBeNull();
    expect(card().textContent).toMatch(/high-risk/);

    fireEvent.keyDown(card(), { key: "Escape" });
    await waitFor(() => expect(transport.listAll()[0]?.state).toBe("running"));
    expect(transport.listAll()[0]?.lastUserDecision).toEqual({ kind: "permission_denied", step: 2 });
  });
});
