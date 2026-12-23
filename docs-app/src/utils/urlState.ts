/**
 * Bidirectional synchronization between Explorer navigation state
 * (`view`, `tour`, `step`, `detail`, `module`, `zoom`, `trace`, `cursor`, `lab`, `policy`)
 * and `window.location.search` via `history.replaceState`.
 */

export type ExplorerView =
  | "overview"
  | "architecture"
  | "tours"
  | "traces"
  | "contracts";

export type ArchitectureZoom = "panorama" | "graph";

export type PolicyLabRefTab = "configs" | "models" | "cli" | "api";

export type PolicySimulatorId = "gates" | "poc" | "epistemic" | "concurrency";

export interface ExplorerUrlState {
  view: ExplorerView;
  tour: string;
  step: string;
  detail: string;
  module: string;
  zoom: ArchitectureZoom;
  trace: string;
  cursor: number | null;
  lab: PolicyLabRefTab;
  policy: PolicySimulatorId;
}

const VALID_VIEWS = new Set<ExplorerView>([
  "overview",
  "architecture",
  "tours",
  "traces",
  "contracts",
]);

const VALID_ZOOMS = new Set<ArchitectureZoom>(["panorama", "graph"]);

const VALID_LAB_TABS = new Set<PolicyLabRefTab>([
  "configs",
  "models",
  "cli",
  "api",
]);

const VALID_POLICIES = new Set<PolicySimulatorId>([
  "gates",
  "poc",
  "epistemic",
  "concurrency",
]);

const MANAGED_KEYS = [
  "view",
  "tour",
  "step",
  "detail",
  "module",
  "zoom",
  "trace",
  "cursor",
  "lab",
  "policy",
] as const;

export const DEFAULT_URL_STATE: ExplorerUrlState = {
  view: "overview",
  tour: "",
  step: "",
  detail: "",
  module: "",
  zoom: "panorama",
  trace: "",
  cursor: null,
  lab: "configs",
  policy: "gates",
};

export function parseUrlState(search: string): ExplorerUrlState {
  const params = new URLSearchParams(search);
  const rawView = (params.get("view") ?? "").trim().toLowerCase();
  const view: ExplorerView = VALID_VIEWS.has(rawView as ExplorerView)
    ? (rawView as ExplorerView)
    : DEFAULT_URL_STATE.view;

  const rawZoom = (params.get("zoom") ?? "").trim().toLowerCase();
  const zoom: ArchitectureZoom = VALID_ZOOMS.has(rawZoom as ArchitectureZoom)
    ? (rawZoom as ArchitectureZoom)
    : DEFAULT_URL_STATE.zoom;

  const rawCursor = (params.get("cursor") ?? "").trim();
  let cursor: number | null = null;
  if (rawCursor !== "" && /^\d+$/.test(rawCursor)) {
    const parsed = Number.parseInt(rawCursor, 10);
    if (Number.isFinite(parsed) && parsed >= 0) {
      cursor = parsed;
    }
  }

  const rawLab = (params.get("lab") ?? "").trim().toLowerCase();
  const lab: PolicyLabRefTab = VALID_LAB_TABS.has(rawLab as PolicyLabRefTab)
    ? (rawLab as PolicyLabRefTab)
    : DEFAULT_URL_STATE.lab;

  const rawPolicy = (params.get("policy") ?? "").trim().toLowerCase();
  const policy: PolicySimulatorId = VALID_POLICIES.has(
    rawPolicy as PolicySimulatorId,
  )
    ? (rawPolicy as PolicySimulatorId)
    : DEFAULT_URL_STATE.policy;

  return {
    view,
    tour: (params.get("tour") ?? "").trim(),
    step: (params.get("step") ?? "").trim(),
    detail: (params.get("detail") ?? "").trim(),
    module: (params.get("module") ?? "").trim(),
    zoom,
    trace: (params.get("trace") ?? "").trim(),
    cursor,
    lab,
    policy,
  };
}

export function readUrlState(): ExplorerUrlState {
  if (typeof window === "undefined") {
    return { ...DEFAULT_URL_STATE };
  }
  return parseUrlState(window.location.search);
}

export function buildSearchFromState(
  state: ExplorerUrlState,
  existingSearch: string = "",
): string {
  const params = new URLSearchParams(existingSearch);
  for (const key of MANAGED_KEYS) {
    params.delete(key);
  }

  if (state.view !== DEFAULT_URL_STATE.view) {
    params.set("view", state.view);
  }
  if (state.tour.trim()) {
    params.set("tour", state.tour.trim());
  }
  if (state.step.trim()) {
    params.set("step", state.step.trim());
  }
  if (state.detail.trim()) {
    params.set("detail", state.detail.trim());
  }
  if (state.module.trim()) {
    params.set("module", state.module.trim());
  }
  if (state.zoom !== DEFAULT_URL_STATE.zoom) {
    params.set("zoom", state.zoom);
  }
  if (state.trace.trim()) {
    params.set("trace", state.trace.trim());
  }
  if (state.cursor !== null && Number.isFinite(state.cursor) && state.cursor >= 0) {
    params.set("cursor", String(Math.floor(state.cursor)));
  }
  if (state.lab !== DEFAULT_URL_STATE.lab) {
    params.set("lab", state.lab);
  }
  if (state.policy !== DEFAULT_URL_STATE.policy) {
    params.set("policy", state.policy);
  }

  const encoded = params.toString();
  return encoded ? `?${encoded}` : "";
}

export function writeUrlState(state: ExplorerUrlState): void {
  if (typeof window === "undefined") return;
  try {
    const url = new URL(window.location.href);
    const nextSearch = buildSearchFromState(state, url.search);
    const nextUrl = `${url.pathname}${nextSearch}${url.hash}`;
    const currentUrl = `${url.pathname}${url.search}${url.hash}`;
    if (nextUrl !== currentUrl) {
      window.history.replaceState(null, "", nextUrl);
    }
  } catch {
    // Ignore history errors in restricted environments
  }
}
