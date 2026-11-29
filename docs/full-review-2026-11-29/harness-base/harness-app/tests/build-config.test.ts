import { describe, expect, it } from "vitest";
import buildConfig from "../vite.config";

// Regression: BrowserWindow.loadFile() serves the bundle over file://, so the renderer build must emit
// relative asset URLs. Absolute "/assets/..." URLs point at the filesystem root and render a blank window.
describe("renderer build config", () => {
  const config = buildConfig({ command: "build", mode: "renderer" });

  it("emits relative asset URLs for the file:// renderer", () => {
    expect(config.base).toBe("./");
  });

  it("keeps main and preload as CommonJS bundles outside the renderer outDir", () => {
    expect(buildConfig({ command: "build", mode: "main" }).build?.lib).toMatchObject({ formats: ["cjs"] });
    expect(buildConfig({ command: "build", mode: "preload" }).build?.lib).toMatchObject({ formats: ["cjs"] });
    expect(buildConfig({ command: "build", mode: "renderer" }).build?.outDir).toBe("dist/renderer");
  });
});
