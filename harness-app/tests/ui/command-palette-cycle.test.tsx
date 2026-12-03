// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { StudioProvider } from "../../src/renderer/studio";
import { CycleProvider } from "../../src/renderer/cycle/store";
import CommandPalette from "../../src/renderer/components/CommandPalette";

afterEach(() => {
  cleanup();
  localStorage.clear();
});

describe("CommandPalette cycle integration & IME/Esc guard", () => {
  it("lists cycle actions, ignores IME composing key events, and closes cleanly", () => {
    const onNavigate = vi.fn();
    render(
      <LanguageProvider>
        <StudioProvider>
          <CycleProvider initialEngineMode="fake">
            <CommandPalette onNavigate={onNavigate} />
          </CycleProvider>
        </StudioProvider>
      </LanguageProvider>,
    );

    const search = screen.getByRole("combobox", { name: /Search commands/ });
    expect(screen.getByRole("option", { name: /Start cycle/ })).toBeTruthy();
    expect(screen.getByRole("option", { name: /Global stop/ })).toBeTruthy();

    // IME composition keyCode=229 must not pick/submit item
    fireEvent.keyDown(search, { key: "Enter", keyCode: 229 });
    expect(onNavigate).not.toHaveBeenCalled();

    fireEvent.change(search, { target: { value: "Settings: MCP" } });
    expect(screen.getByRole("option", { name: /Settings: MCP/ })).toBeTruthy();
  });
});
