// Fails the build when the Electron bundles cannot be opened by the real BrowserWindow:
// renderer URLs must be relative (loadFile uses file://), every referenced asset must exist,
// and the packaged main/preload must keep the sandbox contract.
import { readFileSync, existsSync, statSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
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
  if (url.startsWith("/")) {
    problems.push(`dist/renderer/index.html: absolute URL ${url} cannot load over file://`);
    continue;
  }
  const asset = resolve(root, "dist/renderer", url);
  if (!existsSync(asset)) problems.push(`dist/renderer/index.html: referenced asset ${url} is missing`);
}
if (!/<script[^>]+src=/.test(html)) problems.push("dist/renderer/index.html: no renderer script");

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
console.log("build-verify: ok (relative renderer assets, sandboxed main, contextBridge preload)");
