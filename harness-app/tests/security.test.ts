import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, resolve } from "node:path";
import { describe, expect, it } from "vitest";

const RENDERER_DIR = resolve(__dirname, "..", "src", "renderer");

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

describe("renderer security boundary (no process/fs/tauri globals)", () => {
  it("never imports child_process, fs, electron, or @tauri-apps/api in renderer code", () => {
    const files = walkTsFiles(RENDERER_DIR);
    expect(files.length).toBeGreaterThan(5);
    for (const file of files) {
      const content = readFileSync(file, "utf8");
      expect(content, file).not.toMatch(/from\s+["']node:(?:child_process|fs|net|os|http)["']/);
      expect(content, file).not.toMatch(/from\s+["'](?:child_process|electron|@tauri-apps\/api)["']/);
      expect(content, file).not.toContain("window.__TAURI__");
      expect(content, file).not.toContain("require(\"child_process\")");
    }
  });
});
