// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { BtwPopover, parseBtwCommand } from "../../src/renderer/components/BtwPopover";
import {
  CARD_IFRAME_SANDBOX,
  InteractiveReplyCard,
  verifyHumanGesture,
} from "../../src/renderer/components/InteractiveReplyCard";
import LocalReplyCard from "../../src/renderer/components/LocalReplyCard";
import SuggestionChips, { normalizeSuggestionChips } from "../../src/renderer/components/SuggestionChips";
import { EscapeLayerProvider, EscapeLayerStack, useEscapeLayer } from "../../src/renderer/shell/escapeLayers";
import { appendQuoteToDraft, formatMarkdownBlockquote } from "../../src/renderer/shell/quoteSelection";
import StudioShell from "../../src/renderer/shell/StudioShell";
import { StudioProvider } from "../../src/renderer/studio";

afterEach(() => {
  cleanup();
  localStorage.clear();
  window.getSelection()?.removeAllRanges();
});

describe("H08-S02-05: EscapeLayerStack", () => {
  it("closes only the topmost layer in LIFO order without resetting lower layers", () => {
    const stack = new EscapeLayerStack();
    const closed: string[] = [];
    stack.push("inspector", () => closed.push("inspector"));
    stack.push("drawer", () => closed.push("drawer"));
    stack.push("popover", () => closed.push("popover"));

    expect(stack.openLayers.map((l) => l.id)).toEqual(["inspector", "drawer", "popover"]);

    const preventDefault = vi.fn();
    const handled1 = stack.handleEscape({
      key: "Escape",
      defaultPrevented: false,
      ctrlKey: false,
      metaKey: false,
      altKey: false,
      shiftKey: false,
      target: document.body,
      preventDefault,
    });
    expect(handled1).toBe(true);
    expect(preventDefault).toHaveBeenCalledTimes(1);
    expect(closed).toEqual(["popover"]);
    expect(stack.openLayers.map((l) => l.id)).toEqual(["inspector", "drawer"]);

    stack.handleEscape({
      key: "Escape",
      defaultPrevented: false,
      ctrlKey: false,
      metaKey: false,
      altKey: false,
      shiftKey: false,
      target: document.body,
      preventDefault,
    });
    expect(closed).toEqual(["popover", "drawer"]);
    expect(stack.openLayers.map((l) => l.id)).toEqual(["inspector"]);
  });

  it("does not hijack defaultPrevented events, IME events, or data-escape-owner targets", () => {
    const stack = new EscapeLayerStack();
    const onClose = vi.fn();
    stack.push("lower-panel", onClose);

    // 1. defaultPrevented
    expect(
      stack.handleEscape({
        key: "Escape",
        defaultPrevented: true,
        ctrlKey: false,
        metaKey: false,
        altKey: false,
        shiftKey: false,
        target: document.body,
        preventDefault: vi.fn(),
      }),
    ).toBe(false);

    // 2. IME composing
    expect(
      stack.handleEscape({
        key: "Escape",
        defaultPrevented: false,
        isComposing: true,
        ctrlKey: false,
        metaKey: false,
        altKey: false,
        shiftKey: false,
        target: document.body,
        preventDefault: vi.fn(),
      }),
    ).toBe(false);

    // 3. data-escape-owner descendant
    const owner = document.createElement("div");
    owner.setAttribute("data-escape-owner", "custom-dialog");
    const input = document.createElement("input");
    owner.appendChild(input);
    document.body.appendChild(owner);
    try {
      expect(
        stack.handleEscape({
          key: "Escape",
          defaultPrevented: false,
          ctrlKey: false,
          metaKey: false,
          altKey: false,
          shiftKey: false,
          target: input,
          preventDefault: vi.fn(),
        }),
      ).toBe(false);
    } finally {
      owner.remove();
    }

    expect(onClose).not.toHaveBeenCalled();
    expect(stack.size).toBe(1);
  });

  it("integrates with React useEscapeLayer hook", () => {
    const closed: string[] = [];
    function LayerHarness({ topOpen }: { topOpen: boolean }) {
      useEscapeLayer("base", true, () => closed.push("base"));
      useEscapeLayer("top", topOpen, () => closed.push("top"));
      return <div />;
    }

    const { rerender } = render(
      <EscapeLayerProvider>
        <LayerHarness topOpen={true} />
      </EscapeLayerProvider>,
    );
    fireEvent.keyDown(window, { key: "Escape" });
    expect(closed).toEqual(["top"]);

    rerender(
      <EscapeLayerProvider>
        <LayerHarness topOpen={false} />
      </EscapeLayerProvider>,
    );
    fireEvent.keyDown(window, { key: "Escape" });
    expect(closed).toEqual(["top", "base"]);
  });
});

