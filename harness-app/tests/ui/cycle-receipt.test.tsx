// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { newRealRun, projectCycleEvent, realCycleReducer } from "../../src/renderer/cycle/reducer";
import CycleFeed from "../../src/renderer/shell/CycleFeed";

afterEach(cleanup);

it.each(["live", "reopened"])("keeps failed and skipped checks visible even if the assistant claims success (%s)", source => {
  const terminal = {
    event: "finished", seq: 1, stop_reason: "verification_failed", exit_code: 1, partial: true,
    summary: "Looks good", limitations: "Extra checks skipped",
    evidence: [{ check_id: "test_calc", status: "real_fail", exit_code: 1, error_code: "exit_1" }],
    not_checked: ["integration"],
  };
  const run = source === "live" ? projectCycleEvent(newRealRun("c-one", "folder", "price"), terminal)
    : realCycleReducer([], { type: "statuses", rows: [{ ...terminal, cycle: "c-one", folderId: "folder", folderName: "price", state: "stopped", last_seq: 1 }] })[0]!;
  run.cycleDiff = [{ path: "calc.py", status: "modified" }];
  const openFiles = vi.fn();
  render(<LanguageProvider><CycleFeed run={run} language="en" openFiles={openFiles} openPlan={vi.fn()} openSubagent={vi.fn()} /></LanguageProvider>);
  const receipt = screen.getByRole("region", { name: "Run receipt" });
  for (const part of ["price", "calc.py", "test_calc", "exit 1", "integration", "Extra checks skipped"]) {
    expect(receipt.textContent).toContain(part);
  }
  fireEvent.click(within(receipt).getByRole("button", { name: "1 file changed" }));
  expect(openFiles).toHaveBeenCalledTimes(1);
});
