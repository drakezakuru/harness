import { readFileSync, existsSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

const ROOT = resolve(__dirname, "..");

describe("Electron / Tauri contract, security & redaction parity", () => {
  it("shares identical contract-rules.json and redaction-rules.json across hosts and Python", () => {
    const appRules = readFileSync(resolve(ROOT, "src", "shared", "redaction-rules.json"), "utf8");
    const pyRules = readFileSync(resolve(ROOT, "..", "harness", "src", "harness", "redaction-rules.json"), "utf8");
    expect(appRules).toBe(pyRules);

    const contractRules = JSON.parse(readFileSync(resolve(ROOT, "src", "shared", "contract-rules.json"), "utf8"));
    expect(contractRules.version).toBe(2);
    expect(contractRules.enums.permission).toEqual(["read_only", "ask", "full"]);

    const contractRs = readFileSync(resolve(ROOT, "src-tauri", "src", "contract.rs"), "utf8");
    expect(contractRs).toContain("include_str!(\"../../src/shared/contract-rules.json\")");
    expect(contractRs).toContain("assert_eq!(c.version, 2");
    expect(contractRs).toContain("is_vcs_or_config_path");
    expect(contractRs).toContain("safe_rel_path");
  });

  it("enforces B3/B4/B7/N4/N6 invariants in Rust source & Cargo/Tauri configs", () => {
    const cargoToml = readFileSync(resolve(ROOT, "src-tauri", "Cargo.toml"), "utf8");
    expect(cargoToml).toMatch(/license\s*=\s*"AGPL-3\.0-or-later"/);

    const tauriConf = JSON.parse(readFileSync(resolve(ROOT, "src-tauri", "tauri.conf.json"), "utf8"));
    expect(tauriConf.app.withGlobalTauri).toBe(false);
    expect(tauriConf.app.security.csp).toContain("connect-src 'none'");

    const caps = JSON.parse(readFileSync(resolve(ROOT, "src-tauri", "capabilities", "default.json"), "utf8"));
    expect(caps.permissions).toEqual(["core:event:allow-listen", "core:event:allow-unlisten"]);

    const libRs = readFileSync(resolve(ROOT, "src-tauri", "src", "lib.rs"), "utf8");
    expect(libRs).toContain("pub mod secret_paths_generated;");
    expect(libRs).toContain("INIT_BRIDGE_SCRIPT");
    expect(libRs).toContain("on_navigation");
    expect(libRs).toContain("shutting_down");

    const runnerRs = readFileSync(resolve(ROOT, "src-tauri", "src", "runner.rs"), "utf8");
    expect(runnerRs).toContain("env_clear()");
    expect(runnerRs).toContain("process_group(0)");
    expect(runnerRs).toContain("stderr_task.abort()");
    expect(runnerRs).not.toContain("stderr_tail");

    const ipcRs = readFileSync(resolve(ROOT, "src-tauri", "src", "ipc.rs"), "utf8");
    expect(ipcRs).not.toContain("pub stderr_tail");
    expect(ipcRs).toContain("AuthRequestUnlock");

    expect(existsSync(resolve(ROOT, "src-tauri", "tests", "parity.rs"))).toBe(true);
  });
});
