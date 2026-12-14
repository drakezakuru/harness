// Fails the build when the Electron bundles cannot be opened by the real BrowserWindow:
// renderer URLs must be relative (loadFile uses file://), every referenced asset must exist,
// JavaScript chunks must stay within budget, and main/preload must keep the sandbox contract.
import { readFileSync, existsSync, readdirSync, statSync } from "node:fs";
import { dirname, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const rendererDir = resolve(root, "dist/renderer");
const chunkLimitBytes = 500_000;
const entryLimitBytes = 320_000;
const problems = [];
const read = (rel) => {
  const path = resolve(root, rel);
  if (!existsSync(path) || statSync(path).size === 0) {
    problems.push(`${rel}: missing or empty`);
    return "";
  }
  return readFileSync(path, "utf8");
};

const html = read("dist/renderer/index.html");
for (const match of html.matchAll(/(?:src|href)="([^"]+)"/g)) {
  const url = match[1];
  if (/^(?:https?:|data:)/.test(url)) continue;
  if (url.startsWith("/") || /^[a-z][a-z\d+.-]*:/i.test(url)) {
    problems.push(`dist/renderer/index.html: absolute URL ${url} cannot load over file://`);
    continue;
  }
  const asset = resolve(rendererDir, url);
  if (!existsSync(asset)) problems.push(`dist/renderer/index.html: referenced asset ${url} is missing`);
}
if (!/<script[^>]+src=/.test(html)) problems.push("dist/renderer/index.html: no renderer script");

function checkRendererChunks(dir) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const file = resolve(dir, entry.name);
    if (entry.isDirectory()) {
      checkRendererChunks(file);
    } else if (entry.isFile() && /\.(?:js|mjs|cjs)$/i.test(entry.name)) {
      const bytes = statSync(file).size;
      const limit = /^index-.*\.js$/.test(entry.name) ? entryLimitBytes : chunkLimitBytes;
      if (bytes >= limit) {
        problems.push(`${relative(root, file)}: ${bytes} bytes; renderer chunks must be < ${limit} bytes`);
      }
    }
  }
}
if (existsSync(rendererDir)) checkRendererChunks(rendererDir);

const main = read("dist/main/index.cjs");
for (const needle of ["contextIsolation:!0", "nodeIntegration:!1", "sandbox:!0"]) {
  if (!main.includes(needle)) problems.push(`dist/main/index.cjs: missing ${needle}`);
}
const preload = read("dist/preload/index.cjs");
if (!preload.includes("contextBridge.exposeInMainWorld")) problems.push("dist/preload/index.cjs: no contextBridge exposure");

if (problems.length) {
  console.error("build-verify: FAIL\n" + problems.map((p) => " - " + p).join("\n"));
  process.exit(1);
}
console.log("build-verify: ok (relative renderer assets, entry JS < 320 kB, all JS < 500 kB, sandboxed main, contextBridge preload)");
