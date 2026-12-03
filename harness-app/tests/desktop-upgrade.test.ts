import { chmodSync, linkSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import { desktopEnv, resolveDesktopDataDir } from "../src/main/desktop-data";
import { ShellStore } from "../src/main/store";

const roots: string[] = [];
afterEach(() => {
  for (const path of roots.splice(0)) rmSync(path, { recursive: true, force: true });
  vi.unstubAllEnvs();
});

function fixture() {
  const base = mkdtempSync(join(tmpdir(), "sqwidix-electron-upgrade-"));
  roots.push(base);
  const current = join(base, "Sqwidix");
  const legacy = join(base, "Harness Desktop");
  return { base, current, legacy };
}

const folderId = "11111111-1111-4111-8111-111111111111";
const taskId = "22222222-2222-4222-8222-222222222222";
const json = (path: string, data: unknown) => writeFileSync(path, JSON.stringify(data), { mode: 0o600 });

describe.skipIf(process.platform === "win32")("Electron legacy userData", () => {
  it("retains folders, profile and checkpoints in place across repeated opens", () => {
    const { base, current, legacy } = fixture();
    // Chromium can create userData before Electron is ready: its cache is not app state.
    mkdirSync(join(current, "Local Storage"), { recursive: true, mode: 0o700 });
    const folder = { id: folderId, name: "Legacy project", path: join(base, "project") };
    const profile = { model: "legacy-fixture", baseUrl: "https://fixture.invalid/v1", keyFile: join(base, "do-not-open.key") };
    const checkpoint = join(legacy, "sessions", "test-session", "checkpoint.json");
    const file = join(legacy, "shell.json");
    mkdirSync(join(legacy, "sessions", "test-session"), { recursive: true, mode: 0o700 });
    json(checkpoint, { step: 3, ownPath: checkpoint });
    json(file, { folders: [folder], modelProfile: profile, tasks: { [taskId]: folderId } });
    json(join(legacy, "owner.json"), { ownerApiBase: "https://fixture.invalid" });
    for (let run = 0; run < 2; run++) {
      const selected = resolveDesktopDataDir(current);
      expect(selected).toBe(legacy);
      const store = new ShellStore(join(selected, "shell.json"));
      expect(store.folders()).toEqual([folder]);
      expect(store.folderOfTask(taskId)).toBe(folderId);
      expect(store.modelProfile()).toEqual(profile);
      expect(JSON.parse(readFileSync(join(selected, "sessions", "test-session", "checkpoint.json"), "utf8")))
        .toEqual({ step: 3, ownPath: checkpoint });
    }
    expect(() => readFileSync(join(current, "shell.json"))).toThrow(/ENOENT/);
    expect(resolveDesktopDataDir(current, false)).toBe(current); // Explicitly isolated launch.
  });

  it("supports the old package-name directory and prefers a populated new profile", () => {
    const { base, current } = fixture();
    expect(resolveDesktopDataDir(current)).toBe(current);
    const alternate = join(base, "harness-desktop");
    mkdirSync(alternate, { mode: 0o700 });
    json(join(alternate, "shell.json"), { folders: [] });
    expect(resolveDesktopDataDir(current)).toBe(alternate);
    mkdirSync(current, { mode: 0o700 });
    json(join(current, "shell.json"), { folders: [], marker: "new" });
    expect(resolveDesktopDataDir(current)).toBe(current);
    expect(JSON.parse(readFileSync(join(current, "shell.json"), "utf8")).marker).toBe("new");
  });

  it.each(["profile symlink", "current symlink", "nested symlink", "hardlink", "writable profile", "writable session file"])(
    "refuses %s without changing the target", kind => {
      const { base, current, legacy } = fixture();
      const outside = join(base, "outside.json");
      json(outside, { sentinel: true });
      if (kind === "profile symlink" || kind === "current symlink") {
        const external = join(base, "outside");
        mkdirSync(external, { mode: 0o700 });
        symlinkSync(external, kind === "current symlink" ? current : legacy, "dir");
      } else {
        const sessions = join(legacy, "sessions");
        mkdirSync(sessions, { recursive: true, mode: 0o700 });
        if (kind === "nested symlink") symlinkSync(outside, join(sessions, "checkpoint.json"));
        if (kind === "hardlink") linkSync(outside, join(legacy, "shell.json"));
        if (kind === "writable profile") chmodSync(legacy, 0o777);
        if (kind === "writable session file") {
          const nested = join(sessions, "checkpoint.json");
          json(nested, { step: 3 });
          chmodSync(nested, 0o666);
        }
      }
      expect(() => resolveDesktopDataDir(current)).toThrow(/unsafe path or permissions/);
      expect(JSON.parse(readFileSync(outside, "utf8"))).toEqual({ sentinel: true });
    },
  );
});

it.each(["CLI", "OWNER_API_BASE", "DEV_URL"] as const)("prefers SQWIDIX_%s but accepts the old host setting", setting => {
  vi.stubEnv(`HARNESS_${setting}`, "legacy-value");
  vi.stubEnv(`SQWIDIX_${setting}`, "new-value");
  expect(desktopEnv(setting)).toBe("new-value");
  vi.stubEnv(`SQWIDIX_${setting}`, "");
  expect(desktopEnv(setting)).toBe("legacy-value");
});
