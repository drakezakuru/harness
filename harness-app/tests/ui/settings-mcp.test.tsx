// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import McpSection from "../../src/renderer/settings/McpSection";

afterEach(cleanup);

describe("Settings McpSection", () => {
  it("identifies stdio as the only tool transport without offering to probe a local process", () => {
    render(
      <LanguageProvider>
        <McpSection />
      </LanguageProvider>,
    );

    expect(screen.getByText(/Only stdio can run MCP tools/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Enable" }));
    expect(screen.getByRole("button", { name: "Enabled" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /connection/i })).toBeNull();
  });
});
