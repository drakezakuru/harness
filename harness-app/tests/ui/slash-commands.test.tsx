// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { parseCycleTrigger } from "../../src/renderer/cycle/store";

describe("Cycle slash command trigger parser", () => {
  it("matches /cycle, /цикл, cycle:, цикл: with priority over quality shift and extracts trimmed goal", () => {
    expect(parseCycleTrigger("/cycle Fix auth race")).toBe("Fix auth race");
    expect(parseCycleTrigger("/цикл Почини тест")).toBe("Почини тест");
    expect(parseCycleTrigger("cycle: Refactor module")).toBe("Refactor module");
    expect(parseCycleTrigger("цикл: Аудит безопасности")).toBe("Аудит безопасности");
    expect(parseCycleTrigger("/cycle")).toBe("");
    expect(parseCycleTrigger("work for 3 hours")).toBeNull();
  });
});
