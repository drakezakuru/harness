// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import {
  ENGINE_MODE,
  PERMISSION_MODES,
  parsePermissionMode,
  permissionLabel,
} from "../../src/shared/permissions";
import { LanguageProvider, useI18n } from "../../src/renderer/i18n";
import { CycleProvider, useCycle } from "../../src/renderer/cycle/store";
import StartCard from "../../src/renderer/cycle/components/StartCard";

afterEach(cleanup);

function PermHarness() {
  const { openStartCard } = useCycle();
  const { setLanguage } = useI18n();
  return (
    <div>
      <button type="button" onClick={() => openStartCard()}>
        Open
      </button>
      <button type="button" onClick={() => setLanguage("ru")}>
        Switch RU
      </button>
      <StartCard folderId="f-perm" folderName="perm-repo" />
    </div>
  );
}

describe("Permissions enum & RU/EN selector", () => {
  it("preserves canonical wire enum values across EN/RU switch and rejects never", () => {
    expect(PERMISSION_MODES).toEqual(["read_only", "ask", "full"]);
    expect(ENGINE_MODE).toEqual({ read_only: "careful", ask: "careful", full: "ultra" });
    expect(() => parsePermissionMode("never")).toThrow(/permission must be one of read_only, ask, full/);

    render(
      <LanguageProvider>
        <CycleProvider initialEngineMode="fake">
          <PermHarness />
        </CycleProvider>
      </LanguageProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Open" }));
    const select = screen.getByLabelText("Cycle permission mode") as HTMLSelectElement;
    expect([...select.options].map((o) => o.value)).toEqual(["read_only", "ask", "full"]);
    expect(permissionLabel("read_only", "en")).toBe("read-only");

    fireEvent.change(select, { target: { value: "read_only" } });
    fireEvent.click(screen.getByRole("button", { name: "Switch RU" }));

    const ruSelect = screen.getByLabelText("Режим разрешений цикла") as HTMLSelectElement;
    expect(ruSelect.value).toBe("read_only");
    expect(permissionLabel("read_only", "ru")).toBe("только чтение (read-only)");
  });
});
