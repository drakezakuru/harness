// Linux native acceptance. Build the Tauri app and install the real CLI first, then run:
// SQWIDIX_E2E_TAURI_APP=/absolute/path/to/sqwidix-desktop SQWIDIX_CLI=/absolute/path/to/sqwidix node scripts/test-e2e-tauri.mjs
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";

if (process.platform !== "linux") {
  throw new Error("Native acceptance requires Linux, Xvfb, WebKitWebDriver, and tauri-driver");
}

const spec = fileURLToPath(new URL("../e2e-tauri/cycle-real-sidecar.mjs", import.meta.url));
// An isolated display and D-Bus accessibility session are mandatory even when DISPLAY is set.
const child = spawn("xvfb-run", ["-a", "-s", "-screen 0 1680x1050x24", "dbus-run-session", "--", process.execPath, spec], {
  stdio: "inherit",
});
child.on("error", error => {
  console.error(`Could not start native acceptance (requires xvfb-run, xauth, and dbus-run-session): ${error.message}`);
  process.exitCode = 1;
});
child.on("exit", (code, signal) => {
  process.exitCode = code ?? (signal === "SIGINT" ? 130 : signal === "SIGTERM" ? 143 : 1);
});
