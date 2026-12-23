/**
 * Bidirectional synchronization between Explorer navigation state
 * (`view`, `tour`, `step`, `detail`, `module`, `zoom`) and `window.location.search`
 * via `history.replaceState`.
 */

export type ExplorerView =
  | "overview"
  | "architecture"
  | "tours"
  | "traces"
  | "contracts";

export type ArchitectureZoom = "panorama" | "graph";

export interface ExplorerUrlState {
  view: ExplorerView;
  tour: string;
  step: string;
  detail: string;
  module: string;
  zoom: ArchitectureZoom;
}

const VALID_VIEWS = new Set<ExplorerView>([
  "overview",
  "architecture",
  "tours",
  "traces",
  "contracts",
]);

const VALID_ZOOMS = new Set<ArchitectureZoom>(["panorama", "graph"]);

const MANAGED_KEYS = ["view", "tour", "step", "detail", "module", "zoom"] as const;

export const DEFAULT_URL_STATE: ExplorerUrlState = {
  view: "overview",
  tour: "",
  step: "",
  detail: "",
  module: "",
  zoom: "panorama",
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

  return {
    view,
    tour: (params.get("tour") ?? "").trim(),
    step: (params.get("step") ?? "").trim(),
    detail: (params.get("detail") ?? "").trim(),
    module: (params.get("module") ?? "").trim(),
    zoom,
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
