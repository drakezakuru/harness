import { chmodSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, realpathSync, rmSync, statSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { afterEach, expect, it, vi } from "vitest";
import { LocalFolderBridge } from "../src/main/bridge";
import { ShellStore } from "../src/main/store";
import type { InvokeResult } from "../src/shared/ipc";

const input = "fixture-only-model-input";
const second = "fixture-only-second-input";
const baseUrl = "https://provider.invalid/v1";
const target = { baseUrl, model: "fixture-model" };
const roots: string[] = [];
const bridges: LocalFolderBridge[] = [];
afterEach(async () => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  for (const bridge of bridges.splice(0)) await bridge.shutdown();
  for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true });
});

function setup() {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "sqwidix-key-")));
  roots.push(root);
  const sessionDir = join(root, "sessions");
  const credentials = join(sessionDir, "model-credentials");
  const shellPath = join(root, "shell.json");
  const store = new ShellStore(shellPath);
  const confirm = vi.fn(async (_: { summary: string }) => true);
  const emit = vi.fn();
  const opts = { cli: "/bin/false", sessionDir, ownerApiBase: "https://owner.invalid", picker: { selectDirectory: async () => null }, store, confirm, emit };
  const bridge = new LocalFolderBridge(opts);
  bridges.push(bridge);
  const invoke = (op: string, params = {}) => bridge.rpc({ type: "invoke", op, params });
  const stage = async (modelKeyInput = input) => {
    const result = await invoke("model.stageKey", { modelKeyInput });
    expect(result.ok).toBe(true);
    if (!result.ok) throw Error("key staging failed");
    const frame = (result.data as InvokeResult).frames[0]!;
    expect(frame).toEqual({ type: "model.stageKey", modelKeyId: expect.any(String), keyFileName: null });
    expect(JSON.stringify(result)).not.toContain(modelKeyInput);
    return frame.modelKeyId as string;
  };
  return { bridge, root, opts, sessionDir, credentials, shellPath, store, confirm, emit, invoke, stage };
}

it("stages only in memory, sends credentials only during an approved test, and creates a private file on approved save", async () => {
  const { opts, credentials, shellPath, store, confirm, emit, invoke, stage } = setup();
  const fetch = vi.fn(async (_url: string, _options: RequestInit) => new Response(JSON.stringify({ data: [{ id: target.model }], description: input }), { status: 200 }));
  vi.stubGlobal("fetch", fetch);
  expect(await invoke("model.get")).toMatchObject({ ok: true, data: { frames: [{ configured: false }] } });
  const modelKeyId = await stage();
  const params = { ...target, modelKeyId };
  expect(confirm).not.toHaveBeenCalled();
  expect(fetch).not.toHaveBeenCalled();
  expect(existsSync(shellPath) || existsSync(credentials)).toBe(false);

  confirm.mockResolvedValueOnce(false);
  expect(await invoke("model.test", params)).toMatchObject({ ok: false, error: { code: "confirmation_required" } });
  expect(fetch).not.toHaveBeenCalled();
  const tested = await invoke("model.test", params);
  expect(tested).toMatchObject({ ok: true, data: { frames: [{ reachable: true, statusCode: 200 }] } });
  expect(fetch).toHaveBeenCalledExactlyOnceWith(`${baseUrl}/models`, expect.objectContaining({ method: "GET", redirect: "manual", headers: { Authorization: `Bearer ${input}` } }));
  expect(await invoke("model.test", { ...params, model: "missing" })).toMatchObject({
    ok: true, data: { frames: [{ reachable: false, statusCode: 200, modelListed: false }] },
  });
  expect(JSON.stringify(tested)).not.toContain(input);
  expect(existsSync(shellPath) || existsSync(credentials)).toBe(false);

  confirm.mockResolvedValueOnce(false);
  expect(await invoke("model.save", params)).toMatchObject({ ok: false, error: { code: "confirmation_required" } });
  expect(existsSync(shellPath) || existsSync(credentials)).toBe(false);
  const saved = await invoke("model.save", params);
  expect(saved).toMatchObject({ ok: true, data: { frames: [{ ...target, configured: true, hasKeyFile: true, keyFileName: null }] } });
  expect(JSON.stringify([saved, confirm.mock.calls, emit.mock.calls])).not.toContain(input);
  expect(fetch).toHaveBeenCalledTimes(2);
  const path = store.modelProfile().keyFile!;
  expect(dirname(path)).toBe(credentials);
  expect(statSync(credentials).mode & 0o777).toBe(0o700);
  expect(statSync(path).mode & 0o777).toBe(0o600);
  expect(readFileSync(path, "utf8")).toBe(["SQWIDIX", "API", `KEY=${input}\n`].join("_"));
  expect(readFileSync(shellPath, "utf8")).not.toContain(input);
  expect(new ShellStore(shellPath).modelProfile().keyFile).toBe(path);
  const restarted = new LocalFolderBridge({ ...opts, store: new ShellStore(shellPath) });
  bridges.push(restarted);
  expect(await restarted.rpc({ type: "invoke", op: "model.get" })).toMatchObject({ ok: true, data: { frames: [{ configured: true, hasKeyFile: true, keyFileName: null }] } });
  expect(await invoke("model.save", params)).toMatchObject({ ok: false, error: { code: "model_key_selection_expired" } });
});

