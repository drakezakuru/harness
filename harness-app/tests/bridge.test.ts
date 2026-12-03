import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { BridgeEvent, InvokeResult, RpcResponse } from "../src/shared/ipc";

const mocked = vi.hoisted(() => ({
  calls: [] as Array<{ op: string; built: { argv: string[]; stdin?: string }; limits: { cwd?: string; env?: Record<string, string | undefined> } }>,
  overrides: new Map<string, unknown>(),
}));

vi.mock("../src/main/runner", async () => {
  const actual = await vi.importActual<typeof import("../src/main/runner")>("../src/main/runner");
  return {
    ...actual,
    invokeCli: vi.fn(
      async (
        _cli: string,
        op: string,
        built: { argv: string[]; stdin?: string },
        limits: { cwd?: string; env?: Record<string, string | undefined> },
      ) => {
        mocked.calls.push({ op, built, limits });
        return mocked.overrides.get(op) ?? { ok: true, op, code: 0, exitCode: 0, frames: [{ type: `${op}.frame` }], text: "" };
      },
    ),
    declaredTimeout: () => 1000,
  };
});

import { LocalFolderBridge } from "../src/main/bridge";
import { ShellStore } from "../src/main/store";
import { buildCommand } from "../src/shared/contract";
import { parseRequest } from "../src/shared/ipc";

