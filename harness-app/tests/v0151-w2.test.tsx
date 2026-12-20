// @vitest-environment jsdom
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { LanguageProvider } from "../src/renderer/i18n";
import { ComposerModelPopover } from "../src/renderer/shell/ComposerModelPopover";
import { CodeReviewPanel, buildFixPrompt } from "../src/renderer/shell/CodeReviewPanel";
import { shouldSendOnKeyDown } from "../src/renderer/shell/workProfiles";
import { shouldNotifyTransition } from "../src/renderer/shell/attentionNotify";

describe("v0.1.5.1 W2 Desktop UX integrations", () => {
  it("renders unified Model Picker with Favorites, Recent, Catalog and reasoning effort", () => {
    const onToggleFavorite = vi.fn();
    const onChangeEffort = vi.fn();
    const onPickModel = vi.fn();

    render(
      <LanguageProvider>
        <ComposerModelPopover
          model="m-fav"
          profiles={[{ id: "local", label: "Local", url: "", kind: "local" }]}
          activeProfileId="local"
          filteredModels={["m-fav", "m-rec", "m-cat"]}
          modelQuery=""
          favorites={["m-fav"]}
          recent={["m-rec"]}
          reasoningEffort="medium"
          onToggleFavorite={onToggleFavorite}
          onChangeEffort={onChangeEffort}
          onSelectProfile={() => {}}
          onQueryChange={() => {}}
          onPickModel={onPickModel}
          onManageModels={() => {}}
        />
      </LanguageProvider>,
    );

    expect(screen.getByText("Favorites")).toBeTruthy();
    expect(screen.getByText("Recent")).toBeTruthy();
    expect(screen.getByText("Catalog")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "high" }));
    expect(onChangeEffort).toHaveBeenCalledWith("high");

    const favButtons = screen.getAllByRole("button", { name: /favorites/i });
    fireEvent.click(favButtons[0]!);
    expect(onToggleFavorite).toHaveBeenCalledWith("m-fav");
  });

  it("filters CodeReviewPanel by lens and builds 1-click fix prompt", () => {
    const onFixSelected = vi.fn();
    const findings = [
      { id: "1", tag: "security" as const, path: "auth.py", message: "missing check" },
      { id: "2", tag: "bug" as const, path: "app.py", message: "off by one" },
    ];

    render(
      <LanguageProvider>
        <CodeReviewPanel findings={findings} onFixSelected={onFixSelected} />
      </LanguageProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Security" }));
    expect(screen.getByText("missing check")).toBeTruthy();
    expect(screen.queryByText("off by one")).toBeNull();

    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: /Fix selected \(1\)/ }));
    expect(onFixSelected).toHaveBeenCalledTimes(1);
    expect(buildFixPrompt([findings[0]!])).toContain("auth.py");
  });

  it("handles Enter vs Mod+Enter send shortcut modes", () => {
    expect(shouldSendOnKeyDown({ key: "Enter", shiftKey: false, metaKey: false, ctrlKey: false }, "enter")).toBe(true);
    expect(shouldSendOnKeyDown({ key: "Enter", shiftKey: false, metaKey: false, ctrlKey: false }, "mod_enter")).toBe(false);
    expect(shouldSendOnKeyDown({ key: "Enter", shiftKey: false, metaKey: false, ctrlKey: true }, "mod_enter")).toBe(true);
  });

  it("notifies only on attention state transitions", () => {
    expect(shouldNotifyTransition("running", "permission_ask")).toBe(true);
    expect(shouldNotifyTransition("permission_ask", "permission_ask")).toBe(false);
    expect(shouldNotifyTransition("running", "done")).toBe(true);
    expect(shouldNotifyTransition("running", "crash_recovery")).toBe(true);
  });
});
