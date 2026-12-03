// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { CycleProvider } from "../../src/renderer/cycle/store";
import EngineBadge from "../../src/renderer/cycle/components/EngineBadge";

afterEach(cleanup);

describe("Offline & fake-vs-local distinction", () => {
  it("renders distinct Fake core / Local engine badge alongside Network: denied", () => {
    const r1 = render(
      <LanguageProvider>
        <CycleProvider initialEngineMode="fake">
          <EngineBadge />
        </CycleProvider>
      </LanguageProvider>,
    );
    expect(screen.getByText("Fake core")).toBeTruthy();
    expect(screen.getByText("Network: denied")).toBeTruthy();
    r1.unmount();

    render(
      <LanguageProvider>
        <CycleProvider initialEngineMode="real">
          <EngineBadge />
        </CycleProvider>
      </LanguageProvider>,
    );
    expect(screen.getByText("Local engine")).toBeTruthy();
    expect(screen.getByText("Network: denied")).toBeTruthy();
  });
});
