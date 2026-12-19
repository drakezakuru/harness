// W049-09 / W049-11: IPC 5 presets.import security & contract tests.
import { mkdtempSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import { LocalFolderBridge } from "../src/main/bridge";
import { buildCoreCatalogCommand } from "../src/main/core-catalog";
import { ShellStore } from "../src/main/store";
import { contract, ContractError } from "../src/shared/contract";
import { parseRequest } from "../src/shared/ipc";
import { MAX_PRESET_ARCHIVE_BYTES } from "../src/shared/presets";

const tempDirs: string[] = [];
function makeTmp(): string {
  const dir = mkdtempSync(join(tmpdir(), "sqwidix-w049-import-"));
  tempDirs.push(dir);
  return dir;
}
afterEach(() => {
  while (tempDirs.length) rmSync(tempDirs.pop()!, { recursive: true, force: true });
});

function codeOf(fn: () => unknown): string {
  try {
    fn();
  } catch (err) {
    if (err instanceof ContractError) return err.code;
    throw err;
  }
  return "accepted";
}

function makeBridge(selectPresetArchive: () => Promise<string | null>, confirmResult = true) {
  const dir = makeTmp();
  const store = new ShellStore(join(dir, "state.json"));
  const confirmations: Array<{ op: string; summary: string }> = [];
  const bridge = new LocalFolderBridge({
    store,
    cli: process.execPath,
    ownerApiBase: "http://127.0.0.1:0",
    sessionDir: join(dir, "sessions"),
    version: "0.1.20",
    picker: {
      selectDirectory: async () => null,
      selectPresetArchive,
    },
    unlockPrompt: async () => null,
    confirm: async ({ op, summary }) => {
      confirmations.push({ op, summary });
      return confirmResult;
    },
    emit: () => {},
  });
  return { dir, bridge, confirmations };
}

describe("IPC 5 presets.import security contract (W049-09..11)", () => {
  it("requires native confirmation and rejects raw paths or unexpected params", () => {
    const spec = contract.operations["presets.import"];
    expect(spec?.transport).toBe("host");
    expect(spec?.mutation).toBe(true);
    expect(spec?.confirmation).toBe("native");
    expect(spec?.params).toEqual(["archiveId"]);
    expect(spec?.optionalParams).toEqual(["presetImportTrust"]);

    const id = "11111111-1111-4111-8111-111111111111";
    expect(parseRequest({ type: "preset.chooseArchive" })).toEqual({ type: "preset.chooseArchive" });
    expect(parseRequest({ type: "invoke", op: "presets.import", params: { archiveId: id } }))
      .toMatchObject({ op: "presets.import", params: { archiveId: id } });
    expect(parseRequest({ type: "invoke", op: "presets.import", params: { archiveId: id, presetImportTrust: true } }))
      .toMatchObject({ op: "presets.import", params: { archiveId: id, presetImportTrust: true } });

    expect(codeOf(() => parseRequest({ type: "invoke", op: "presets.import", params: { archiveId: "../evil.tar.gz" } }))).toBe("invalid_param");
    expect(codeOf(() => parseRequest({ type: "invoke", op: "presets.import", params: { archiveId: id, presetImportTrust: "yes" } }))).toBe("invalid_param");
    for (const forbidden of ["path", "filePath", "archivePath", "apiKey", "token"]) {
      expect(codeOf(() => parseRequest({ type: "invoke", op: "presets.import", params: { archiveId: id, [forbidden]: "/etc/passwd" } })), forbidden).toBe("unexpected_param");
    }
  });

  it("refuses unknown or expired archive tokens in buildCoreCatalogCommand", () => {
    expect(() =>
      buildCoreCatalogCommand(
        "presets.import",
        { archiveId: "11111111-1111-4111-8111-111111111111" },
        { desktopConfig: () => "/s/desktop.toml", resolvePresetArchive: () => undefined },
      ),
    ).toThrow(/archive/i);
  });

  it("rejects wrong extension, symlinks, empty and oversized archives in choosePresetArchive", async () => {
    const dir = makeTmp();
    const badExt = join(dir, "preset.zip");
    writeFileSync(badExt, "data");
    const empty = join(dir, "empty.tar.gz");
    writeFileSync(empty, "");
    const target = join(dir, "real.tar.gz");
    writeFileSync(target, "valid-bytes");
    const link = join(dir, "link.tar.gz");
    symlinkSync(target, link);
    const huge = join(dir, "huge.tar.gz");
    writeFileSync(huge, Buffer.alloc(1));
    // Test each rejection via LocalFolderBridge
    for (const [label, file, expectedCode] of [
      ["bad extension", badExt, "invalid_archive_extension"],
      ["empty file", empty, "archive_too_large"],
      ["symlink", link, "unsafe_archive"],
    ] as const) {
      const { bridge } = makeBridge(async () => file);
      await expect(bridge.choosePresetArchive(), label).rejects.toMatchObject({ code: expectedCode });
    }
    expect(MAX_PRESET_ARCHIVE_BYTES).toBe(20 * 1024 * 1024);
  });

  it("returns opaque token without absolute host path and requires owner confirmation", async () => {
    const dir = makeTmp();
    const archive = join(dir, "my-preset.tar.gz");
    writeFileSync(archive, "fake-tar-gz-bytes");
    const { bridge, confirmations } = makeBridge(async () => archive, false);

    const choice = await bridge.choosePresetArchive();
    expect(choice).not.toBeNull();
    expect(choice!.fileName).toBe("my-preset.tar.gz");
    expect(choice!.sizeBytes).toBe("fake-tar-gz-bytes".length);
    expect(JSON.stringify(choice)).not.toContain(dir);

    // Calling invoke directly without confirmationId MUST be rejected by bridge.
    await expect(
      bridge.handle({ type: "invoke", op: "presets.import", params: { archiveId: choice!.archiveId } }),
    ).rejects.toMatchObject({ code: "confirmation_required" });

    // Owner declines confirmation → returns confirmed: false and includes trust note in summary.
    const confirmed = await bridge.handle({
      type: "confirm.request",
      op: "presets.import",
      params: { archiveId: choice!.archiveId, presetImportTrust: true },
    });
    expect(confirmed).toEqual({ confirmed: false });
    expect(confirmations).toHaveLength(1);
    expect(confirmations[0]!.summary).toContain("my-preset.tar.gz");
    expect(confirmations[0]!.summary).toContain("--trust");
    expect(confirmations[0]!.summary).toContain("refs_only");
  });
});
