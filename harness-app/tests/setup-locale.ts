/**
 * W045-13: the renderer picks ru/en from `navigator.language` when no language is saved.
 * Pin the test locale so results do not depend on the developer's or CI machine locale.
 * Individual tests may still override it with `vi.spyOn(navigator, "language", "get")`.
 */
if (typeof navigator !== "undefined") {
  Object.defineProperty(navigator, "language", { configurable: true, get: () => "en-US" });
  Object.defineProperty(navigator, "languages", { configurable: true, get: () => ["en-US", "en"] });
}
