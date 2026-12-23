import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import type { ExplorerData } from "../types/explorer";

const TESTS_DIR = path.dirname(fileURLToPath(import.meta.url));
const GENERATED_JSON_PATH = path.resolve(
  TESTS_DIR,
  "../../.generated/explorer-data.json",
);

let cachedRealData: ExplorerData | null = null;

export function loadRealExplorerData(): ExplorerData {
  if (cachedRealData !== null) {
    return cachedRealData;
  }
  if (!fs.existsSync(GENERATED_JSON_PATH)) {
    throw new Error(
      `Missing ${GENERATED_JSON_PATH}. Run \`npm run extract\` before running real-data integration tests.`,
    );
  }
  cachedRealData = JSON.parse(
    fs.readFileSync(GENERATED_JSON_PATH, "utf-8"),
  ) as ExplorerData;
  return cachedRealData;
}
