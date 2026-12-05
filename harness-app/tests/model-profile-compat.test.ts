// WS2: a saved profile outranks the built-in default, and unrelated fields are tolerated.
// 0.0.2-0.0.4 shell.json files must keep loading exactly as before.
import { mkdtempSync, readFileSync, rmSync, writeFileSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { expect, it } from "vitest";
import { ShellStore } from "../src/main/store";

function withStore(contents: unknown) {
  const root = mkdtempSync(join(tmpdir(), "sqwidix-legacy-profile-"));
  const file = join(root, "shell.json");
  writeFileSync(file, JSON.stringify(contents), { mode: 0o600 });
  return { root, file, store: new ShellStore(file) };
}

it("falls back to the built-in model profile only when nothing was saved", () => {
  const { root, store } = withStore({ folders: [], tasks: {}, rollbacks: {} });
  try {
    expect(store.hasSavedModelProfile()).toBe(false);
    expect(store.modelProfile()).toEqual({ baseUrl: "http://127.0.0.1:12040/v1", model: "deepseek-v4.1-flash-1017" });
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

it("keeps an old profile that carries extra fields", () => {
  const saved = {
    baseUrl: "https://api.zakapi.tech/v1",
    model: "free/deepseek/deepseek-v4.1-flash-1017:free",
    keyFile: "/home/user/.config/sqwidix/provider.key",
    temperature: 0.2, // field from a future/older build
    provider: "zakapi",
  };
  const { root, store } = withStore({ folders: [], tasks: {}, rollbacks: {}, modelProfile: saved });
  try {
    expect(store.hasSavedModelProfile()).toBe(true);
    expect(store.modelProfile()).toEqual({
      baseUrl: "https://api.zakapi.tech/v1",
      model: "free/deepseek/deepseek-v4.1-flash-1017:free",
      keyFile: "/home/user/.config/sqwidix/provider.key",
    });
    // Unknown fields are dropped on read, not carried into the live profile.
    expect(store.modelProfile()).not.toHaveProperty("temperature");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

it("keeps an old profile without keyFile and does not invent one", () => {
  const { root, store } = withStore({
    folders: [], tasks: {}, rollbacks: {},
    modelProfile: { baseUrl: "https://provider.example/v1", model: "legacy-model" },
  });
  try {
    expect(store.modelProfile()).toEqual({ baseUrl: "https://provider.example/v1", model: "legacy-model" });
    expect(store.modelProfile().keyFile).toBeUndefined();
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

it("replaces the built-in default with the saved profile, never the other way round", () => {
  const { root, store } = withStore({
    folders: [], tasks: {}, rollbacks: {},
    modelProfile: { baseUrl: "https://api.zakapi.tech/v1", model: "free/deepseek/deepseek-v4.1-flash-1017:free" },
  });
  try {
    expect(store.modelProfile().model).toBe("free/deepseek/deepseek-v4.1-flash-1017:free");
    expect(store.modelProfile().model).not.toBe("deepseek-v4.1-flash-1017");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

it("loads a 0.0.2-era file that has folders and tasks but no model section", () => {
  const folder = { id: "0b8f0f8e-6a1a-4f2b-9a55-3c1f0f9f1111", path: "/home/user/work", name: "work" };
  const { root, store } = withStore({
    folders: [folder],
    tasks: { "11111111-1111-4111-8111-111111111111": folder.id },
  });
  try {
    expect(store.folders()).toEqual([folder]);
    expect(store.hasSavedModelProfile()).toBe(false);
    expect(store.modelProfile()).toEqual({ baseUrl: "http://127.0.0.1:12040/v1", model: "deepseek-v4.1-flash-1017" });
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

it("writes the profile back as mode 0600 without touching saved values", () => {
  const { root, store } = withStore({ folders: [], tasks: {}, rollbacks: {} });
  try {
    store.saveModelProfile({ baseUrl: "https://provider.example/v1", model: "legacy-model" });
    expect(store.modelProfile()).toEqual({ baseUrl: "https://provider.example/v1", model: "legacy-model" });
    expect(statSync(join(root, "shell.json")).mode & 0o777).toBe(0o600);
    expect(JSON.parse(readFileSync(join(root, "shell.json"), "utf8")).modelProfile).toEqual({
      baseUrl: "https://provider.example/v1", model: "legacy-model",
    });
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});
