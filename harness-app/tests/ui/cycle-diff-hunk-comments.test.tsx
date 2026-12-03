// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider } from "../../src/renderer/cycle/store";
import DiffHunkComments from "../../src/renderer/cycle/components/DiffHunkComments";

afterEach(cleanup);

describe("DiffHunkComments", () => {
  it("builds STEER_HEADER payload without raw diff body, handles Esc cancel and Enter submit", () => {
    const transport = new FakeCycleTransport();
    transport.startCycle({
      cycleId: "c-hunk",
      folderId: "f-hunk",
      folderToken: "sha256:hunk",
      folderName: "hunk-repo",
      draft: {
        goal: "Inspect diff",
        preset: "custom",
        role: "reviewer",
        permission: "ask",
        planBeforeEdit: false,
        deadlineKind: "minutes",
        deadlineMinutes: 10,
        network: "denied",
        usageTracked: false,
        overrideBadge: false,
      },
    });
    const onSteered = vi.fn();

    render(
      <LanguageProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake">
          <DiffHunkComments relPath="src/auth.ts" lineNumber={42} onSteered={onSteered} />
        </CycleProvider>
      </LanguageProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Comment src/auth.ts:42" }));
    const input = screen.getByLabelText("Hunk comment for src/auth.ts:42") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "Draft" } });
    fireEvent.keyDown(input, { key: "Escape" });
    expect(screen.queryByLabelText("Hunk comment for src/auth.ts:42")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Comment src/auth.ts:42" }));
    const input2 = screen.getByLabelText("Hunk comment for src/auth.ts:42");
    fireEvent.change(input2, { target: { value: "Validate null token" } });
    fireEvent.keyDown(input2, { key: "Enter" });

    expect(onSteered).toHaveBeenCalledOnce();
    const payload = onSteered.mock.calls[0]![0] as { text: string };
    expect(payload.text).toContain("STEER_HEADER ref=src/auth.ts:42");
    expect(payload.text).not.toContain("@@");
  });
});
