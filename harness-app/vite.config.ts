import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Three isolated bundles: Electron main/preload run in Node, renderer in the sandboxed BrowserWindow.
const external = ["electron", "node:child_process", "node:fs", "node:path", "node:crypto", "node:os", "node:events"];

export default defineConfig(({ mode }) => {
  if (mode === "main" || mode === "preload") {
    return {
      build: {
        outDir: `dist/${mode}`,
        emptyOutDir: false,
        target: "node22",
        lib: { entry: `src/${mode}/index.ts`, formats: ["cjs"], fileName: () => "index.cjs" },
        rollupOptions: { external },
      },
    };
  }
  return {
    // The window loads the bundle with BrowserWindow.loadFile() (file://). Absolute "/assets/..." URLs would
    // resolve against the filesystem root and leave a blank window, so every emitted URL must be relative.
    base: "./",
    plugins: [react()],
    build: { outDir: "dist/renderer", emptyOutDir: false },
  };
});
