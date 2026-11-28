import { cloudflareTest } from "@cloudflare/vitest-plugin";
import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [
    cloudflareTest({
      wrangler: { configPath: "./wrangler.jsonc" },
      miniflare: { bindings: { SESSION_KEY: "11".repeat(32), DRY_RUN: "1" } },
    }),
  ],
  // The wizard tests share one workerd process. On a loaded CI runner it can
  // stall for ~10 s, so the 5 s default timed out tests that normally take
  // under a second (main run 46202416535). 30 s tolerates a stall; a real hang
  // still fails.
  test: { include: ["test/**/*.test.ts"], testTimeout: 30_000 },
});
