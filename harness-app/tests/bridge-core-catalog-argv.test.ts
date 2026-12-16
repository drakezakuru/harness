import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import {
  buildCoreCatalogCommand, coreDocument, coreErrorOf, isFrame, normalizeCoreCatalogOutput, type CoreCatalogOp,
} from "../src/main/core-catalog";
import { coreCliError } from "../src/shared/errors";

// Shared with harness/tests/test_v0146_i1_cli_catalog.py, which runs these argv against the real core CLI.
interface Step {
  id: string;
  op: CoreCatalogOp;
  params: Record<string, unknown>;
  folder?: boolean;
  argv: string[];
  stdin?: Record<string, unknown>;
  exit: number;
  sample?: unknown;
  expectFrame?: Record<string, unknown>;
  errorCode?: string;
}
const table = JSON.parse(readFileSync(resolve(__dirname, "fixtures", "core-catalog-argv.json"), "utf8")) as { steps: Step[] };

const ctx = (folder: boolean) => ({
  desktopConfig: () => "{config}",
  ...(folder ? { folder: { path: "{workdir}", config: () => "{folderConfig}" } } : {}),
});

describe("core catalog argv table (main <-> real core CLI)", () => {
  for (const step of table.steps) {
    it(step.id, () => {
      const built = buildCoreCatalogCommand(step.op, step.params, ctx(step.folder === true));
      expect(built.argv).toEqual(step.argv);
      if (step.stdin) expect(JSON.parse(built.stdin!)).toEqual(step.stdin);
      else expect(built.stdin).toBeUndefined();

      if (step.errorCode) {
        // The core prints one JSON error document on stdout; main maps it to a typed bridge error.
        const text = JSON.stringify({ ok: false, error: "x", code: step.errorCode, message: "refused" });
        const err = coreCliError(built.family, step.exit, coreErrorOf([], text));
        expect(err.code).toBe(step.errorCode);
        expect(err.message).toBe("refused");
        return;
      }
      const frame = normalizeCoreCatalogOutput(step.op, coreDocument([], JSON.stringify(step.sample)), step.params, built.saved);
      expect(isFrame(frame)).toBe(true);
      if (step.expectFrame) {
        const row = frame as unknown as Record<string, unknown>;
        expect(row["subagent"] ?? row["preset"]).toMatchObject(step.expectFrame);
      }
    });
  }
});
