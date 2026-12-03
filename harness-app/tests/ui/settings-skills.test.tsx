// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import SkillsSection from "../../src/renderer/settings/SkillsSection";

afterEach(cleanup);

describe("Settings SkillsSection", () => {
  it("supports progressive SKILL.md inspect preview and sha256 trust toggle", () => {
    render(
      <LanguageProvider>
        <SkillsSection />
      </LanguageProvider>,
    );

    expect(screen.getByText("bugfix-triage")).toBeTruthy();
    expect(screen.getByText(/Remote skills\.search is disabled offline/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Inspect" }));
    expect(screen.getByRole("region", { name: "Skill preview" })).toBeTruthy();

    const trustBtn = screen.getByRole("button", { name: "Trusted" });
    fireEvent.click(trustBtn);
    expect(screen.getByRole("button", { name: "Trust sha256" })).toBeTruthy();
  });
});
