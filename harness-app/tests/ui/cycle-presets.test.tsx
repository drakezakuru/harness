// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { CYCLE_PRESETS, applyPresetWithMonotonicity } from "../../src/renderer/cycle/presets";
import { CycleProvider, useCycle } from "../../src/renderer/cycle/store";
import StartCard from "../../src/renderer/cycle/components/StartCard";

afterEach(cleanup);

function PresetHarness() {
  const { openStartCard } = useCycle();
  return (
    <div>
      <button type="button" onClick={() => openStartCard({ currentPermission: "read_only" })}>
        Open read-only
      </button>
      <StartCard folderId="f-pre" folderName="pre-repo" currentPermission="read_only" />
    </div>
  );
}

describe("Cycle presets & monotonicity", () => {
  it("defines 5 canonical presets and preserves permission monotonicity (never widens read_only)", () => {
    expect(CYCLE_PRESETS.map((p) => p.id)).toEqual(["custom", "bugfix", "refactor", "audit", "migration"]);
    const capped = applyPresetWithMonotonicity("bugfix", "read_only");
    expect(capped.permission).toBe("read_only");
    expect(capped.overrideBadge).toBe(true);

    const wider = applyPresetWithMonotonicity("audit", "full");
    expect(wider.permission).toBe("read_only");
    expect(wider.overrideBadge).toBe(false);

    const bugfix = applyPresetWithMonotonicity("bugfix", "full");
    expect(bugfix.planBeforeEdit).toBe(true);
  });

  it("renders override badge in StartCard when preset mode is capped or user overrides permission", () => {
    render(
      <LanguageProvider>
        <CycleProvider initialEngineMode="fake">
          <PresetHarness />
        </CycleProvider>
      </LanguageProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Open read-only" }));
    fireEvent.change(screen.getByLabelText("Preset"), { target: { value: "migration" } });
    expect((screen.getByLabelText("Cycle permission mode") as HTMLSelectElement).value).toBe("read_only");
    expect(screen.getByTestId("preset-override-badge")).toBeTruthy();
  });
});
