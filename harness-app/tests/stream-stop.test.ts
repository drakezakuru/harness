import { afterEach, describe, expect, it } from "vitest";
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { LocalFolderBridge } from "../src/main/bridge";
import { buildChildEnv } from "../src/main/runner";
import { ShellStore } from "../src/main/store";
import type { BridgeEvent } from "../src/shared/ipc";

describe("stream.stop kills real child processes (N4) & buildChildEnv allowlist", () => {
  const dirs: string[] = [];
  afterEach(() => {
    while (dirs.length) rmSync(dirs.pop()!, { recursive: true, force: true });
  });

  it("buildChildEnv strips host secrets from process.env", () => {
    process.env["CUSTOM_HOST_SECRET_XYZ"] = "top-secret-value";
    try {
      const env = buildChildEnv({ HARNESS_OWNER_PASSWORD: "pw" });
      expect(env["HARNESS_JSON"]).toBe("1");
      expect(env["HARNESS_OWNER_PASSWORD"]).toBe("pw");
      expect(env["CUSTOM_HOST_SECRET_XYZ"]).toBeUndefined();
    } finally {
      delete process.env["CUSTOM_HOST_SECRET_XYZ"];
    }
  });

  it("stream.stop kills running child process and returns stopped/not_found without stderrTail", async () => {
    const root = mkdtempSync(join(tmpdir(), "hd-stop-"));
    dirs.push(root);
    const work = join(root, "work");
    mkdirSync(work);
    const pidFile = join(root, "child.pid");
    const store = new ShellStore(join(root, "shell.json"));
    const folderId = store.addFolder(work, "work").id;
    const events: BridgeEvent[] = [];

    // Use python or node -e via wrapper shell-free: we use process.execPath via a tiny shim?
    // Since contract runs `harness` argv `[sessions, resume, ...]`, create a small executable wrapper script named fake-harness.
    const fakeCli = join(root, "fake-harness.js");
    const script = `#!/usr/bin/env node
const fs = require("node:fs");
fs.writeFileSync(${JSON.stringify(pidFile)}, String(process.pid));
console.log(JSON.stringify({ type: "thread.started", thread_id: "t1" }));
setInterval(() => console.log(JSON.stringify({ type: "heartbeat" })), 50);
`;
    const { writeFileSync, chmodSync } = await import("node:fs");
    writeFileSync(fakeCli, script, "utf8");
    chmodSync(fakeCli, 0o755);

    const bridge = new LocalFolderBridge({
      cli: fakeCli,
      sessionDir: join(root, "sessions"),
      ownerApiBase: "https://owner.invalid",
      picker: { selectDirectory: async () => work },
      store,
      emit: (ev) => events.push(ev),
    });

    const notFound = await bridge.rpc({
      type: "stream.stop",
      streamId: "00000000-0000-4000-8000-000000000099",
    });
    expect(notFound).toEqual({ ok: true, data: { status: "not_found" } });

    const started = await bridge.rpc({
      type: "stream.start",
      op: "task.follow",
      folderId,
      params: { taskId: "00000000-0000-4000-8000-000000000103" },
    });
    expect(started.ok).toBe(true);
    const streamId = (started as { ok: true; data: { streamId: string } }).data.streamId;

    // Wait for child PID to write
    for (let i = 0; i < 40; i++) {
      try {
        readFileSync(pidFile, "utf8");
        break;
      } catch {
        await new Promise((r) => setTimeout(r, 25));
      }
    }
    const childPid = Number(readFileSync(pidFile, "utf8").trim());
    expect(childPid).toBeGreaterThan(0);

    const stopped = await bridge.rpc({ type: "stream.stop", streamId });
    expect(stopped).toEqual({ ok: true, data: { status: "stopped" } });

    // Confirm OS process is gone
    let alive = true;
    for (let i = 0; i < 20; i++) {
      try {
        process.kill(childPid, 0);
        await new Promise((r) => setTimeout(r, 25));
      } catch {
        alive = false;
        break;
      }
    }
    expect(alive).toBe(false);
    expect(events.some((e) => e.kind === "state" && "stderrTail" in e)).toBe(false);
  });
});