it("rejects malformed, expired, replaced and closed selections without revealing key text", async () => {
  const { bridge, confirm, credentials, invoke, stage } = setup();
  vi.useFakeTimers();
  const malformed = [`${input}\n`, `"${input}"`, `${input} another line`, input.repeat(512)];
  for (const modelKeyInput of malformed) {
    const result = await invoke("model.stageKey", { modelKeyInput });
    expect(result).toMatchObject({ ok: false, error: { code: "invalid_model_key_input" } });
    expect(JSON.stringify(result)).not.toContain(input);
  }
  const expired = await stage();
  vi.advanceTimersByTime(5 * 60_000);
  expect(await invoke("model.test", { ...target, modelKeyId: expired })).toMatchObject({ ok: false, error: { code: "model_key_selection_expired" } });
  const replaced = await stage();
  const modelKeyId = await stage(second);
  expect(await invoke("model.save", { ...target, modelKeyId: replaced })).toMatchObject({ ok: false, error: { code: "model_key_selection_expired" } });
  let allow!: (value: boolean) => void;
  confirm.mockReturnValueOnce(new Promise<boolean>(resolve => { allow = resolve; }));
  const saving = invoke("model.save", { ...target, modelKeyId });
  expect(confirm).toHaveBeenCalledTimes(1);
  bridge.clearModelKeySelection();
  allow(true);
  expect(await saving).toMatchObject({ ok: false, error: { code: "model_profile_changed" } });
  expect(existsSync(credentials)).toBe(false);
});

it("refuses a symlink or permissive credentials directory and removes only the newly created file if profile saving fails", async () => {
  const { root, credentials, invoke, stage, store } = setup();
  const modelKeyId = await stage();
  const params = { ...target, modelKeyId };
  const foreign = join(root, "not-credential-storage");
  mkdirSync(foreign, { mode: 0o700 });
  symlinkSync(foreign, credentials);
  expect(await invoke("model.save", params)).toMatchObject({ ok: false, error: { code: "model_key_storage_unavailable" } });
  expect(readdirSync(foreign)).toEqual([]);
  rmSync(credentials);
  mkdirSync(credentials, { mode: 0o700 });
  chmodSync(credentials, 0o755);
  expect(await invoke("model.save", params)).toMatchObject({ ok: false, error: { code: "model_key_storage_unavailable" } });
  chmodSync(credentials, 0o700);
  const save = vi.spyOn(store, "saveModelProfile").mockImplementationOnce(() => { throw new Error(input); });
  const rejected = await invoke("model.save", params);
  expect(rejected).toMatchObject({ ok: false, error: { code: "model_profile_save_failed" } });
  expect(JSON.stringify(rejected)).not.toContain(input);
  expect(readdirSync(credentials)).toEqual([]);
  expect(store.hasSavedModelProfile()).toBe(false);
  save.mockRestore();
  expect(await invoke("model.save", params)).toMatchObject({ ok: true });
});
