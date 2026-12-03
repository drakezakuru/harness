// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it, vi } from "vitest";

const ROOT = resolve(__dirname, "..");

describe("Tauri vs Electron renderer surface parity (N6)", () => {
  it("test_tauri_renderer_surface_parity: exposes ONLY window.harnessDesktop = { rpc, onEvent } without __TAURI__", async () => {
    const libRs = readFileSync(resolve(ROOT, "src-tauri", "src", "lib.rs"), "utf8");
    const match = /pub const INIT_BRIDGE_SCRIPT:\s*&str\s*=\s*r#"([\s\S]*?)"#;/.exec(libRs);
    expect(match).not.toBeNull();
    const script = match![1]!;

    const invokeMock = vi.fn(async () => ({ ok: true, data: {} }));
    delete (window as unknown as Record<string, unknown>)["harnessDesktop"];
    delete (window as unknown as Record<string, unknown>)["__TAURI__"];
    (window as unknown as Record<string, unknown>)["__TAURI_INTERNALS__"] = { invoke: invokeMock };

    // eslint-disable-next-line no-eval
    (0, eval)(script);

    expect(Object.keys(window).includes("__TAURI__")).toBe(false);
    expect(window.harnessDesktop).toBeDefined();
    expect(Object.keys(window.harnessDesktop!).sort()).toEqual(["onEvent", "rpc"]);

    await window.harnessDesktop!.rpc({ type: "app.info" });
    expect(invokeMock).toHaveBeenCalledWith("harness_rpc", { request: { type: "app.info" } });

    const preloadSrc = readFileSync(resolve(ROOT, "src", "preload", "index.ts"), "utf8");
    expect(preloadSrc).toContain("harnessDesktop");
    expect(preloadSrc).not.toContain("__TAURI__");
  });
});
