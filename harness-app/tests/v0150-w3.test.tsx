// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { parseUiCardPayload } from "../src/renderer/components/uiCardSchema";
import { sanitizeCardHtml } from "../src/renderer/components/cardHtml";
import UiCardBlock from "../src/renderer/components/UiCardBlock";
import { WORK_PROFILE_OPTIONS, shouldSendOnKeyDown } from "../src/renderer/shell/workProfiles";
import { shouldNotifyTransition } from "../src/renderer/shell/attentionNotify";
import { parseFileLineRef } from "../src/renderer/shell/fileLinks";
import SwarmMonitorCard from "../src/renderer/shell/SwarmMonitorCard";
import { LanguageProvider } from "../src/renderer/i18n";

describe("v0.1.5.0 W3 security & UX", () => {
  it("sanitizes XSS/script/svg/url payloads and rejects invalid ui_card schemas", () => {
    expect(parseUiCardPayload(null)).toBeNull();
    expect(parseUiCardPayload({ kind: "other", title: "x", summary: "y" })).toBeNull();
    expect(parseUiCardPayload({ kind: "interactive_card", title: "", summary: "y" })).toBeNull();
    expect(
      parseUiCardPayload({
        kind: "interactive_card",
        title: "Card",
        summary: "ok",
        actions: [{ id: "bad id with spaces", label: "Go", type: "prompt", payload: "" }],
      }),
    ).toBeNull();

    const parsed = parseUiCardPayload({
      kind: "interactive_card",
      title: "Build",
      summary: "Done",
      metrics: { steps: 3 },
      actions: [{ id: "open-1", label: "Open", type: "open_file", payload: "src/a.ts" }],
      html: `<p>ok</p><script>alert(1)</script><img src=x onerror=alert(2)><svg onload=alert(3)><a href="javascript:alert(4)">click</a>`,
    });
    expect(parsed).not.toBeNull();
    expect(parsed!.html).not.toContain("<script");
    expect(parsed!.html).not.toContain("onerror");
    expect(parsed!.html).not.toContain("<svg");
    expect(parsed!.html).not.toContain("javascript:");
    expect(sanitizeCardHtml("<p>safe</p><iframe src='https://evil.test'></iframe>")).toBe("<p>safe</p>");

    render(<UiCardBlock payload={parsed} />);
    expect(screen.getByText("Build")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Open" })).toBeTruthy();
  });

  it("supports all 4 work profiles and Enter vs Mod+Enter shortcuts", () => {
    expect(WORK_PROFILE_OPTIONS.map((p) => p.id)).toEqual([
      "flash",
      "cardinal",
      "persistent",
      "crash_test",
    ]);
    expect(shouldSendOnKeyDown({ key: "Enter", shiftKey: false, metaKey: false, ctrlKey: false }, "enter")).toBe(true);
    expect(shouldSendOnKeyDown({ key: "Enter", shiftKey: true, metaKey: false, ctrlKey: false }, "enter")).toBe(false);
    expect(shouldSendOnKeyDown({ key: "Enter", shiftKey: false, metaKey: false, ctrlKey: false }, "mod_enter")).toBe(false);
    expect(shouldSendOnKeyDown({ key: "Enter", shiftKey: false, metaKey: true, ctrlKey: false }, "mod_enter")).toBe(true);
    expect(shouldSendOnKeyDown({ key: "Enter", shiftKey: false, metaKey: false, ctrlKey: true }, "mod_enter")).toBe(true);
  });

  it("fires attention notifications only on relevant state transitions", () => {
    expect(shouldNotifyTransition("running", "permission_ask")).toBe(true);
    expect(shouldNotifyTransition("permission_ask", "permission_ask")).toBe(false);
    expect(shouldNotifyTransition("running", "blocked_host")).toBe(true);
    expect(shouldNotifyTransition("running", "hung")).toBe(true);
    expect(shouldNotifyTransition("running", "done")).toBe(true);
    expect(shouldNotifyTransition(null, "crash_recovery")).toBe(true);
    expect(shouldNotifyTransition("running", "waiting")).toBe(false);
  });

  it("parses only safe relative file/line references", () => {
    expect(parseFileLineRef("src/app.ts:42")).toEqual({ path: "src/app.ts", line: 42 });
    expect(parseFileLineRef("README.md")).toEqual({ path: "README.md" });
    expect(parseFileLineRef("../secret.env:1")).toBeNull();
    expect(parseFileLineRef("/etc/passwd")).toBeNull();
    expect(parseFileLineRef("https://evil.test/a.js:1")).toBeNull();
  });

  it("renders SwarmMonitorCard with hung alert, Reviewer notes, A20 metrics, and Follow toggle", () => {
    let toggled = 0;
    render(
      <LanguageProvider>
        <SwarmMonitorCard
          headline="Swarm active"
          workers={[
            { name: "worker-1", state: "working", elapsedSec: 12 },
            { name: "worker-2", state: "hung", elapsedSec: 640 },
          ]}
          reviewerNotes={[
            { id: "r1", tag: "security", path: "src/auth.ts", message: "Check CSRF token." },
          ]}
          metrics={{ runs: 2, acceptedPatches: 1, elapsedSec: 90, steps: 7 }}
          followAgent={false}
          onToggleFollow={() => { toggled += 1; }}
        />
      </LanguageProvider>,
    );
    expect(screen.getByRole("alert").textContent).toContain("1");
    expect(screen.getByText("Check CSRF token.")).toBeTruthy();
    expect(screen.getByLabelText(/A20/i).textContent).not.toMatch(/token/i);
    fireEvent.click(screen.getByRole("button", { name: /follow/i }));
    expect(toggled).toBe(1);
  });
});
