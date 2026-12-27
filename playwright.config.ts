import { defineConfig, devices } from "@playwright/test";
import { origins } from "./tests/e2e/origins";

// Current Playwright also collects automatic error-context page snapshots
// independently of the trace/screenshot settings. Keep transient keys out.
process.env.PLAYWRIGHT_NO_COPY_PROMPT = "1";

export default defineConfig({
  testDir: "./tests/e2e",
  // Operator modes, fixture clocks and the Docker outage intentionally affect
  // the test service as a whole. Each scenario still opens a fresh browser.
  workers: 1,
  fullyParallel: false,
  retries: 0,
  timeout: 45_000,
  expect: { timeout: 10_000 },
  outputDir: "qa-artifacts/playwright",
  reporter: [
    ["list"],
    ["json", { outputFile: "qa-artifacts/playwright-report.json" }],
  ],
  use: {
    ...devices["Desktop Chrome"],
    baseURL: origins.store,
    // Credentials travel in these test requests. Attach only selected safe
    // screenshots from individual scenarios.
    trace: "off",
    screenshot: "off",
    video: "off",
  },
});
