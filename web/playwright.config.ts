import { defineConfig } from "@playwright/test";
import { randomUUID } from "node:crypto";
process.env.FORGECRUISE_TEST_ALICE ??= randomUUID();
process.env.FORGECRUISE_TEST_BOB ??= randomUUID();
const baseURL = "http://127.0.0.1:17937";
export default defineConfig({
  expect: { timeout: 6000 },
  testDir: "./tests",
  workers: 1,
  outputDir: "test-results",
  webServer: {
    command: "python3 tests/server.py",
    url: baseURL + "/healthz",
    timeout: 15000,
  },
  use: {
    baseURL,
    launchOptions: { executablePath: process.env.CHROMIUM_PATH },
  },
});
