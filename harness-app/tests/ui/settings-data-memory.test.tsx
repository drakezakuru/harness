// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { StudioProvider } from "../../src/renderer/studio";
import DataMemorySection from "../../src/renderer/settings/DataMemorySection";

afterEach(() => {
  cleanup();
  localStorage.clear();
});

describe("Settings DataMemorySection", () => {
  it("shows quote-verified project memory facts, lets owner remove them, and exports redacted diagnostics", async () => {
    const onExport = vi.fn();
    render(
      <LanguageProvider>
        <StudioProvider>
          <DataMemorySection onExportDiagnostics={onExport} />
        </StudioProvider>
      </LanguageProvider>,
    );

    expect(screen.getByText("test-runner")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Create diagnostics bundle" }));
    await waitFor(() => expect(onExport).toHaveBeenCalledOnce());
    expect(screen.getByRole("status").textContent).toMatch(/Redacted diagnostics bundle ready/);

    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    expect(screen.getByText("No project memory facts saved.")).toBeTruthy();
  });
});
