import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { expect, it, vi } from "vitest";
import { LocalFolderBridge } from "../src/main/bridge";
import { ShellStore } from "../src/main/store";

it("cannot save a changed provider or model without native consent, even without a key file", async () => {
  const root = mkdtempSync(join(tmpdir(), "sqwidix-model-consent-"));
  const store = new ShellStore(join(root, "shell.json"));
  const confirm = vi.fn().mockResolvedValueOnce(false).mockResolvedValueOnce(true).mockResolvedValueOnce(false);
  const bridge = new LocalFolderBridge({ cli: "/bin/false", sessionDir: join(root, "sessions"),
    ownerApiBase: "https://owner.example", store, confirm, picker: { selectDirectory: async () => null } });
  const save = (baseUrl: string, model: string) => bridge.rpc({ type: "invoke", op: "model.save", params: { baseUrl, model } });
  try {
    const initial = store.modelProfile();
    const denied = await save("https://provider.example/v1", "model-a");
    expect(denied).toMatchObject({ ok: false, error: { code: "confirmation_required" } });
    expect(store.modelProfile()).toEqual(initial);

    expect(await save("https://provider.example/v1", "model-a")).toMatchObject({ ok: true });
    expect(store.modelProfile()).toEqual({ baseUrl: "https://provider.example/v1", model: "model-a" });

    expect(await save("https://provider.example/v1", "model-b")).toMatchObject({ ok: false });
    expect(store.modelProfile().model).toBe("model-a");
    expect(confirm).toHaveBeenCalledTimes(3);
    expect(confirm.mock.calls[2]?.[0].summary).toContain("model-b");
  } finally {
    await bridge.shutdown();
    rmSync(root, { recursive: true, force: true });
  }
});
