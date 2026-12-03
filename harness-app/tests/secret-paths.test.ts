import { describe, expect, it } from "vitest";
import { safeRelPath } from "../src/shared/contract";
import { isSecretPath } from "../src/shared/secretPaths.generated";
import { isExcluded } from "../src/main/guard";

describe("canonical secret paths & VCS/config exclusions (N1, N2)", () => {
  it("blocks secret paths consistently across layers", () => {
    const secrets = [
      ".env",
      ".env.local",
      ".env.production",
      "keys/id_ed25519",
      "keys/id_rsa",
      "certs/server.pem",
      "secrets/credentials.json",
      "secrets.yaml",
      ".ssh/authorized_keys",
      ".ssh/known_hosts",
      "sub/..\\.env",
      ".env ",
      ".env.",
      "src/app.ts:secret",
    ];
    for (const p of secrets) {
      expect(isSecretPath(p), p).toBe(true);
      expect(isExcluded(p), p).toBe(true);
      expect(safeRelPath(p), p).toBe(false);
    }
  });

  it("blocks .git and CLI config files from write/resolutions while allowing .gitignore", () => {
    for (const bad of [
      ".git/config",
      ".git/hooks/pre-commit",
      ".harness/cycles/c-1/manifest.json",
      "harness.toml",
      "desktop.toml",
      "../escape.ts",
      "/abs/path.ts",
    ]) {
      expect(safeRelPath(bad), bad).toBe(false);
    }
    expect(safeRelPath(".gitignore")).toBe(true);
    expect(safeRelPath("src/main/index.ts")).toBe(true);
    expect(isExcluded("src/main/index.ts")).toBe(false);
  });
});
