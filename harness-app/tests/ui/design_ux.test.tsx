// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { sanitizeCardHtml } from "../../src/renderer/components/InteractiveReplyCard";

describe("InteractiveReplyCard security", () => {
  it("strips scripts and inline event handlers from card HTML", () => {
    const cleaned = sanitizeCardHtml("<p>ok</p><script>evil()</script><div onclick=hack()>hi</div>");
    expect(cleaned).not.toContain("<script");
    expect(cleaned).not.toContain("onclick=");
    expect(cleaned).toContain("ok");
  });
});
