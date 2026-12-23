/**
 * Strict TypeScript contract mirroring `docs-app/scripts/extract_explorer_data.py` output.
 */

export type ThemeMode = "light" | "dark";
export type SourceLanguage = "python" | "typescript" | "tsx";
export type SupportedHighlightLanguage =
  | "python"
  | "typescript"
  | "tsx"
  | "yaml"
  | "bash"
  | "markdown";

export interface ExplorerMeta {
  repoRoot: string;
  mode: "dev" | "static";
}

export interface ExplorerStats {
  python_modules: number;
  web_modules: number;
  total_modules: number;
  python_loc: number;
  web_loc: number;
  total_loc: number;
  total_symbols: number;
  total_edges: number;
  total_models: number;
  total_enums: number;
  total_cli_commands: number;
  total_api_routes: number;
  total_tours: number;
  total_traces: number;
}

export interface DomainItem {
  id: string;
  order: number;
  name_zh: string;
  subtitle_zh: string;
  description_zh: string;
  module_count: number;
  total_loc: number;
}

export interface ModuleSymbol {
  name: string;
  qualified_name: string;
  kind: string;
  start_line: number;
  end_line: number;
  signature: string;
  docstring: string;
}

export interface ModuleItem {
  path: string;
  language: SourceLanguage;
  domain: string;
  title_zh: string;
  summary_zh: string;
  invariants_zh: string[];
  loc: number;
  docstring: string;
  imports: string[];
  imported_by: string[];
  symbols: ModuleSymbol[];
}

export interface DependencyEdge {
  from: string;
  to: string;
  kind: string;
  cross_domain: boolean;
}

export interface ModelField {
  name: string;
  type: string;
  required: boolean;
  default: unknown;
  constraints: Record<string, unknown>;
  description: string;
  env_var?: string | null;
  overridable_in_local?: boolean;
  overridable_in_spec?: boolean;
}

export interface ModelSchemaItem {
  name: string;
  kind: "model";
  docstring: string;
  file: string;
  start_line: number;
  end_line: number;
  bases: string[];
  fields: ModelField[];
}

export interface EnumSchemaItem {
  name: string;
  kind: "enum";
  docstring: string;
  file: string;
  start_line: number;
  end_line: number;
  values: string[];
}

export type CatalogModelItem = ModelSchemaItem | EnumSchemaItem;

export interface ConfigPrecedenceLayer {
  rank: number;
  layer: string;
  path_pattern: string;
  scope_zh: string;
  description_zh: string;
}

export interface ConfigEnvOverride {
  constant: string;
  env_var: string;
  field: string | null;
  scope: string;
  description_zh: string;
}

export interface ConfigsCatalog {
  precedence_layers: ConfigPrecedenceLayer[];
  env_overrides: ConfigEnvOverride[];
  enums: EnumSchemaItem[];
  schemas: ModelSchemaItem[];
}

export interface CliOption {
  name: string;
  flags: string[];
  kind: "argument" | "option";
  type: string;
  required: boolean;
  default: unknown;
  help: string;
}

export interface CliCommand {
  command: string;
  group: string;
  help: string;
  symbol: string;
  file: string;
  start_line: number;
  end_line: number;
  options: CliOption[];
}

export interface ApiParam {
  name: string;
  in: "path" | "query";
  type: string;
  required: boolean;
  default: unknown;
}

export interface ApiRoute {
  method: string;
  path: string;
  operation_id: string;
  summary: string;
  response_model: string;
  query_params: ApiParam[];
  handler_symbol: string;
  file: string;
  start_line: number;
  end_line: number;
  read_only: boolean;
}

export interface ResolvedCodeAnchor {
  file: string;
  symbol: string;
  label?: string | null;
  context_lines: number;
  start_line: number;
  end_line: number;
  snippet_start_line: number;
  snippet_end_line: number;
  language: SourceLanguage;
  signature: string;
  snippet: string;
  truncated: boolean;
}

export interface TourGraphNode {
  id: string;
  label: string;
  module: string;
  group: string;
  badge?: string | null;
}

