// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import App from "../../src/renderer/App";
import { saveNote } from "./composerNote";

const goal = () => screen.getByRole<HTMLInputElement>("textbox", { name: "Objective" });
const minutes = () => screen.getByRole<HTMLInputElement>("spinbutton", { name: "Duration (min)" });
function typeCommand(command: string) {
  const input = screen.getByRole("textbox", { name: "Message" });
  input.focus(); fireEvent.change(input, { target: { value: command } });
  fireEvent.keyDown(input, { key: "Enter" });
}
async function revealFrom(origin: HTMLElement) {
  origin.focus(); fireEvent.keyDown(origin, { key: "k", ctrlKey: true });
  const search = await screen.findByRole("combobox", { name: "Search commands, projects and threads" });
  fireEvent.change(search, { target: { value: "QA" } }); fireEvent.keyDown(search, { key: "Enter" });
}
afterEach(() => { cleanup(); sessionStorage.clear(); localStorage.clear(); });

it("keeps an edited offer on reveal but accepts a fresh equivalent text command", async () => {
  render(<App />); typeCommand("work 1 hour: Review labels");
  await screen.findByRole("textbox", { name: "Objective" });
  const original = goal(); fireEvent.change(original, { target: { value: "Inspect fields" } });
  fireEvent.change(minutes(), { target: { value: "17" } });
  original.setSelectionRange(2, 6); await revealFrom(original);
  expect(goal()).toBe(original); expect([goal().value, minutes().value]).toEqual(["Inspect fields", "17"]);
  expect([original.selectionStart, original.selectionEnd]).toEqual([2, 6]);
  const duration = minutes(); await revealFrom(duration); expect(document.activeElement).toBe(duration);
  typeCommand("work 60 min: Review labels");
  expect([goal().value, minutes().value]).toEqual(["Review labels", "60"]);
  expect(document.activeElement).toBe(goal()); expect(sessionStorage.getItem("harness.studio.quality-session.v1")).toBeNull();
});

it("keeps an unstarted QA draft when the greeting becomes a thread and when navigating back", async () => {
  render(<App />); typeCommand("work 60 min: Review labels");
  const objective = await screen.findByRole("textbox", { name: "Objective" });
  fireEvent.change(objective, { target: { value: "Inspect keyboard navigation" } });
  fireEvent.change(minutes(), { target: { value: "17" } });
  saveNote("Open a local thread");
  expect(screen.getByRole("log")).toBeTruthy();
  expect([goal().value, minutes().value]).toEqual(["Inspect keyboard navigation", "17"]);
  const back = screen.getByRole("button", { name: "Back" });
  back.focus(); fireEvent.click(back);
  expect(screen.queryByRole("log")).toBeNull();
  expect([goal().value, minutes().value]).toEqual(["Inspect keyboard navigation", "17"]);
  expect(document.activeElement !== goal()).toBe(true); // A passive view change must not focus the offer.
  expect(sessionStorage.getItem("harness.studio.quality-session.v1")).toBeNull();
});

it("warns before unloading edited proposal fields, without writing or starting a shift", async () => {
  render(<App />); typeCommand("work 15 min: Review labels");
  const warned = () => !window.dispatchEvent(new Event("beforeunload", { cancelable: true }));
  expect(warned()).toBe(false);
  await screen.findByRole("spinbutton", { name: "Duration (min)" });
  fireEvent.change(minutes(), { target: { value: "" } });
  expect(warned()).toBe(true);
  fireEvent.change(minutes(), { target: { value: "15" } });
  expect(warned()).toBe(false);
  fireEvent.change(goal(), { target: { value: "Review contrast" } });
  expect(warned()).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(warned()).toBe(false);
  expect(sessionStorage.getItem("harness.studio.quality-session.v1")).toBeNull();
});

it("disarms QA action buttons when a keyboard shortcut changes the conversation", async () => {
  render(<App />); saveNote("Existing thread"); typeCommand("work 10 min: Review labels");
  const start = await screen.findByRole("button", { name: "Start local QA" });
  start.focus(); fireEvent.keyDown(start, { key: "n", ctrlKey: true });
  expect(screen.queryByRole("log")).toBeNull();
  expect(document.activeElement === goal()).toBe(true);
  expect(sessionStorage.getItem("harness.studio.quality-session.v1")).toBeNull();
});

it("does not leave Start or Stop armed when opening the review again from the palette", async () => {
  render(<App />); typeCommand("work 10 min: Inspect fields");
  const start = await screen.findByRole("button", { name: "Start local QA" });
  await revealFrom(start); expect.soft(document.activeElement === goal()).toBe(true);
  expect(sessionStorage.getItem("harness.studio.quality-session.v1")).toBeNull();
  fireEvent.click(start);
  const stop = screen.getByRole("button", { name: "Stop local QA" });
  await revealFrom(stop);
  const toggle = screen.getByRole("button", { name: "Local QA Active" });
  expect(document.activeElement === toggle).toBe(true); expect(toggle.getAttribute("aria-expanded")).toBe("true");
});
