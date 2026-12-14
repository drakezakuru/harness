import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { join, resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { isVcsOrConfigPath, safeRelPath } from "../src/shared/contract";

const ROOT = resolve(__dirname, "..");

function walkTsFiles(dir: string): string[] {
  const out: string[] = [];
  for (const name of readdirSync(dir)) {
    const abs = join(dir, name);
    const st = statSync(abs);
    if (st.isDirectory()) out.push(...walkTsFiles(abs));
    else if (/\.(ts|tsx)$/.test(name)) out.push(abs);
  }
  return out;
}

describe("Electron-only contract, security & redaction parity", () => {
  it("shares identical redaction-rules.json with Python and enforces contract-rules.json v2", () => {
    const appRules = readFileSync(resolve(ROOT, "src", "shared", "redaction-rules.json"), "utf8");
    const pyRules = readFileSync(resolve(ROOT, "..", "harness", "src", "harness", "redaction-rules.json"), "utf8");
    expect(appRules).toBe(pyRules);

    const contractRules = JSON.parse(readFileSync(resolve(ROOT, "src", "shared", "contract-rules.json"), "utf8"));
    expect(contractRules.version).toBe(2);
    expect(contractRules.enums.permission).toEqual(["read_only", "ask", "full"]);

    expect(isVcsOrConfigPath(".git/config")).toBe(true);
    expect(isVcsOrConfigPath("src/index.ts")).toBe(false);
    expect(safeRelPath("../escape")).toBe(false);
    expect(safeRelPath("src/main/index.ts")).toBe(true);
  });

  it("removes Tauri host artifacts and enforces Electron preload/main/runner security invariants", () => {
    expect(existsSync(resolve(ROOT, "src-tauri"))).toBe(false);
    expect(existsSync(resolve(ROOT, "e2e-tauri"))).toBe(false);
    expect(existsSync(resolve(ROOT, "scripts", "test-e2e-tauri.mjs"))).toBe(false);

    const pkg = JSON.parse(readFileSync(resolve(ROOT, "package.json"), "utf8")) as {
      license: string;
      scripts: Record<string, string>;
      dependencies?: Record<string, string>;
      devDependencies?: Record<string, string>;
    };
    expect(pkg.license).toBe("AGPL-3.0-or-later");
    expect(pkg.scripts["test:e2e:tauri"]).toBeUndefined();
    expect(pkg.dependencies?.["@tauri-apps/cli"]).toBeUndefined();
    expect(pkg.devDependencies?.["@tauri-apps/cli"]).toBeUndefined();

    const indexHtml = readFileSync(resolve(ROOT, "index.html"), "utf8");
    expect(indexHtml).toContain("default-src 'self'");
    expect(indexHtml).toContain("script-src 'self'");

    const preloadSrc = readFileSync(resolve(ROOT, "src", "preload", "index.ts"), "utf8");
    expect(preloadSrc).toContain("process.sandboxed !== true");
    expect(preloadSrc).toContain('contextBridge.exposeInMainWorld("harnessDesktop", api)');
    expect(preloadSrc).toContain("rpc:");
    expect(preloadSrc).toContain("onEvent:");
    expect(preloadSrc).not.toContain("__TAURI__");
    expect(preloadSrc).not.toContain("@tauri-apps/api");

    const mainSrc = readFileSync(resolve(ROOT, "src", "main", "index.ts"), "utf8");
    expect(mainSrc).toContain("contextIsolation: true");
    expect(mainSrc).toContain("nodeIntegration: false");
    expect(mainSrc).toContain("sandbox: true");
    expect(mainSrc).toContain("ELECTRON_DISABLE_SANDBOX");
    expect(mainSrc).toContain("isAllowedSenderUrl");
    expect(mainSrc).toContain("will-navigate");
    expect(mainSrc).toContain("will-redirect");
    expect(mainSrc).toContain("will-attach-webview");
    expect(mainSrc).toContain("bridge.shutdown");

    const runnerSrc = readFileSync(resolve(ROOT, "src", "main", "runner.ts"), "utf8");
    expect(runnerSrc).toContain("ALLOWED_PARENT_ENV_KEYS");
    expect(runnerSrc).not.toContain("...process.env");
    expect(runnerSrc).toContain("killChildGroup");
    expect(runnerSrc).toContain("redactText");
    expect(runnerSrc).toContain("redactValue");
    expect(runnerSrc).not.toContain("stderr_tail");
    expect(runnerSrc).not.toContain("stderrTail");

    const ipcSrc = readFileSync(resolve(ROOT, "src", "shared", "ipc.ts"), "utf8");
    expect(ipcSrc).toContain("auth.requestUnlock");
    expect(ipcSrc).not.toContain("stderr_tail");
    expect(ipcSrc).not.toMatch(/stderrTail\??\s*:/);
  });

  it("ensures renderer files do not reference __TAURI__ globals or @tauri-apps/api", () => {
    const files = walkTsFiles(resolve(ROOT, "src", "renderer"));
    expect(files.length).toBeGreaterThan(5);
    for (const file of files) {
      const content = readFileSync(file, "utf8");
      expect(content, file).not.toContain("__TAURI__");
      expect(content, file).not.toContain("__TAURI_INTERNALS__");
      expect(content, file).not.toContain("@tauri-apps/api");
    }
  });
});
