// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import StudioShell from "../../src/renderer/shell/StudioShell";
import { StudioProvider } from "../../src/renderer/studio";
import { saveNote } from "./composerNote";

afterEach(() => { cleanup(); localStorage.clear(); });

it("can dismiss the palette immediately while its chunk is loading", () => {
  render(<StudioProvider><StudioShell /></StudioProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Hide navigation" }));
  const opener = screen.getByRole("button", { name: /Search commands/ });
  opener.focus();
  fireEvent.click(opener);
  fireEvent.keyDown(document.activeElement ?? opener, { key: "Escape" });
  expect(screen.queryByRole("dialog", { name: "Command Palette" })).toBeNull();
  expect(document.activeElement).toBe(opener);
});

function setup() {
  render(<StudioProvider><StudioShell /></StudioProvider>);
  const editor = screen.getByRole("textbox", { name: "Message" });
  saveNote("New thread notes", editor);
  const threadName = /^New thread notes(?: · In progress)?$/;
  fireEvent.click(screen.getByRole("button", { name: "Hide navigation" }));
  async function open() {
    const opener = screen.getByRole("button", { name: /Search commands/ });
    opener.focus();
    fireEvent.click(opener);
    const dialog = await screen.findByRole("dialog", { name: "Command Palette" });
    const input = within(dialog).getByRole("combobox", { name: "Search commands, projects and threads" });
    const results = within(dialog).getByRole("listbox", { name: "Search results" });
    expect(input.getAttribute("aria-controls")).toBe(results.id);
    fireEvent.change(input, { target: { value: " nEw   THRead " } });
    const options = within(results);
    expect(options.getAllByRole("option")).toHaveLength(2);
    return { opener, dialog, input, command: options.getByRole("option", { name: /^New thread\s*Ctrl\+N$/ }),
      thread: options.getByRole("option", { name: /^New thread notes\s*Thread$/ }) };
  }
  return { open, threadName };
}

function expectActive(input: HTMLElement, option: HTMLElement) {
  expect(document.activeElement).toBe(input);
  expect(input.getAttribute("aria-activedescendant")).toBe(option.id);
  expect(option.getAttribute("aria-selected")).toBe("true");
}

it("filters commands and threads, wraps the active option, and runs only the chosen entry", async () => {
  const { open, threadName } = setup();
  const first = await open();
  expectActive(first.input, first.command);
  fireEvent.keyDown(first.input, { key: "Enter" });
  expect(first.dialog.isConnected).toBe(false);
  expect(document.activeElement).toBe(first.opener);
  fireEvent.click(screen.getByRole("button", { name: "Open navigation" }));
  expect(screen.getByRole("button", { name: threadName }).getAttribute("aria-current")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Hide navigation" }));

  const { opener, dialog, input, command, thread } = await open();
  fireEvent.keyDown(input, { key: "ArrowUp" });
  expectActive(input, thread);
  fireEvent.keyDown(input, { key: "ArrowDown" });
  expectActive(input, command);
  fireEvent.keyDown(input, { key: "ArrowDown" });
  expectActive(input, thread);
  fireEvent.keyDown(input, { key: "Enter" });
  expect(dialog.isConnected).toBe(false);
  expect(document.activeElement).toBe(opener);
  fireEvent.click(screen.getByRole("button", { name: "Open navigation" }));
  expect(screen.getByRole("button", { name: threadName }).getAttribute("aria-current")).toBe("page");
});

it.each(["Enter", "Escape", "ArrowDown", "ArrowUp"])("leaves IME %s to the candidate picker", async key => {
  const { open, threadName } = setup();
  const { opener, dialog, input, command } = await open();
  for (const ime of [{ isComposing: true }, { isComposing: false, keyCode: 229 }]) {
    const unhandled = fireEvent.keyDown(input, { key, ...ime });
    expect(dialog.isConnected).toBe(true);
    expectActive(input, command);
    expect(unhandled).toBe(true);
  }
  fireEvent.keyDown(input, { key: "Escape" });
  expect(dialog.isConnected).toBe(false);
  expect(document.activeElement).toBe(opener);
  fireEvent.click(screen.getByRole("button", { name: "Open navigation" }));
  expect(screen.getByRole("button", { name: threadName }).getAttribute("aria-current")).toBe("page");
});
