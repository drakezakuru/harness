// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { CycleProvider, useCycle } from "../../src/renderer/cycle/store";
import StartCard from "../../src/renderer/cycle/components/StartCard";

afterEach(cleanup);

function RouterHarness() {
  const { openStartCard, draft } = useCycle();
  return (
    <div>
      <button type="button" onClick={() => openStartCard({ goal: "Harden login checks" })}>
        Open
      </button>
      <div data-testid="selected-role">{draft?.role ?? ""}</div>
      <StartCard
        folderId="f-rr"
        folderName="rr-repo"
        recommendedRoles={["security-auditor", "reviewer", "qa-engineer"]}
      />
    </div>
  );
}

describe("Cycle role router UI", () => {
  it("lists recommended local roles and updates selected role cleanly", () => {
    render(
      <LanguageProvider>
        <CycleProvider initialEngineMode="fake">
          <RouterHarness />
        </CycleProvider>
      </LanguageProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Open" }));
    const roleSelect = screen.getByLabelText("Cycle role") as HTMLSelectElement;
    expect([...roleSelect.options].map((o) => o.value)).toEqual(["security-auditor", "reviewer", "qa-engineer"]);
    fireEvent.change(roleSelect, { target: { value: "reviewer" } });
    expect(screen.getByTestId("selected-role").textContent).toBe("reviewer");
  });
});
