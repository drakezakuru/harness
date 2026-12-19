// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider } from "../../src/renderer/cycle/store";
import StatusCard from "../../src/renderer/cycle/components/StatusCard";

afterEach(cleanup);

describe("Cycle Subagent rows", () => {
  it("renders Running/Ended states and enforces 44px min-height for touch/narrow viewports", async () => {
    const transport = new FakeCycleTransport();
    transport.startCycle({
      cycleId: "c-sa",
      folderId: "f-sa",
      folderToken: "sha256:sa",
      folderName: "sa-repo",
      launch: { text: "Check subagent row layout", approval: "careful", phase: "build", budget: { seconds: 600 }, project: null },
    });

    const { container } = render(
      <LanguageProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake">
          <StatusCard />
        </CycleProvider>
      </LanguageProvider>,
    );

    expect(screen.getByText(/Running · Analyze:/)).toBeTruthy();
    expect(container.querySelector(".cy-subagent-row")).toBeTruthy();
    const stylesheet = resolve("src/renderer/cycle/components/status-card.css");
    expect(readFileSync(stylesheet, "utf8")).toMatch(/\.cy-subagent-row\s*\{[^}]*min-height:\s*44px\b/);

    transport.stop("c-sa", "graceful");
    await waitFor(() => expect(screen.getByText(/Ended · Analyze:/)).toBeTruthy());
  });
});
