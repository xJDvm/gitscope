import { defineConfig } from "@playwright/test";

/**
 * Chromium used by the browser tests. Set `PW_CHROMIUM` to a local Chromium
 * binary to skip the browser download; when unset, Playwright uses its own.
 */
const chromiumPath = process.env["PW_CHROMIUM"];

export default defineConfig({
  testDir: "e2e",
  timeout: 30_000,
  reporter: "list",
  use: {
    baseURL: "http://127.0.0.1:5173",
    trace: "off",
    launchOptions:
      chromiumPath === undefined || chromiumPath === "" ? {} : { executablePath: chromiumPath },
  },
  webServer: [
    {
      command: "uv run --directory backend python -m gitscope --demo",
      url: "http://127.0.0.1:8767/healthz",
      reuseExistingServer: !process.env["CI"],
      timeout: 120_000,
    },
    {
      command: "npm run dev --workspace web",
      url: "http://127.0.0.1:5173",
      reuseExistingServer: !process.env["CI"],
      timeout: 60_000,
    },
  ],
});