describe("H08-S02-08: Non-blocking SuggestionChips", () => {
  it("caps to 1-2 chips, enforces blocking=false, and dispatches prompt on click", () => {
    const normalized = normalizeSuggestionChips([
      { label: "Run tests", description: "Verify suite", prompt: "run tests" },
      { label: "Review diff", description: "Inspect patch", prompt: "open diff" },
      { label: "Overflow", description: "Should drop", prompt: "overflow" },
    ]);
    expect(normalized).toHaveLength(2);
    expect(normalized.every((c) => c.blocking === false)).toBe(true);

    const onSelect = vi.fn();
    render(
      <StudioProvider>
        <SuggestionChips chips={normalized} onSelect={onSelect} />
      </StudioProvider>,
    );
    const group = screen.getByRole("group", { name: "Suggested next actions" });
    expect(group.getAttribute("data-blocking")).toBe("false");
    const buttons = within(group).getAllByRole("button");
    expect(buttons).toHaveLength(2);

    fireEvent.click(buttons[0]!);
    expect(onSelect).toHaveBeenCalledWith("run tests", expect.objectContaining({ label: "Run tests", blocking: false }));
  });
});

describe("H08-S04-09: Summary card sandbox + human-gesture verification", () => {
  it("enforces sandbox=allow-scripts without allow-same-origin and requires trusted gesture", () => {
    expect(CARD_IFRAME_SANDBOX).toBe("allow-scripts");
    expect(CARD_IFRAME_SANDBOX).not.toContain("allow-same-origin");
    expect(verifyHumanGesture({ isTrusted: false })).toBe(false);
    expect(verifyHumanGesture({ isTrusted: true })).toBe(true);

    const onAction = vi.fn();
    render(
      <InteractiveReplyCard
        requireHumanGesture
        card={{
          title: "Release Summary",
          summary: "All checks passed",
          html: "<p>Summary body</p><button data-action-id='ship' data-payload='ship-now'>Ship</button>",
          actions: [{ id: "ship", label: "Ship release", payload: "ship-now", requiresHumanGesture: true }],
        }}
        onAction={onAction}
      />,
    );

    const iframe = screen.getByTitle("Release Summary") as HTMLIFrameElement;
    expect(iframe.getAttribute("sandbox")).toBe("allow-scripts");
    expect(iframe.getAttribute("sandbox")).not.toContain("allow-same-origin");
    expect(iframe.getAttribute("srcdoc")).toContain("e.isTrusted!==true");

    // Synthetic button click (isTrusted=false) must be blocked when requireHumanGesture=true
    const btn = screen.getByRole("button", { name: "Ship release" });
    expect(btn.getAttribute("data-requires-human-gesture")).toBe("true");
    fireEvent.click(btn);
    expect(onAction).not.toHaveBeenCalled();

    // Untrusted postMessage must be ignored
    window.dispatchEvent(
      new MessageEvent("message", {
        data: { type: "sqwidix.card.action", id: "ship", payload: "spoofed", isTrusted: false, userGesture: false },
      }),
    );
    expect(onAction).not.toHaveBeenCalled();

    expect(iframe.getAttribute("srcdoc")).toMatch(/script-src .nonce-/);
    // The card-owned frame identifies the action; payload comes from the card model.
    window.dispatchEvent(
      new MessageEvent("message", {
        source: iframe.contentWindow,
        data: { type: "harness.card.action", id: "ship" },
      }),
    );
    expect(onAction).toHaveBeenCalledWith("ship-now", expect.objectContaining({ id: "ship" }));
  });

  it("uses a passive LocalReplyCard iframe and keeps action controls outside", () => {
    const onAction = vi.fn();
    render(
      <StudioProvider>
        <LocalReplyCard
          summary="Done"
          theme="dark"
          card={{
            title: "Worker Card",
            html: "<p>Finished</p>",
            interactive: true,
            requireHumanGesture: true,
            actions: [{ label: "Apply", payload: "apply-now", requiresHumanGesture: true }],
          }}
          onAction={onAction}
        />
      </StudioProvider>,
    );
    const iframe = screen.getByTitle("Worker Card");
    expect(iframe.getAttribute("sandbox")).toBe("");
    expect(iframe.getAttribute("srcdoc")).toContain("script-src 'none'");

    const applyBtn = screen.getByRole("button", { name: "Apply" });
    expect(applyBtn.getAttribute("data-requires-human-gesture")).toBe("true");
    fireEvent.click(applyBtn);
    expect(onAction).not.toHaveBeenCalled();

    // A passive preview never dispatches a message into the host.
    window.dispatchEvent(
      new MessageEvent("message", {
        data: { type: "sqwidix.card.action", id: "apply", payload: "apply-now", isTrusted: true, userGesture: true },
      }),
    );
    expect(onAction).not.toHaveBeenCalled();
  });
});