export interface TourGraphEdge {
  id: string;
  from: string;
  to: string;
  label?: string | null;
  kind: string;
}

export interface TourGraph {
  nodes: TourGraphNode[];
  edges: TourGraphEdge[];
}

export interface TourDeepDive {
  id: string;
  title: string;
  explanation: string;
  extra_nodes: TourGraphNode[];
  extra_edges: TourGraphEdge[];
  code_refs: ResolvedCodeAnchor[];
  test_refs: ResolvedCodeAnchor[];
}

export interface TourStep {
  id: string;
  title: string;
  summary: string;
  why: string;
  active_nodes: string[];
  active_edges: string[];
  boundary_tags: string[];
  code_refs: ResolvedCodeAnchor[];
  test_refs: ResolvedCodeAnchor[];
  deep_dives: TourDeepDive[];
}

export interface TourDocument {
  id: string;
  order: number;
  title: string;
  subtitle: string;
  category: string;
  estimated_minutes: number;
  entry_trigger: string;
  related_trace_id?: string | null;
  source_path: string;
  graph: TourGraph;
  steps: TourStep[];
  body_markdown: string;
}

export interface TraceRun {
  id: string;
  spec_id: string;
  phase: string;
  stage: string;
  branch_name: string;
  target_branch: string;
  worktree_path: string;
  base_sha: string | null;
  head_sha: string | null;
  merge_sha: string | null;
  autofix_round: number;
  max_autofix_rounds: number;
  pr_number: number | null;
  pr_url: string | null;
  pr_approved: boolean;
  needs_human_gate: string | null;
  status_reason: string;
  suggested_cli: string | null;
  lessons_used: string[];
  changed_files: string[];
  coding_ms: number;
  review_ms: number;
  autofix_ms: number;
  verify_ms: number;
  offset_ms: number;
  end_offset_ms: number;
}

export interface TraceTimelineStep {
  id: string;
  run_id: string;
  spec_id: string;
  round_num: number;
  kind: string;
  status: string;
  summary: string;
  duration_ms: number;
  offset_ms: number;
  end_offset_ms: number;
  output_excerpt: string;
  diff_excerpt: string;
  lessons_injected: string[];
}

export interface TraceReviewFinding {
  id: string;
  run_id: string;
  spec_id: string;
  round_num: number;
  severity: string;
  original_severity: string | null;
  category: string;
  file_path: string;
  line: number | null;
  title: string;
  detail: string;
  disposition: string;
  disposition_reason: string;
  origin_finding_id: string | null;
  poc_status: string | null;
  poc_test_excerpt: string;
}

export interface TraceEvent {
  seq: number;
  event_type: string;
  spec_id: string | null;
  run_id: string | null;
  message: string;
  payload: Record<string, unknown>;
  offset_ms: number;
}

export interface TraceSpecGate {
  spec_id: string;
  title: string;
  kind: string;
  status: string;
  target_branch: string;
  archived: boolean;
  active_gate: string | null;
  gate_reason: string;
  suggested_cli: string | null;
  pr_number: number | null;
  latest_run_id: string | null;
  latest_run_phase: string | null;
}

export interface GoldenTrace {
  id: string;
  title_zh: string;
  subtitle_zh: string;
  scenario_summary_zh: string;
  timing_mode?: string;
  total_duration_ms: number;
  runs: TraceRun[];
  timeline_steps: TraceTimelineStep[];
  review_findings: TraceReviewFinding[];
  events: TraceEvent[];
  spec_gates: TraceSpecGate[];
}

export interface PolicyAnchorPair {
  impl: ResolvedCodeAnchor;
  test: ResolvedCodeAnchor;
}

export interface ExplorerData {
  schema_version: string;
  stats: ExplorerStats;
  domains: DomainItem[];
  modules: ModuleItem[];
  edges: DependencyEdge[];
  models: CatalogModelItem[];
  configs: ConfigsCatalog;
  cli_commands: CliCommand[];
  api_routes: ApiRoute[];
  policy_anchors?: Record<string, PolicyAnchorPair>;
  overview_markdown: string;
  tours: TourDocument[];
  traces: GoldenTrace[];
}
