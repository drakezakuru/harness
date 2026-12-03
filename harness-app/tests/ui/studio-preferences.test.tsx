// @vitest-environment jsdom
import { act, cleanup, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { LanguageProvider, useI18n } from "../../src/renderer/i18n";
import { StudioProvider, useStudio } from "../../src/renderer/studio";
import { usePreferences } from "../../src/renderer/studio/preferences";

const key = "harness.studio.preferences.v1";
const saved = { theme: "dark", fontSize: 16, codeFontSize: 15, resources: { tasksMax: 72, memoryMaxMib: 3072, cpuQuotaPercent: 125 } };
const raw = JSON.stringify(saved);
afterEach(() => { cleanup(); vi.restoreAllMocks(); localStorage.clear(); });

it("keeps unreadable preferences intact, then merges window-only edits on the next real change", () => {
  localStorage.setItem(key, raw);
  const read = localStorage.getItem.bind(localStorage);
  const block = vi.spyOn(Storage.prototype, "getItem").mockImplementation(name => {
    if (name === key) throw new DOMException("Read blocked", "SecurityError");
    return read(name);
  });
  const writes = vi.spyOn(Storage.prototype, "setItem");
  const { result, rerender } = renderHook(usePreferences, { reactStrictMode: true });
  expect(result.current.theme).toBe("zai-dark");
  expect(read(key)).toBe(raw);

  act(() => result.current.setTheme("light"));
  expect(document.documentElement.dataset.theme).toBe("light");
  block.mockRestore();
  rerender();
  expect(read(key)).toBe(raw);
  act(() => result.current.setFontSize(18));
  expect(JSON.parse(read(key)!)).toEqual({ ...saved, theme: "light", fontSize: 18 });
  expect(result.current.resources).toEqual(saved.resources);
  expect(document.documentElement.style.getPropertyValue("--code-font-size")).toBe("15px");
  rerender();
  expect(writes.mock.calls.filter(([name]) => name === key)).toHaveLength(1);
});

it("does not replace malformed stored data with defaults or an unrelated font edit", () => {
  const unreadable = '{"theme":"dark",';
  localStorage.setItem(key, unreadable);
  const { result } = renderHook(usePreferences);
  act(() => result.current.setCodeFontSize(17));
  expect(result.current.codeFontSize).toBe(17);
  expect(localStorage.getItem(key)).toBe(unreadable);
});

it("reports a refused confirmed profile write in both languages and retries only on a preferences change", async () => {
  localStorage.setItem(key, raw);
  const { result, rerender } = renderHook(() => ({ ...useStudio(), ...useI18n() }), {
    wrapper: ({ children }: { children: ReactNode }) => <LanguageProvider><StudioProvider>{children}</StudioProvider></LanguageProvider>,
  });
  const proposed = { ...saved.resources, tasksMax: 96 };
  act(() => result.current.requestResources(proposed));
  expect(result.current.resources).toEqual(saved.resources);
  const write = localStorage.setItem.bind(localStorage);
  const block = vi.spyOn(Storage.prototype, "setItem").mockImplementation((name, value) => {
    if (name === key) throw new DOMException("No space", "QuotaExceededError");
    write(name, value);
  });
  await act(async () => result.current.resolveApproval(true));
  expect(result.current.resources).toEqual(proposed);
  expect(JSON.parse(localStorage.getItem(key)!)).toEqual(saved);
  expect(result.current.notice).toMatch(/could not save.*profile/i);
  block.mockRestore();
  act(() => result.current.setLanguage("ru"));
  expect(result.current.notice).toMatch(/не удалось сохранить.*профиль/i);
  rerender();
  expect(JSON.parse(localStorage.getItem(key)!)).toEqual(saved);
  act(() => result.current.setCodeFontSize(17));
  expect(JSON.parse(localStorage.getItem(key)!)).toEqual({ ...saved, resources: proposed, codeFontSize: 17 });
});

it("creates no key on a fresh start or a cancelled review and reports success only after a confirmed write", async () => {
  const { result } = renderHook(useStudio, { wrapper: StudioProvider });
  const proposed = { ...saved.resources, tasksMax: 88 };
  act(() => result.current.requestResources(proposed));
  act(() => result.current.resolveApproval(false));
  expect(localStorage.getItem(key)).toBeNull();
  act(() => result.current.requestResources(proposed));
  act(() => result.current.setTheme("light")); // The pending confirmation must not roll this back.
  await act(async () => result.current.resolveApproval(true));
  expect(JSON.parse(localStorage.getItem(key)!)).toEqual({ theme: "light", fontSize: 14, codeFontSize: 13, resources: proposed });
  expect(result.current.notice).toBe("Local profile saved.");
});
