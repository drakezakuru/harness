// W046-18: settings, the diff viewer, the subagent editor and the save-preset dialog are lazy chunks.
// The bundle is checked by `scripts/verify-build.mjs` (entry JS < 320 kB). This guards the structure that
// keeps it so: none of those modules may be reachable from the renderer entry through *static* imports —
// a single added `import X from "../settings/…"` anywhere on the static path would pull all of settings
// (104 kB) back into the entry.
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const renderer = resolve(dirname(fileURLToPath(import.meta.url)), "../src/renderer");
const ext = (base: string): string | null => {
  for (const candidate of [`${base}.ts`, `${base}.tsx`, `${base}/index.ts`, `${base}/index.tsx`]) {
    try { readFileSync(candidate); return candidate; } catch { /* try the next */ }
  }
  return null;
};

/** Static imports only: `import … from "x"`, `export … from "x"`; `import("x")` and `require` are dynamic. */
function staticImports(file: string): string[] {
  const source = readFileSync(file, "utf8").replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");
  const specifiers: string[] = [];
  const re = /(?:^|[^\w$])(?:import|export)\s*(?:[\s\S]*?\sfrom\s*)?["']([^"']+)["']/g;
  for (const match of source.matchAll(re)) specifiers.push(match[1]!);
  return specifiers;
}

function staticReach(roots: string[]): Set<string> {
  const seen = new Set<string>();
  const queue = [...roots];
  while (queue.length) {
    const file = queue.pop()!;
    if (seen.has(file)) continue;
    seen.add(file);
    for (const spec of staticImports(file)) {
      if (!spec.startsWith(".")) continue; // packages: react, lucide-react … (vendor chunks)
      const target = ext(resolve(dirname(file), spec));
      if (target) queue.push(target);
    }
  }
  return seen;
}

const LAZY = [
  "settings/SettingsView.tsx", // and with it SubagentEditor.tsx, presets/SavePresetDialog.tsx, styles/settings.css
  "components/StudioDiffViewer.tsx",
];

describe("lazy chunks stay lazy (W046-18)", () => {
  const reach = staticReach([resolve(renderer, "main.tsx")]);

  it("the renderer entry does not statically import the settings, the diff viewer or the preset dialog", () => {
    for (const lazy of LAZY) {
      const file = resolve(renderer, lazy);
      expect(reach.has(file), `${lazy} is statically reachable from main.tsx`).toBe(false);
    }
  });

  it("the shell loads settings and the diff viewer through dynamic imports", () => {
    const shell = readFileSync(resolve(renderer, "shell/StudioShell.tsx"), "utf8");
    expect(shell).toMatch(/lazy\(\(\)\s*=>\s*import\("\.\.\/settings\/SettingsView"\)/);
    expect(shell).toMatch(/lazy\(\(\)\s*=>\s*import\("\.\/RightTabbedPane"\)/);
    // The editor and the dialog are dynamic imports of *lazy* modules: even settings itself does not carry them.
    const settings = readFileSync(resolve(renderer, "settings/SubagentsSection.tsx"), "utf8");
    expect(settings).toMatch(/lazy\(\(\)\s*=>\s*import\("\.\/SubagentEditor"\)/);
    const presets = readFileSync(resolve(renderer, "presets/index.ts"), "utf8");
    expect(presets).toMatch(/lazy\(\(\)\s*=>\s*import\("\.\/SavePresetDialog"\)/);
    expect(staticReach([resolve(renderer, "presets/index.ts")]).has(resolve(renderer, "presets/SavePresetDialog.tsx"))).toBe(false);
  });

  it("the preset shell components do not import the shell or non-icon shared components (zone boundary)", () => {
    for (const file of ["presets/index.ts", "presets/PresetList.tsx", "presets/store.ts"]) {
      const source = readFileSync(resolve(renderer, file), "utf8");
      expect(source, file).not.toMatch(/from\s+["']\.\.\/shell\//);
      expect(source, file).not.toMatch(/from\s+["']\.\.\/components\/(?!icons["'])/);
    }
  });
});
