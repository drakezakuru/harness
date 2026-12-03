// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import ConversationPane from "../../src/renderer/shell/ConversationPane";
import type { useStudio } from "../../src/renderer/studio";

const { failure, readStudio } = vi.hoisted(() => ({ failure: new TypeError("Simulated local Markdown import failure"), readStudio: vi.fn() }));
vi.mock("../../src/renderer/components/MarkdownView", () => { throw failure; });
vi.mock("../../src/renderer/studio", () => ({ useStudio: readStudio }));

afterEach(cleanup);

it("shows the entire assistant source as a single text node when the formatter is unavailable", async () => {
  const text = ["  **Original**\t", "", "```js", "  const слово = '<em>not HTML</em>';  ", "```", "",
    "[link](https://example.invalid) ![image](https://example.invalid/x)", '<img src="https://example.invalid/raw">', ""].join("\n");
  const thread: NonNullable<ReturnType<typeof useStudio>["thread"]> = {
    id: "test", title: "Local", folderId: null, updated: 0, running: false, agents: [], completed: 0, total: 0,
    messages: [{ id: "reply", role: "assistant", text }],
  };
  readStudio.mockReturnValue({ thread, diffOrigin: "none", diffs: [], draft: "", models: [], model: "Local review" });
  const { container } = render(<ConversationPane />, { onCaughtError(error) {
    // Vitest wraps a rejected mock factory with the original error as its cause.
    expect(error instanceof Error && error.cause).toBe(failure);
    console.warn(failure.message);
  } });
  await screen.findByRole("status");
  const source = container.querySelector(".hc-assistant .hc-plain");
  expect(source?.textContent).toBe(text);
  expect(source?.childNodes).toHaveLength(1);
  expect(source?.firstChild?.nodeType).toBe(Node.TEXT_NODE);
  expect(container.querySelector(".hc-assistant :is(a, img, iframe, button)")).toBeNull();
});
