import { isBuiltin } from "node:module";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwind from "@tailwindcss/vite";

// Three isolated bundles: Electron main/preload run in Node, renderer in the sandboxed BrowserWindow.
const external = (id: string) => id === "electron" || id.startsWith("node:") || isBuiltin(id);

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
    plugins: [react(), tailwind()],
    build: {
      outDir: "dist/renderer", emptyOutDir: true,
      rolldownOptions: { output: { manualChunks(id) {
        if (/\/node_modules\/(react|react-dom|scheduler)\//.test(id)) return "vendor-react";
        if (/\/node_modules\/lucide-react\//.test(id)) return "vendor-icons";
      } } },
    },
  };
});