describe("H08-S07-06: Quote into input («Цитировать в ввод»)", () => {
  it("formats single and multi-line selections as markdown blockquotes", () => {
    expect(formatMarkdownBlockquote("hello world")).toBe("> hello world");
    expect(formatMarkdownBlockquote("line 1\n\nline 2")).toBe("> line 1\n>\n> line 2");
    expect(appendQuoteToDraft("", "quoted text")).toBe("> quoted text\n\n");
    expect(appendQuoteToDraft("Existing draft", "second quote")).toBe("Existing draft\n\n> second quote\n\n");
  });

  it("quotes selected text from an assistant response into the composer input", async () => {
    render(
      <StudioProvider>
        <StudioShell />
      </StudioProvider>,
    );
    // Open the example thread which contains an assistant response
    const actionsSummary = screen.getByLabelText("Local actions");
    fireEvent.click(actionsSummary);
    fireEvent.click(screen.getByRole("button", { name: "Open example thread" }));

    const assistantContainer = document.querySelector(".hc-assistant") as HTMLElement;
    expect(assistantContainer).toBeTruthy();
    const paragraph = await waitFor(() => {
      const node = assistantContainer.querySelector(".hc-markdown p");
      expect(node).toBeTruthy();
      return node!;
    });
    const expectedSnippet = (paragraph.textContent ?? "").trim().slice(0, 24);
    expect(expectedSnippet.length).toBeGreaterThan(0);

    // Select a text node inside the assistant response
    const range = document.createRange();
    range.selectNodeContents(paragraph);
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    fireEvent.mouseUp(assistantContainer);

    const quoteBtn = await screen.findByRole("button", { name: "Quote into input" });
    fireEvent.click(quoteBtn);

    const composer = screen.getByRole("textbox", { name: "Message" }) as HTMLTextAreaElement;
    expect(composer.value.startsWith("> ")).toBe(true);
    expect(composer.value).toContain(expectedSnippet);
  });
});

describe("H08-S01-11 + H08-S04-16: /btw ephemeral side-question popover + EscapeLayerStack", () => {
  it("parses /btw commands cleanly", () => {
    expect(parseBtwCommand("/btw what port does vite use?")).toBe("what port does vite use?");
    expect(parseBtwCommand("/BTW   quick check  ")).toBe("quick check");
    expect(parseBtwCommand("/btw")).toBe("");
    expect(parseBtwCommand("normal message")).toBeNull();
    expect(parseBtwCommand("/btwnot")).toBeNull();
  });

  it("opens ephemeral /btw popover without adding to transcript and closes before lower inspector on Escape", () => {
    render(
      <StudioProvider>
        <StudioShell />
      </StudioProvider>,
    );

    // Open inspector panel (lower layer)
    fireEvent.click(screen.getByRole("button", { name: "Open right pane" }));
    expect(document.getElementById("studio-inspector")).toBeTruthy();

    // Submit /btw question in composer
    const editor = screen.getByRole("textbox", { name: "Message" }) as HTMLTextAreaElement;
    fireEvent.change(editor, { target: { value: "/btw what is the test command?" } });
    fireEvent.keyDown(editor, { key: "Enter" });

    // Popover is visible and marked ephemeral; draft cleared; no thread transcript created
    const popover = screen.getByRole("complementary", { name: "Side question (/btw)" });
    expect(popover.getAttribute("data-ephemeral")).toBe("true");
    expect(popover.textContent).toContain("what is the test command?");
    expect(editor.value).toBe("");
    expect(screen.queryByRole("log", { name: "Conversation history" })).toBeNull();

    // First Escape closes ONLY the topmost /btw popover, keeping inspector open
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("complementary", { name: "Side question (/btw)" })).toBeNull();
    expect(document.getElementById("studio-inspector")).toBeTruthy();

    // Second Escape closes the inspector
    fireEvent.keyDown(window, { key: "Escape" });
    expect(document.getElementById("studio-inspector")).toBeNull();
  });

  it("renders BtwPopover standalone with Escape close", () => {
    const onClose = vi.fn();
    render(
      <StudioProvider>
        <EscapeLayerProvider>
          <BtwPopover
            entry={{ id: "btw-1", question: "Side Q", answer: "Side A", createdAt: 1 }}
            onClose={onClose}
          />
        </EscapeLayerProvider>
      </StudioProvider>,
    );
    expect(screen.getByText("Side Q")).toBeTruthy();
    expect(screen.getByText("Side A")).toBeTruthy();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