describe("desktop bridge flows & security invariants (v2)", () => {
  let root: string;
  let work: string;
  let otherWork: string;
  let bridge: LocalFolderBridge;
  let events: BridgeEvent[];
  let folderId: string;
  let otherFolderId: string;
  let confirmResponse: boolean;
  let confirmationSummaries: string[];

  beforeEach(() => {
    root = mkdtempSync(join(tmpdir(), "hd-bridge-"));
    work = join(root, "work");
    otherWork = join(root, "other-work");
    mkdirSync(work, { recursive: true });
    mkdirSync(otherWork, { recursive: true });
    const key = join(root, "id_ed25519");
    const hosts = join(root, "known_hosts");
    writeFileSync(key, "key", { mode: 0o600 });
    writeFileSync(hosts, "host", { mode: 0o644 });
    const store = new ShellStore(join(root, "shell.json"));
    folderId = store.addFolder(work, "work").id;
    otherFolderId = store.addFolder(otherWork, "other").id;
    events = [];
    confirmResponse = true;
    bridge = new LocalFolderBridge({
      cli: "/usr/local/bin/secret-harness-path",
      sessionDir: join(root, "sessions"),
      ownerApiBase: "https://owner.invalid",
      picker: { selectDirectory: async () => work },
      store,
      keyFile: key,
      knownHosts: hosts,
      confirm: async () => confirmResponse,
      unlockPrompt: async () => "synthetic-password",
      emit: (event) => {
        events.push(event);
      },
    });
    mocked.calls.length = 0;
    mocked.overrides.clear();
  });

  afterEach(() => rmSync(root, { recursive: true, force: true }));

  const rpc = (request: unknown) => bridge.rpc(request) as Promise<RpcResponse>;
  const progress = () =>
    events.filter((event) => event.kind === "progress") as Array<Extract<BridgeEvent, { kind: "progress" }>>;
  const until = async (predicate: () => boolean, timeout = 1500) => {
    const start = Date.now();
    while (!predicate()) {
      if (Date.now() - start > timeout) throw new Error("flow did not settle");
      await new Promise((resolve) => setTimeout(resolve, 5));
    }
  };

  it("upload: preview issues the grant, upload consumes it synchronously, progress is emitted", async () => {
    const response = await rpc({ type: "flow.start", flow: "upload", folderId });
    expect(response.ok).toBe(true);
    const flowId = (response as { data: { flowId: string } }).data.flowId;
    await until(() => progress().some((event) => event.flowId === flowId && event.step === "complete"));
    expect(mocked.calls.map((call) => call.op)).toEqual(["sync.preview", "sync.upload"]);
    expect(progress().map((event) => `${event.step}:${event.state}`)).toEqual([
      "sync.preview:running",
      "sync.preview:done",
      "sync.upload:running",
      "sync.upload:done",
      "complete:done",
    ]);
  });

  it("mutations require a preceding grant and preview is single-use", async () => {
    const denied = await rpc({ type: "invoke", op: "sync.upload", params: {}, folderId });
    expect(denied.ok).toBe(false);
    if (!denied.ok) expect(denied.error).toMatchObject({ category: "forbidden", code: "grant_missing" });
    expect((await rpc({ type: "invoke", op: "sync.preview", params: {}, folderId })).ok).toBe(true);
    expect((await rpc({ type: "invoke", op: "sync.upload", params: {}, folderId })).ok).toBe(true);
    const second = await rpc({ type: "invoke", op: "sync.upload", params: {}, folderId });
    expect(second.ok).toBe(false);
  });

  it("granted_op_without_folder_is_forbidden (B3)", async () => {
    for (const op of ["sync.upload", "sync.apply", "sync.rollback", "cycle.start", "desktop.resources.set"]) {
      const res = await rpc({
        type: op === "cycle.start" ? "stream.start" : "invoke",
        op,
        params:
          op === "cycle.start"
            ? { goal: "Run", permission: "ask", role: "lead", network: "denied" }
            : op === "desktop.resources.set"
              ? {
                  expectedRevision: "1",
                  commandId: "00000000-0000-4000-8000-000000000002",
                  tasksMax: 64,
                  memoryMaxMib: 1024,
                  cpuQuotaPercent: 100,
                }
              : op === "sync.apply"
                ? { stagingId: "run-1", files: ["a.py"] }
                : op === "sync.rollback"
                  ? { stagingId: "run-1", rollbackId: "rb-1" }
                  : {},
        ...(op === "cycle.start" ? { permission: "ask" } : {}),
      });
      expect(res.ok).toBe(false);
      if (!res.ok) {
        expect(res.error.category).toBe("forbidden");
        expect(res.error.code).toBe("folder_required");
      }
    }
  });

  it("contract_error_preserves_category_and_code", async () => {
    const badOp = await rpc({ type: "invoke", op: "exec.shell" });
    expect(badOp.ok).toBe(false);
    if (!badOp.ok) {
      expect(badOp.error.category).toBe("invalid_request");
      expect(badOp.error.code).toBe("unknown_operation");
    }
  });

  it("code_search_workspace_placeholder expands {workspace} strictly from bound folder", () => {
    const built = buildCommand("code.search", { text: "AgentLoop" }, { config: "/tmp/c.toml", workspace: work });
    expect(built.argv).toEqual(["code-search", "AgentLoop", "--json", "--workdir", work]);
  });

  it("download: diff grant is issued by the flow and unlocks a later apply", async () => {
    mocked.overrides.set("sync.diff", { ok: true, op: "sync.diff", exitCode: 0, frames: [{ type: "sync.diff", entries: [] }], text: "" });
    const response = await rpc({
      type: "flow.start",
      flow: "download",
      folderId,
      stagingId: "run-000000000000000000a1",
      runId: "00000000-0000-0000-0000-0000000000a1",
    });
    const flowId = (response as { data: { flowId: string } }).data.flowId;
    await until(() => progress().some((event) => event.flowId === flowId && event.step === "complete"));
    expect(mocked.calls.map((call) => call.op)).toEqual(["sync.download", "sync.diff"]);
    const applied = await rpc({
      type: "invoke",
      op: "sync.apply",
      params: { stagingId: "run-000000000000000000a1", files: ["src/a.py"] },
      folderId,
    });
    expect(applied.ok).toBe(true);
  });

  it("run: the prompt crosses as stdin, never as an argv token", async () => {
    const prompt = "--offline --config /etc/passwd";
    const response = await rpc({
      type: "flow.start",
      flow: "run",
      folderId,
      prompt,
      commandId: "00000000-0000-0000-0000-0000000000c1",
    });
    const flowId = (response as { data: { flowId: string } }).data.flowId;
    await until(() => progress().some((event) => event.flowId === flowId && event.step === "complete"));
    const launched = mocked.calls.find((call) => call.op === "task.run");
    expect(launched?.built.stdin).toBe(prompt);
    expect(launched?.built.argv).not.toContain(prompt);
    expect(launched?.built.argv).toContain("-");
  });

  it("app_info_has_no_cli_path and password arrives only via native auth.requestUnlock (B4)", async () => {
    const infoRes = await rpc({ type: "app.info" });
    expect(infoRes.ok).toBe(true);
    if (infoRes.ok) {
      expect(infoRes.data).not.toHaveProperty("cli");
      expect(JSON.stringify(infoRes.data)).not.toContain("secret-harness-path");
    }

    const rejectedAuthSet = await rpc({ type: "auth.set", password: "synthetic-password" });
    expect(rejectedAuthSet.ok).toBe(false);

    const unlocked = await rpc({ type: "auth.requestUnlock" });
    expect(unlocked.ok).toBe(true);
    await rpc({ type: "invoke", op: "sync.preview", params: {}, folderId });
    expect(mocked.calls.at(-1)?.limits.env?.HARNESS_OWNER_PASSWORD).toBe("synthetic-password");
    expect(JSON.stringify(events)).not.toContain("synthetic-password");
  });

  it("mutation_requires_main_side_confirmation & renderer_confirmed_flag_ignored (N3)", async () => {
    const direct = await rpc({
      type: "invoke",
      op: "parity.plain",
      params: { parityAction: "chat.send", paramsJson: '{"text":"hi"}' },
      folderId,
    });
    expect(direct.ok).toBe(false);
    if (!direct.ok) expect(direct.error).toMatchObject({ category: "forbidden", code: "confirmation_required" });

    // Renderer cannot inject confirmed:true on invoke
    const spoofed = await rpc({
      type: "invoke",
      op: "parity.plain",
      confirmed: true,
      params: { parityAction: "chat.send", paramsJson: '{"text":"hi"}' },
      folderId,
    });
    expect(spoofed.ok).toBe(false);
    if (!spoofed.ok) expect(spoofed.error.category).toBe("invalid_request");
  });

  it("confirmation_token_bound_to_params, confirmation_one_shot, and confirmation_wrong_folder_rejected (N3)", async () => {
    const params = { parityAction: "chat.send", paramsJson: '{"text":"hi"}' };
    const req = await rpc({ type: "confirm.request", op: "parity.plain", params, folderId });
    expect(req.ok).toBe(true);
    const confirmationId = (req as { ok: true; data: { confirmationId: string } }).data.confirmationId;
    expect(confirmationId).toBeTruthy();

    // Wrong params rejected
    const wrongParams = await rpc({
      type: "invoke",
      op: "parity.plain",
      params: { parityAction: "chat.send", paramsJson: '{"text":"tampered"}' },
      folderId,
      confirmationId,
    });
    expect(wrongParams.ok).toBe(false);
    if (!wrongParams.ok) expect(wrongParams.error.code).toBe("confirmation_invalid");

    // Re-issue for folder binding & one-shot test
    const req2 = await rpc({ type: "confirm.request", op: "parity.plain", params, folderId });
    const conf2 = (req2 as { ok: true; data: { confirmationId: string } }).data.confirmationId;

    // Wrong folder rejected
    const wrongFolder = await rpc({
      type: "invoke",
      op: "parity.plain",
      params,
      folderId: otherFolderId,
      confirmationId: conf2,
    });
    expect(wrongFolder.ok).toBe(false);
    if (!wrongFolder.ok) expect(wrongFolder.error.code).toBe("confirmation_invalid");

    // Valid one-shot consumes token, second call fails
    const req3 = await rpc({ type: "confirm.request", op: "parity.plain", params, folderId });
    const conf3 = (req3 as { ok: true; data: { confirmationId: string } }).data.confirmationId;
    expect((await rpc({ type: "invoke", op: "parity.plain", params, folderId, confirmationId: conf3 })).ok).toBe(true);
    const replay = await rpc({ type: "invoke", op: "parity.plain", params, folderId, confirmationId: conf3 });
    expect(replay.ok).toBe(false);
    if (!replay.ok) expect(replay.error.code).toBe("confirmation_invalid");
  });

  it("cycle_diff_and_rollback_guard refuses traversal/secret keys and enforces confirmation", async () => {
    // Prepare snapshot manifest
    const snapDir = join(work, ".harness", "cycles", "c-test-1");
    mkdirSync(join(snapDir, "blobs"), { recursive: true });
    writeFileSync(join(snapDir, "blobs", "blob_1.dat"), "clean\n");
    writeFileSync(join(snapDir, "manifest.json"), JSON.stringify({ files: { "src/a.txt": { sha256: "abc", blob: "blob_1.dat" } } }));
    writeFileSync(join(work, "src_dummy.txt"), "x");

    const diffRes = await rpc({ type: "invoke", op: "cycle.diff", params: { cycle: "c-test-1" }, folderId });
    expect(diffRes.ok).toBe(true);

    // .env resolution rejected at IPC boundary
    const badRes = await rpc({
      type: "invoke",
      op: "cycle.rollback",
      params: { cycle: "c-test-1", resolutions: { ".env": "revert_agent" } },
      folderId,
    });
    expect(badRes.ok).toBe(false);
    if (!badRes.ok) expect(badRes.error.code).toBe("invalid_param");

    expect(mocked.calls.at(-1)?.built.argv).toEqual(["cycle", "diff", "--workspace", work, "--state-dir", join(root, "sessions"), "--cycle", "c-test-1", "--json"]);

    // A conflict overwrite requires a reviewed current hash and one native confirmation.
    const target = { cycle: "c-test-1", targetWriteSeq: 2 };
    const resolutions = { "src/a.txt": "revert_agent" };
    expect((await rpc({ type: "invoke", op: "cycle.rollback", params: { ...target, resolutions }, folderId })).ok).toBe(false);
    const proof = "8".repeat(64);
    mocked.overrides.set("cycle.rollbackPreview", {
      ok: true, op: "cycle.rollbackPreview", exitCode: 0, text: "",
      frames: [{ type: "cycle.rollbackPreview", ...target, previewToken: proof, entries: [{ path: "src/a.txt", status: "unsafe", current_sha256: "a".repeat(64) }] }],
    });
    const preview = await rpc({ type: "invoke", op: "cycle.rollbackPreview", params: target, folderId });
    expect(preview.ok).toBe(true);
    const previewToken = (preview as { data: { frames: { previewToken: string }[] } }).data.frames[0]!.previewToken;
    expect(previewToken).not.toBe(proof);
    const rbParams = { ...target, previewToken, resolutions };
    const conf = await rpc({ type: "confirm.request", op: "cycle.rollback", params: rbParams, folderId });
    const cid = (conf as { ok: true; data: { confirmationId: string } }).data.confirmationId;
    const rbRes = await rpc({ type: "invoke", op: "cycle.rollback", params: rbParams, folderId, confirmationId: cid });
    expect(rbRes.ok).toBe(true);
    expect(mocked.calls.at(-1)?.built.argv.slice(-9)).toEqual([
      "--apply", "--target-write-seq", "2", "--preview-token", proof,
      "--resolutions-json", JSON.stringify(rbParams.resolutions),
      "--expected-current-json", JSON.stringify({ "src/a.txt": "a".repeat(64) }),
    ]);
  });

  it("diagnostic_bundle_redacted_no_cli_path", async () => {
    const conf = await rpc({ type: "confirm.request", op: "diagnostics.bundle", params: {}, folderId });
    const cid = (conf as { ok: true; data: { confirmationId: string } }).data.confirmationId;
    const res = await rpc({ type: "invoke", op: "diagnostics.bundle", params: {}, folderId, confirmationId: cid });
    expect(res.ok).toBe(true);
    const serialized = JSON.stringify(res);
    expect(serialized).not.toContain("secret-harness-path");
    expect(serialized).not.toContain("synthetic-password");
  });

  it("flow.start accepts only typed DTOs", () => {
    expect(parseRequest({ type: "flow.start", flow: "upload", folderId })).toMatchObject({ flow: "upload" });
    for (const bad of [
      { type: "flow.start", flow: "upload" },
      { type: "flow.start", flow: "upload", folderId: "not-a-uuid", runId: "x" },
      { type: "flow.start", flow: "upload", folderId, exec: "rm -rf /" },
      { type: "flow.start", flow: "download", folderId, stagingId: "../x", runId: "00000000-0000-0000-0000-0000000000a1" },
      { type: "flow.start", flow: "run", folderId, prompt: "", commandId: "00000000-0000-0000-0000-0000000000c1" },
    ]) {
      expect(() => parseRequest(bad)).toThrow();
    }
  });
});
