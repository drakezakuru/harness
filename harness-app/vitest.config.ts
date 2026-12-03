import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    environment: "node",
    include: ["tests/**/*.test.ts", "tests/**/*.test.tsx"],
    // Parallel jsdom imports and layout queries can starve each other on Steam Deck.
    maxWorkers: 2,
    restoreMocks: true,
  },
});
