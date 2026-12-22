/**
 * Bidirectional synchronization between console navigation/filter state
 * and `window.location.search` via `history.replaceState`.
 */

export type ConsoleTab = "specs" | "runs" | "harness";
export type SpecPartition = "active" | "draft" | "archive";
export type SpecsViewMode = "table" | "stacks";

export interface ConsoleUrlState {
  tab: ConsoleTab;
  project: string;
  owner: string;
  partition: SpecPartition;
  view: SpecsViewMode;
  status: string;
  branch: string;
  kind: string;
  q: string;
  spec: string;
  run: string;
}

const VALID_TABS = new Set<ConsoleTab>(["specs", "runs", "harness"]);
const VALID_PARTITIONS = new Set<SpecPartition>(["active", "draft", "archive"]);
const VALID_VIEWS = new Set<SpecsViewMode>(["table", "stacks"]);

const MANAGED_KEYS = [
  "tab",
  "project",
  "owner",
  "partition",
  "view",
  "status",
  "branch",
  "kind",
  "q",
  "spec",
  "run",
] as const;

export const DEFAULT_URL_STATE: ConsoleUrlState = {
  tab: "specs",
  project: "",
  owner: "",
  partition: "active",
  view: "table",
  status: "",
  branch: "",
  kind: "",
  q: "",
  spec: "",
  run: "",
};

export function parseUrlState(search: string): ConsoleUrlState {
  const params = new URLSearchParams(search);
  const rawTab = (params.get("tab") ?? "").trim().toLowerCase();
  const normalizedTab = rawTab === "board" ? "specs" : rawTab;
  const tab: ConsoleTab = VALID_TABS.has(normalizedTab as ConsoleTab)
    ? (normalizedTab as ConsoleTab)
    : DEFAULT_URL_STATE.tab;

  const rawPartition = (params.get("partition") ?? "").trim().toLowerCase();
  const partition: SpecPartition = VALID_PARTITIONS.has(
    rawPartition as SpecPartition,
  )
    ? (rawPartition as SpecPartition)
    : DEFAULT_URL_STATE.partition;

  const rawView = (params.get("view") ?? "").trim().toLowerCase();
  const parsedView: SpecsViewMode = VALID_VIEWS.has(rawView as SpecsViewMode)
    ? (rawView as SpecsViewMode)
    : DEFAULT_URL_STATE.view;
  const view: SpecsViewMode = partition === "active" ? parsedView : "table";

  const rawBranch = (params.get("branch") ?? "").trim();
  const rawKind = (params.get("kind") ?? "").trim().toLowerCase();
  const rawStatus = (params.get("status") ?? "").trim().toLowerCase();

  return {
    tab,
    project: (params.get("project") ?? "").trim(),
    owner: (params.get("owner") ?? "").trim(),
    partition,
    view,
    status: rawStatus === "all" ? "" : rawStatus,
    branch: rawBranch === "all" ? "" : rawBranch,
    kind: rawKind === "all" ? "" : rawKind,
    q: params.get("q") ?? "",
    spec: (params.get("spec") ?? "").trim(),
    run: (params.get("run") ?? "").trim(),
  };
}

export function readUrlState(): ConsoleUrlState {
  if (typeof window === "undefined") {
    return { ...DEFAULT_URL_STATE };
  }
  return parseUrlState(window.location.search);
}

export function buildSearchFromState(
  state: ConsoleUrlState,
  existingSearch: string = "",
): string {
  const params = new URLSearchParams(existingSearch);
  for (const key of MANAGED_KEYS) {
    params.delete(key);
  }

  if (state.tab !== DEFAULT_URL_STATE.tab) {
    params.set("tab", state.tab);
  }
  if (state.project.trim()) {
    params.set("project", state.project.trim());
  }
  if (state.owner.trim()) {
    params.set("owner", state.owner.trim());
  }
  if (state.partition !== DEFAULT_URL_STATE.partition) {
    params.set("partition", state.partition);
  }
  if (state.partition === "active" && state.view !== DEFAULT_URL_STATE.view) {
    params.set("view", state.view);
  }
  if (state.status.trim() && state.status !== "all") {
    params.set("status", state.status.trim());
  }
  if (state.branch.trim() && state.branch !== "all") {
    params.set("branch", state.branch.trim());
  }
  if (state.kind.trim() && state.kind !== "all") {
    params.set("kind", state.kind.trim());
  }
  if (state.q.trim()) {
    params.set("q", state.q);
  }
  if (state.spec.trim()) {
    params.set("spec", state.spec.trim());
  }
  if (state.run.trim()) {
    params.set("run", state.run.trim());
  }

  const encoded = params.toString();
  return encoded ? `?${encoded}` : "";
}

export function writeUrlState(state: ConsoleUrlState): void {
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
