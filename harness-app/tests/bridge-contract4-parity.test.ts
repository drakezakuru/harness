import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { ContractError } from "../src/shared/errors";
import { parseRequest } from "../src/shared/ipc";

// Same table as harness/tests/test_v0146_i1_contract4_parity.py (Python reference validator).
const table = JSON.parse(readFileSync(resolve(__dirname, "fixtures", "contract4-launch-cases.json"), "utf8")) as {
  cases: { name: string; request: unknown; expect: string }[];
};

describe("contract 4 launch parity TS <-> Python", () => {
  for (const c of table.cases) {
    it(c.name, () => {
      if (c.expect === "ok") {
        expect(() => parseRequest(c.request)).not.toThrow();
        return;
      }
      let code = "";
      try {
        parseRequest(c.request);
      } catch (err) {
        expect(err).toBeInstanceOf(ContractError);
        code = (err as ContractError).code;
      }
      expect(code).toBe(c.expect);
    });
  }
});
