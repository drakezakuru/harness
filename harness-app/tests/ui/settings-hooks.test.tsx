// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import HooksSection, { LIFECYCLE_HOOK_EVENTS } from "../../src/renderer/settings/HooksSection";

afterEach(cleanup);

describe("Settings HooksSection", () => {
  it("lists 12 canonical lifecycle events cue and toggles hook sha256 trust confirmation", () => {
    expect(LIFECYCLE_HOOK_EVENTS).toHaveLength(12);
    render(
      <LanguageProvider>
        <HooksSection />
      </LanguageProvider>,
    );

    expect(screen.getByText("PreToolUse")).toBeTruthy();
    expect(screen.getByText(/fail-closed timeout\/error blocking/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Trust sha256" }));
    expect(screen.getByRole("button", { name: "Trusted hook" })).toBeTruthy();
  });
});
