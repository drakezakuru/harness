// @vitest-environment jsdom
// W046-07 / v0.1.5.0 W4: FullAccessModal is a real window modal with a viewport scrim,
// contained Tab/Shift+Tab cycle, Escape via the shared layer stack, unchanged risk gating
// and focus restoration to the invoking access-mode chip.
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import FullAccessModal from "../../src/renderer/shell/FullAccessModal";
import { EscapeLayerProvider } from "../../src/renderer/shell/escapeLayers";

afterEach(cleanup);

describe("FullAccessModal (W046-07 keyboard and modal containment)", () => {
  it("renders as a portaled native dialog with a viewport scrim and unchanged risk gating", () => {
    const onConfirm = vi.fn();
    const onCancel = vi.fn();
    function Host() {
      const [open, setOpen] = useState(true);
      return (
        <EscapeLayerProvider>
          <FullAccessModal
            open={open}
            onConfirm={() => { onConfirm(); setOpen(false); }}
            onCancel={() => { onCancel(); setOpen(false); }}
          />
        </EscapeLayerProvider>
      );
    }
    render(<Host />);

    const dialog = screen.getByRole("dialog", { name: "Enable full access?" });
    expect(dialog.tagName).toBe("DIALOG");
    expect((dialog as HTMLDialogElement).open).toBe(true);
    expect(dialog.getAttribute("aria-modal")).toBe("true");
    // The modal is portaled to the document body, not nested in the composer box.
    expect(dialog.parentElement).toBe(document.body);
    expect(dialog.closest(".hc-composer-wrap")).toBeNull();
    expect(screen.getAllByRole("dialog")).toHaveLength(1);

    const scrim = screen.getByTestId("full-access-scrim");
    expect(scrim.parentElement).toBe(dialog);
    expect(scrim.classList.contains("sq-scrim")).toBe(true);
    expect(dialog.contains(document.activeElement)).toBe(true);
    expect(document.activeElement).toBe(dialog.querySelector(".sq-modal"));

    expect(within(dialog).getAllByRole("listitem")).toHaveLength(3);
    expect(within(dialog).getByRole("note").textContent).toMatch(/hard floor/i);
    expect(dialog.textContent).not.toMatch(/\bnever\b/i);

    const checkbox = within(dialog).getByRole("checkbox") as HTMLInputElement;
    const cancel = within(dialog).getByRole("button", { name: "Cancel" }) as HTMLButtonElement;
    const enable = within(dialog).getByRole("button", { name: "Enable" }) as HTMLButtonElement;
    expect(checkbox.checked).toBe(false);
    expect(enable).toBeTruthy();
    expect(enable.disabled).toBe(true);
    expect(cancel.disabled).toBe(false);

    fireEvent.click(enable);
    expect(onConfirm).not.toHaveBeenCalled();
    fireEvent.click(checkbox);
    expect(checkbox.checked).toBe(true);
    expect(enable.disabled).toBe(false);
    fireEvent.click(enable);
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expect(onCancel).not.toHaveBeenCalled();
  });

  it("cycles Tab and Shift+Tab through the dialog controls and honors disabled Enable", () => {
    render(
      <EscapeLayerProvider>
        <FullAccessModal open onConfirm={vi.fn()} onCancel={vi.fn()} />
      </EscapeLayerProvider>,
    );
    const dialog = screen.getByRole("dialog", { name: "Enable full access?" });
    const card = dialog.querySelector(".sq-modal") as HTMLElement;
    const checkbox = within(dialog).getByRole("checkbox") as HTMLInputElement;
    const cancel = within(dialog).getByRole("button", { name: "Cancel" });
    const enable = within(dialog).getByRole("button", { name: "Enable" }) as HTMLButtonElement;
    const press = (key: "Tab", shiftKey = false) => fireEvent.keyDown(document.activeElement!, { key, shiftKey });

    expect(document.activeElement).toBe(card);
    press("Tab");
    expect(document.activeElement).toBe(checkbox);
    press("Tab", true);
    expect(document.activeElement).toBe(cancel);
    press("Tab", true);
    expect(document.activeElement).toBe(checkbox);
    press("Tab");
    expect(document.activeElement).toBe(cancel);
    press("Tab");
    expect(document.activeElement).toBe(checkbox);

    fireEvent.click(checkbox);
    expect(enable.disabled).toBe(false);
    press("Tab");
    expect(document.activeElement).toBe(cancel);
    press("Tab");
    expect(document.activeElement).toBe(enable);
    press("Tab");
    expect(document.activeElement).toBe(checkbox);
    press("Tab", true);
    expect(document.activeElement).toBe(enable);
    press("Tab", true);
    expect(document.activeElement).toBe(cancel);
    press("Tab", true);
    expect(document.activeElement).toBe(checkbox);

    // Focus on the non-control card is pulled into the cycle in both directions.
    card.focus();
    press("Tab", true);
    expect(document.activeElement).toBe(enable);
    card.focus();
    press("Tab");
    expect(document.activeElement).toBe(checkbox);

    // Unchecking disables Enable again and removes it from the cycle.
    fireEvent.click(checkbox);
    expect(enable.disabled).toBe(true);
    checkbox.focus();
    press("Tab");
    expect(document.activeElement).toBe(cancel);
    press("Tab");
    expect(document.activeElement).toBe(checkbox);
    press("Tab", true);
    expect(document.activeElement).toBe(cancel);
    expect(dialog.contains(document.activeElement)).toBe(true);
  });

  it("restores focus to the invoking mode chip on Cancel/Escape and resets the acknowledgement", () => {
    const onConfirm = vi.fn();
    function Host() {
      const [open, setOpen] = useState(false);
      const [mode, setMode] = useState("smart");
      return (
        <EscapeLayerProvider>
          <div className="hc-composer-wrap">
            <div className="hc-popover-anchor">
              <button type="button" className="sq-chip hc-chip-mode" data-mode={mode} aria-label={`Access mode: ${mode}`}>mode</button>
              {!open && (
                <div className="hc-mode-menu" role="menu">
                  <button type="button" role="menuitemradio" onClick={() => setOpen(true)}>Full access</button>
                </div>
              )}
            </div>
          </div>
          <FullAccessModal
            open={open}
            returnFocus={null}
            onConfirm={() => { onConfirm(); setMode("ultra"); setOpen(false); }}
            onCancel={() => setOpen(false)}
          />
        </EscapeLayerProvider>
      );
    }
    render(<Host />);
    const chip = screen.getByRole("button", { name: "Access mode: smart" });
    const openModal = () => {
      const item = screen.getByRole("menuitemradio", { name: "Full access" });
      item.focus();
      fireEvent.click(item);
    };

    openModal();
    let dialog = screen.getByRole("dialog", { name: "Enable full access?" });
    // The menu entry is gone; restore must land on the persistent mode chip.
    expect(screen.queryByRole("menuitemradio", { name: "Full access" })).toBeNull();
    const firstCheckbox = within(dialog).getByRole("checkbox") as HTMLInputElement;
    fireEvent.click(firstCheckbox);
    expect(firstCheckbox.checked).toBe(true);
    const cancelButton = within(dialog).getByRole("button", { name: "Cancel" }) as HTMLButtonElement;
    fireEvent.click(cancelButton);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(chip);
    expect(chip.getAttribute("data-mode")).toBe("smart");

    openModal();
    dialog = screen.getByRole("dialog", { name: "Enable full access?" });
    expect((within(dialog).getByRole("checkbox") as HTMLInputElement).checked).toBe(false);
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(chip);
    expect(chip.getAttribute("data-mode")).toBe("smart");

    openModal();
    dialog = screen.getByRole("dialog", { name: "Enable full access?" });
    const reopenedCheckbox = within(dialog).getByRole("checkbox") as HTMLInputElement;
    const enableButton = within(dialog).getByRole("button", { name: "Enable" }) as HTMLButtonElement;
    expect(enableButton.disabled).toBe(true);
    fireEvent.click(reopenedCheckbox);
    expect(enableButton.disabled).toBe(false);
    fireEvent.click(enableButton);
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(chip.getAttribute("data-mode")).toBe("ultra");
    expect(document.activeElement).toBe(chip);
  });

  it("uses the existing escape layer and restores an external opener", () => {
    const onCancel = vi.fn();
    function Host() {
      const [open, setOpen] = useState(false);
      return (
        <EscapeLayerProvider>
          <button type="button" onClick={() => setOpen(true)}>Open full access</button>
          <FullAccessModal
            open={open}
            onConfirm={vi.fn()}
            onCancel={() => { onCancel(); setOpen(false); }}
          />
        </EscapeLayerProvider>
      );
    }
    render(<Host />);
    const opener = screen.getByRole("button", { name: "Open full access" });
    opener.focus();
    fireEvent.click(opener);
    expect(screen.getByRole("dialog", { name: "Enable full access?" })).toBeTruthy();
    expect(document.activeElement).toBe(screen.getByRole("dialog").querySelector(".sq-modal"));

    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(opener);
  });
});
