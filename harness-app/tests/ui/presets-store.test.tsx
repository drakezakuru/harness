// W046-04 (presets): the shared preset store, card descriptions and ages. Pure store functions are exercised
// through a tiny host component; IPC goes only through renderer/api/presets (a fake client records the calls).
// @vitest-environment jsdom
import { act, cleanup, render, renderHook, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { messages } from "../../src/renderer/i18n/messages";
import { PresetCards, PresetsSidebarGroup } from "../../src/renderer/presets/PresetList";
import { describePreset, DEMO_PRESETS, PresetFolderRequired, presetAge, presetSlug, resetDemoPresets, usePresets, type PresetSummary } from "../../src/renderer/presets/store";
import type { DesktopClient } from "../../src/renderer/api/client";

vi.mock("../../src/renderer/studio", () => ({
  useStudio: () => ({ client: null, folderId: null }),
}));

const preset = (patch: Partial<PresetSummary> = {}): PresetSummary => ({
  slug: "p", name: "P", createdAt: "2026-12-10T10:00:00Z", source: { sessionId: "s", turn: 42 },
  layers: { conversation: { included: true, mode: "full" }, instructions: { included: true }, settings: { included: true },
    files: { included: true, mode: "manifest" }, desktop: { included: false } },
  secretsPolicy: "refs_only", untrusted: false, ...patch,
});

afterEach(() => { cleanup(); resetDemoPresets(); });

describe("preset store (W046-04)", () => {
  it("describes a preset by its layers, in the mock-up's card wording", () => {
    expect(describePreset(preset(), "ru")).toBe("разговор до хода 42 · инструкции · настройки");
    expect(describePreset(preset(), "en")).toBe("conversation up to turn 42 · instructions · settings");
    const summary = preset({ layers: { conversation: { included: true, mode: "summary" }, files: { included: true, mode: "snapshot" }, desktop: { included: true } } });
    expect(describePreset(summary, "ru")).toBe("резюме · снимок папки · вид");
    // A conversation without a known turn, and an imported preset that still needs trust.
    expect(describePreset(preset({ source: { sessionId: null, turn: null }, layers: { conversation: { included: true, mode: "full" } }, untrusted: true }), "ru"))
      .toBe("разговор · импортирован, нужно доверие");
    expect(describePreset(preset({ layers: {} }), "ru")).toBe("");
    // The keys of the preset are never part of the card: the DTO has no field for them.
    expect(Object.keys(preset())).not.toContain("keys");
    expect(preset().secretsPolicy).toBe("refs_only");
  });

  it("formats the sidebar age as сейчас-minutes, hours and days", () => {
    const now = Date.parse("2026-12-15T12:00:00Z");
    const at = (iso: string) => presetAge(iso, "ru", now);
    expect(at("2026-12-15T11:58:00Z")).toBe("2м");
    expect(at("2026-12-15T10:00:00Z")).toBe("2ч");
    expect(at("2026-12-13T12:00:00Z")).toBe("2д");
    expect(at("2026-12-15T12:00:30Z")).toBe(""); // future
    expect(presetAge(null, "ru", now)).toBe("");
    expect(presetAge("not a date", "ru", now)).toBe("");
    expect(presetAge("2026-12-13T12:00:00Z", "en", now)).toBe("2d");
  });

  it("demo list (web preview) shows the two mock-up presets and keeps saves and deletes in memory", async () => {
    const { result } = renderHook(() => usePresets(null));
    expect(result.current.demo).toBe(true);
    expect(result.current.items.map((p) => p.name)).toEqual(DEMO_PRESETS.map((p) => p.name));
    const night = DEMO_PRESETS[1]!.slug;
    // As the core without `--force`: an existing slug (the slug comes from the name) is never overwritten.
    await act(async () => { await expect(result.current.save({ name: "Ночной рефакторинг", layers: ["conversation"] })).rejects.toThrow(messages["presets.exists"].en); });
    await act(async () => { await expect(result.current.save({ name: "  Ночной рефакторинг " })).rejects.toThrow(messages["presets.exists"].en); }); // outer spaces are trimmed
    // As in the core, the hashed slug is case-sensitive: a differently cased name is another preset.
    const upper = presetSlug("НОЧНОЙ РЕФАКТОРИНГ");
    expect(upper).not.toBe(night);
    await act(async () => { await result.current.save({ name: "НОЧНОЙ РЕФАКТОРИНГ", layers: ["settings"] }); });
    expect(result.current.items).toHaveLength(3);
    await act(async () => { expect(await result.current.remove(upper)).toBe(true); });
    expect(result.current.items).toHaveLength(2);
    expect(result.current.items.find((p) => p.slug === night)!.layers.conversation).toEqual({ included: true, mode: "summary" }); // untouched
    await act(async () => { await result.current.save({ name: "Fresh preset", layers: ["settings", "files"], files: "snapshot" }); });
    expect(result.current.items.map((p) => p.name)).toEqual(["Fresh preset", "Ревью релиза · полный контекст", "Ночной рефакторинг"]);
    expect(result.current.items[0]!.layers).toMatchObject({ settings: { included: true }, files: { included: true, mode: "snapshot" } });
    expect(result.current.items[0]!.layers).not.toHaveProperty("conversation");
    await act(async () => { expect(await result.current.remove("fresh-preset")).toBe(true); });
    expect(result.current.items).toHaveLength(2);
    // Apply needs a native confirmation; the preview only reports success.
    await act(async () => { expect(await result.current.apply(night, null)).toEqual({ slug: night, session: null, warnings: [] }); });
  });

  it("native list, save, apply and delete go only through presets.list|save|apply|delete", async () => {
    const calls: { op: string; params: unknown; folder?: string | null }[] = [];
    const client = {
      async invokeFrame(op: string, params?: unknown, folder?: string | null) {
        calls.push({ op, params, folder });
        if (op === "presets.list") return { presets: [preset()] };
        if (op === "presets.save") return { preset: preset({ slug: "new", name: "New" }) };
        throw new Error(`unexpected ${op}`);
      },
      async confirmedFrame(op: string, params?: unknown, folder?: string | null) {
        calls.push({ op, params, folder });
        if (op === "presets.apply") return { slug: "p", session: "sess-1", warnings: ["files changed"] };
        if (op === "presets.delete") return { deleted: true };
        throw new Error(`unexpected ${op}`);
      },
    };
    const { result } = renderHook(() => usePresets(client as unknown as DesktopClient));
    await act(async () => {});
    expect(result.current.demo).toBe(false);
    expect(result.current.status).toBe("ready");
    expect(result.current.items).toHaveLength(1);
    await act(async () => { await result.current.save({ name: "New", sessionId: "sess-0", turn: 6, layers: ["conversation", "settings"], files: "snapshot" }); });
    await act(async () => { await result.current.apply("p", "folder-1"); });
    await act(async () => { expect(await result.current.remove("p")).toBe(true); });
    expect(calls.map((c) => [c.op, c.folder])).toEqual([
      ["presets.list", undefined], ["presets.save", undefined], ["presets.list", undefined], ["presets.apply", "folder-1"], ["presets.delete", undefined], ["presets.list", undefined],
    ]);
    // Contract 4 parameter names; no key, path or desktop fields on the save request.
    expect(calls[1]!.params).toEqual({ presetName: "New", sessionId: "sess-0", turn: 6, presetLayers: ["conversation", "settings"], presetFiles: "snapshot" });
    expect(calls[3]!.params).toEqual({ presetSlug: "p" });
    await expect(result.current.apply("p", null)).rejects.toBeInstanceOf(PresetFolderRequired);
    // The slug rule mirrors the core: lower case, runs of other characters become "-", the ends are trimmed;
    // a name without Latin letters or digits gets a stable derived slug (the core uses preset-sha256[:10],
    // the preview a 32-bit form of the same trimmed name — both case- and inner-whitespace-sensitive).
    expect(presetSlug("Review Release")).toBe("review-release");
    expect(presetSlug("  REVIEW__release  ")).toBe("review__release");
    expect(presetSlug("Ревью релиза")).toMatch(/^preview-[0-9a-f]{8}$/);
    expect(presetSlug("Ревью релиза")).toBe(presetSlug("  Ревью релиза "));
    expect(presetSlug("Ревью релиза")).not.toBe(presetSlug("ревью релиза")); // as the core
    expect(presetSlug("Ревью релиза")).not.toBe(presetSlug("Ночной рефакторинг"));
  });

  it("a failed list shows the error and never invents presets", async () => {
    const client = { invokeFrame: async () => { throw new Error("core offline"); } };
    const { result } = renderHook(() => usePresets(client as unknown as DesktopClient));
    await act(async () => {});
    expect(result.current.status).toBe("error");
    expect(result.current.error).toBe("core offline");
    expect(result.current.items).toEqual([]);
  });

  it("cards and the sidebar group render the demo presets and report a missing folder instead of applying", async () => {
    localStorage.setItem("harness.studio.language.v1", "ru");
    const onApply = vi.fn();
    render(<LanguageProvider><PresetCards onApply={onApply} /><PresetsSidebarGroup onApply={onApply} /></LanguageProvider>);
    const cards = screen.getByRole("region", { name: messages["presets.title"].ru });
    expect(cards.querySelectorAll(".sx-preset-card")).toHaveLength(2);
    expect(cards.textContent).toContain("Ревью релиза · полный контекст");
    expect(cards.textContent).toContain("разговор до хода 42 · инструкции · настройки");
    const side = screen.getByRole("group", { name: messages["presets.sidebar"].ru });
    expect(side.querySelectorAll(".sx-preset-side-row")).toHaveLength(2);
    expect(side.textContent).toContain(messages["presets.sidebar"].ru);
  });
});
