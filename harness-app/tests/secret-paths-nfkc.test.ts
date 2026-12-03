import { expect, it } from "vitest";
import { isSecretPath } from "../src/shared/secretPaths.generated";

it.each([
  ["fixture/．ｅｎｖ", true],
  ["fixture/report.txt：sample", true],
  ["fixture/ｒｅｐｏｒｔ．ｔｘｔ", false],
] as const)("normalizes Unicode before checking the generated policy for %s", (path, denied) => {
  expect(isSecretPath(path)).toBe(denied);
});
