// @vitest-environment jsdom
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider } from "../../src/renderer/cycle/store";
import GlobalCycleRail from "../../src/renderer/cycle/components/GlobalCycleRail";

afterEach(() => { cleanup(); localStorage.clear(); });

it("P020 shows three unique tasks, one pending decision and two readable receipts", () => {
  const transport = new FakeCycleTransport();
  for (const [cycle, folder, goal] of [["c-question", "alpha", "Resolve alpha decision"], ["c-done", "beta", "Inspect beta"], ["c-error", "gamma", "Check gamma"]]) {
    transport.startCycle({ cycleId: cycle!, folderId: `folder-${folder}`, folderToken: `sha256:${folder}`, folderName: folder!,
      launch: { text: goal!, approval: "careful", phase: "build", project: null } });
  }
  transport.pushQuestion("c-question", { question_id: "q-pending", text: "Which fixture branch?", step: 1, branch: "main", source: "root" });
  transport.complete("c-done");
  transport.simulateCrash("c-error");
  render(<LanguageProvider><CycleProvider fakeTransport={transport} initialEngineMode="fake"><GlobalCycleRail /></CycleProvider></LanguageProvider>);
  const list = screen.getByRole("complementary", { name: "Active cycles across folders" });
  const rows = within(list).getAllByRole("listitem");
  expect(rows).toHaveLength(3);
  expect(new Set(rows.map(row => row.getAttribute("data-cycle"))).size).toBe(3);
  expect(rows[0]!.textContent).toContain("Which fixture branch?");
  expect(rows[0]!.textContent).toContain("Resolve alpha decision");
  const receipts = within(list).getAllByRole("region", { name: /Task receipt/ });
  expect(receipts).toHaveLength(2);
  expect(within(list).getByRole("region", { name: "Task receipt: beta" }).textContent).toContain("finish");
  expect(within(list).getByRole("region", { name: "Task receipt: gamma" }).textContent).toContain("crash");
});
