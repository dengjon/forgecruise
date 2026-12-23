import {
  ArrowRight,
  Code2,
  FileCode2,
  FileText,
  FlaskConical,
  GitBranch,
  Layers,
  Lock,
  Search,
  ShieldAlert,
  ShieldCheck,
  Sliders,
  Sparkles,
  X,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { CodeSpotlight } from "../components/CodeSpotlight";
import { EpistemicRoutingDiagram } from "../components/EpistemicRoutingDiagram";
import { GatePipelineDiagram } from "../components/GatePipelineDiagram";
import type {
  ApiRoute,
  CatalogModelItem,
  CliCommand,
  ConfigsCatalog,
  ExplorerMeta,
  ModelField,
  PolicyAnchorPair,
  ThemeMode,
} from "../types/explorer";
import {
  DEFAULT_LAB_LESSONS,
  simulateConcurrencyAndMerge,
  simulateFourGatesAndPaths,
  simulateEpistemicLessons,
  simulatePocGateVerdict,
  type FindingCategoryInput,
  type FindingSeverityInput,
  type LessonStatusInput,
  type MergeFreshnessPolicyInput,
  type PathOverlapPolicyInput,
  type PocExit1OutputKind,
  type PocExitCodeInput,
  type PocGateModeInput,
  type PocInconclusivePolicyInput,
  type SampleLessonItem,
  type SpecKindInput,
} from "../utils/policySimulators";
import type { PolicyLabRefTab, PolicySimulatorId } from "../utils/urlState";
import { useLiveSnippet } from "../utils/useLiveSnippet";

export interface PolicyLabViewProps {
  configs: ConfigsCatalog;
  models: CatalogModelItem[];
  cliCommands: CliCommand[];
  apiRoutes: ApiRoute[];
  policyAnchors?: Record<string, PolicyAnchorPair>;
  activeLabTab: PolicyLabRefTab;
  activePolicy: PolicySimulatorId;
  initialSearchQuery?: string;
  theme: ThemeMode;
  explorerMeta: ExplorerMeta | null;
  onLabTabChange: (tab: PolicyLabRefTab) => void;
  onPolicyChange: (policy: PolicySimulatorId) => void;
  onJumpToModule: (modulePath: string, symbolName?: string) => void;
}

interface SpotlightSelection {
  title: string;
  file: string;
  symbol: string;
  startLine: number;
  endLine: number;
  snippetStartLine?: number;
  fallbackCode: string;
  truncated?: boolean;
  moduleJumpPath?: string;
}

const SIMULATOR_ANCHOR_DEFAULTS: Record<
  PolicySimulatorId,
  { implFile: string; implSymbol: string; testFile: string; testSymbol: string }
> = {
  gates: {
    implFile: "forgecruise/workspace.py",
    implSymbol: "evaluate_path_boundaries",
    testFile: "tests/unit/test_path_guards.py",
    testSymbol: "test_evaluate_path_boundaries_preserves_leading_dot_paths",
  },
  poc: {
    implFile: "forgecruise/review.py",
    implSymbol: "classify_poc_execution",
    testFile: "tests/unit/test_poc_verification_gate.py",
    testSymbol: "test_classify_poc_execution_covers_refuted_confirmed_and_inconclusive",
  },
  epistemic: {
    implFile: "forgecruise/harness/lessons.py",
    implSymbol: "LessonInjector.select_for_coding",
    testFile: "tests/unit/test_harness_and_lessons.py",
    testSymbol: "test_lesson_injector_filters_active_and_preserves_reviewer_isolation",
  },
  concurrency: {
    implFile: "forgecruise/workspace.py",
    implSymbol: "paths_may_overlap",
    testFile: "tests/unit/test_concurrency_primitives.py",
    testSymbol: "test_paths_may_overlap_matrix",
  },
};

function formatDefaultValue(val: unknown): string {
  if (val === undefined) return "—";
  if (val === null) return "None";
  if (typeof val === "string") return JSON.stringify(val);
  try {
    return JSON.stringify(val);
  } catch {
    return String(val);
  }
}

function buildConfigFieldFallback(
  schemaName: string,
  field: ModelField,
): string {
  const lines = [
    `# ${schemaName}.${field.name}`,
    `${field.name}: ${field.type} = ${formatDefaultValue(field.default)}`,
  ];
  if (field.env_var) {
    lines.push(`# Env Override: ${field.env_var}`);
  }
  if (field.description) {
    lines.push(`# ${field.description}`);
  }
  return lines.join("\n");
}

function buildModelFallback(item: CatalogModelItem): string {
  if (item.kind === "enum") {
    return [
      `class ${item.name}(str, Enum):`,
      ...item.values.map((v) => `    ${v.toUpperCase()} = ${JSON.stringify(v)}`),
    ].join("\n");
  }
  return [
    `class ${item.name}(${item.bases.join(", ") || "BaseModel"}):`,
    ...(item.fields.length > 0
      ? item.fields.map(
          (f) => `    ${f.name}: ${f.type} = ${formatDefaultValue(f.default)}`,
        )
      : ["    pass"]),
  ].join("\n");
}

function buildCliFallback(cmd: CliCommand): string {
  const lines = [
    `# CLI: ${cmd.command}`,
    `# ${cmd.help || "Typer subcommand"}`,
    `def ${cmd.symbol.split(".").pop() || "command"}(`,
    ...cmd.options.map(
      (opt) =>
        `    ${opt.name}: ${opt.type} = ${formatDefaultValue(opt.default)},  # ${opt.flags.join("/")}`,
    ),
    ") -> None: ...",
  ];
  return lines.join("\n");
}

function buildApiFallback(route: ApiRoute): string {
  return [
    `@app.get(${JSON.stringify(route.path)}, response_model=${route.response_model})`,
    `def ${route.handler_symbol}(`,
    ...route.query_params.map(
      (p) => `    ${p.name}: ${p.type} = ${formatDefaultValue(p.default)},`,
    ),
    `) -> ${route.response_model}:`,
    `    """${route.summary || "Read-only API route"}"""`,
  ].join("\n");
}

const CURATED_CORE_CONFIG_IDS: ReadonlySet<string> = new Set([
  "ProjectConfig.max_concurrent_runs",
  "ProjectConfig.max_autofix_rounds",
  "ProjectConfig.path_overlap_policy",
  "ProjectConfig.merge_freshness_policy",
  "ProjectConfig.coding_timeout_sec",
  "ProjectConfig.review_timeout_sec",
  "ProjectConfig.worker_role",
  "ProjectConfig.handoff_mode",
  "ProjectConfig.sandbox",
  "ProjectConfig.review_runner",
  "ProjectConfig.protected_branches",
  "ProjectConfig.protected_paths",
  "ReviewPolicyConfig.scope_policy",
  "ReviewPolicyConfig.skeptic_verifier_mode",
  "ReviewPolicyConfig.poc_gate_mode",
  "ReviewPolicyConfig.poc_inconclusive_policy",
]);

interface FlatConfigRow {
  id: string;
  schemaName: string;
  file: string;
  startLine: number;
  endLine: number;
  field: ModelField;
  precedenceChain: string;
}

export function PolicyLabView({
  configs,
  models,
  cliCommands,
  apiRoutes,
  policyAnchors,
  activeLabTab,
  activePolicy,
  initialSearchQuery = "",
  theme,
  explorerMeta,
  onLabTabChange,
  onPolicyChange,
  onJumpToModule,
}: PolicyLabViewProps) {
  // Reference table search & filters
  const [refQuery, setRefQuery] = useState(initialSearchQuery);
  const [showAllConfigs, setShowAllConfigs] = useState<boolean>(false);
  const [configSchemaFilter, setConfigSchemaFilter] = useState<string>("all");
  const [modelKindFilter, setModelKindFilter] = useState<
    "all" | "enum" | "model"
  >("all");
  const [cliGroupFilter, setCliGroupFilter] = useState<string>("all");
  const [spotlight, setSpotlight] = useState<SpotlightSelection | null>(null);
  const [copiedCli, setCopiedCli] = useState<string | null>(null);
  const [activePresetId, setActivePresetId] = useState<string>("");

  useEffect(() => {
    if (initialSearchQuery !== "") {
      setRefQuery(initialSearchQuery);
    }
  }, [initialSearchQuery]);

  // Simulator 1: Four-Gate & Path Boundary state
  const [gateKind, setGateKind] = useState<SpecKindInput>("feat");
  const [gateSpecApproved, setGateSpecApproved] = useState<boolean>(false);
  const [gateTargetBranch, setGateTargetBranch] = useState<string>("main");
  const [gateAllowedPaths, setGateAllowedPaths] =
    useState<string>("forgecruise/");
  const [gateAuthorizedProtected, setGateAuthorizedProtected] =
    useState<string>("");
  const [gateTouchedFile, setGateTouchedFile] = useState<string>(
    "forgecruise/engine.py",
  );
  const [gateAutofixExhausted, setGateAutofixExhausted] =
    useState<boolean>(false);
  const [gatePrApproved, setGatePrApproved] = useState<boolean>(false);

  // Simulator 2: PoC Gate state
  const [pocMode, setPocMode] = useState<PocGateModeInput>("blocking_only");
  const [pocSeverity, setPocSeverity] =
    useState<FindingSeverityInput>("blocker");
  const [pocCategory, setPocCategory] =
    useState<FindingCategoryInput>("correctness");
  const [pocFilePath, setPocFilePath] = useState<string>(
    "forgecruise/engine.py",
  );
  const [pocExitCode, setPocExitCode] = useState<PocExitCodeInput>(1);
  const [pocExit1OutputKind, setPocExit1OutputKind] =
    useState<PocExit1OutputKind>("assertion_failure");
  const [pocInconclusivePolicy, setPocInconclusivePolicy] =
    useState<PocInconclusivePolicyInput>("keep_blocking");

  // Simulator 3: Epistemic Isolation & Lesson Lifecycle state
  const [labLessons, setLabLessons] =
    useState<SampleLessonItem[]>(DEFAULT_LAB_LESSONS);
  const [lessonSpecKind, setLessonSpecKind] = useState<SpecKindInput>("fix");
  const [lessonSpecPaths, setLessonSpecPaths] = useState<string>(
    "forgecruise/workspace.py, forgecruise/engine.py",
  );

  // Simulator 4: Concurrency Overlap & Merge Freshness state
  const [overlapPolicy, setOverlapPolicy] =
    useState<PathOverlapPolicyInput>("defer");
  const [freshnessPolicy, setFreshnessPolicy] =
    useState<MergeFreshnessPolicyInput>("trial_merge_verify");
  const [specABranch, setSpecABranch] = useState<string>("feat/concurrent");
  const [specAPaths, setSpecAPaths] = useState<string>("forgecruise/engine.py");
  const [specBBranch, setSpecBBranch] = useState<string>("feat/concurrent");
  const [specBPaths, setSpecBPaths] = useState<string>("forgecruise/");
  const [targetAdvanced, setTargetAdvanced] = useState<boolean>(true);
  const [gitMergeClean, setGitMergeClean] = useState<boolean>(true);

  const liveSnippet = useLiveSnippet(
    spotlight
      ? {
          file: spotlight.file,
          startLine: spotlight.startLine,
          endLine: spotlight.endLine,
          contextLines: 2,
        }
      : null,
    explorerMeta,
  );

  // Derived simulator results
  const gateResult = useMemo(
    () =>
      simulateFourGatesAndPaths({
        specId: gateKind === "feat" ? "FEAT-024" : "FIX-009",
        kind: gateKind,
        specReviewOverride: null,
        specApproved: gateSpecApproved,
        targetBranch: gateTargetBranch,
        protectedBranches: ["main", "master", "release/*"],
        protectedPaths: ["tests/", ".github/", ".forgecruise/"],
        allowedPaths: gateAllowedPaths
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
        authorizedProtectedPaths: gateAuthorizedProtected
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
        touchedFiles: gateTouchedFile
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
        autofixExhausted: gateAutofixExhausted,
        prApproved: gatePrApproved,
      }),
    [
      gateKind,
      gateSpecApproved,
      gateTargetBranch,
      gateAllowedPaths,
      gateAuthorizedProtected,
      gateTouchedFile,
      gateAutofixExhausted,
      gatePrApproved,
    ],
  );

  const pocResult = useMemo(
    () =>
      simulatePocGateVerdict({
        pocGateMode: pocMode,
        severity: pocSeverity,
        category: pocCategory,
        filePath: pocFilePath,
        corePathGlobs: ["forgecruise/**", "app/**"],
        exitCode: pocExitCode,
        exit1OutputKind: pocExit1OutputKind,
        inconclusivePolicy: pocInconclusivePolicy,
      }),
    [
      pocMode,
      pocSeverity,
      pocCategory,
      pocFilePath,
      pocExitCode,
      pocExit1OutputKind,
      pocInconclusivePolicy,
    ],
  );

  const epistemicResult = useMemo(
    () =>
      simulateEpistemicLessons(
        labLessons,
        lessonSpecPaths
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
        lessonSpecKind,
      ),
    [labLessons, lessonSpecPaths, lessonSpecKind],
  );

  const concurrencyResult = useMemo(
    () =>
      simulateConcurrencyAndMerge({
        pathOverlapPolicy: overlapPolicy,
        mergeFreshnessPolicy: freshnessPolicy,
        specAId: "FIX-001",
        specABranch,
        specAPaths: specAPaths
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
        specBId: "FIX-002",
        specBBranch,
        specBPaths: specBPaths
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
        targetBranchAdvanced: targetAdvanced,
        gitMergeClean,
      }),
    [
      overlapPolicy,
      freshnessPolicy,
      specABranch,
      specAPaths,
      specBBranch,
      specBPaths,
      targetAdvanced,
      gitMergeClean,
    ],
  );

  // Flattened config fields
  const flatConfigRows = useMemo<FlatConfigRow[]>(() => {
    const rows: FlatConfigRow[] = [];
    for (const schema of configs.schemas) {
      for (const field of schema.fields) {
        const layers = ["workspace.yaml", "config.yaml"];
        if (field.overridable_in_local) layers.push("local.yaml");
        if (field.overridable_in_spec) layers.push("spec.md");
        if (field.env_var) layers.push("env");
        rows.push({
          id: `${schema.name}.${field.name}`,
          schemaName: schema.name,
          file: schema.file,
          startLine: schema.start_line,
          endLine: schema.end_line,
          field,
          precedenceChain: layers.join(" → "),
        });
      }
    }
    return rows;
  }, [configs.schemas]);

  const normalizedQuery = refQuery.trim().toLowerCase();

  const coreConfigRows = useMemo(() => {
    const matched = flatConfigRows.filter((row) =>
      CURATED_CORE_CONFIG_IDS.has(row.id),
    );
    return matched.length > 0 ? matched : flatConfigRows;
  }, [flatConfigRows]);

  const effectiveShowAllConfigs =
    showAllConfigs ||
    normalizedQuery.length > 0 ||
    configSchemaFilter !== "all";

  const filteredConfigRows = useMemo(() => {
    const sourceRows = effectiveShowAllConfigs
      ? flatConfigRows
      : coreConfigRows;
    return sourceRows.filter((row) => {
      if (
        configSchemaFilter !== "all" &&
        row.schemaName !== configSchemaFilter
      ) {
        return false;
      }
      if (!normalizedQuery) return true;
      return (
        row.field.name.toLowerCase().includes(normalizedQuery) ||
        row.schemaName.toLowerCase().includes(normalizedQuery) ||
        row.field.type.toLowerCase().includes(normalizedQuery) ||
        (row.field.env_var ?? "").toLowerCase().includes(normalizedQuery) ||
        row.field.description.toLowerCase().includes(normalizedQuery)
      );
    });
  }, [
    effectiveShowAllConfigs,
    flatConfigRows,
    coreConfigRows,
    configSchemaFilter,
    normalizedQuery,
  ]);

  const allModelsAndEnums = useMemo(() => {
    const seen = new Set<string>();
    const combined: CatalogModelItem[] = [];
    for (const item of [...models, ...configs.enums]) {
      const key = `${item.file}:${item.name}`;
      if (!seen.has(key)) {
        seen.add(key);
        combined.push(item);
      }
    }
    return combined;
  }, [models, configs.enums]);

  const filteredModels = useMemo(() => {
    return allModelsAndEnums.filter((item) => {
      if (modelKindFilter !== "all" && item.kind !== modelKindFilter) {
        return false;
      }
      if (!normalizedQuery) return true;
      if (item.name.toLowerCase().includes(normalizedQuery)) return true;
      if (item.docstring.toLowerCase().includes(normalizedQuery)) return true;
      if (item.kind === "enum") {
        return item.values.some((v) =>
          v.toLowerCase().includes(normalizedQuery),
        );
      }
      return item.fields.some((f) =>
        f.name.toLowerCase().includes(normalizedQuery),
      );
    });
  }, [allModelsAndEnums, modelKindFilter, normalizedQuery]);

  const cliGroups = useMemo(() => {
    return Array.from(new Set(cliCommands.map((c) => c.group))).sort();
  }, [cliCommands]);

  const filteredCliCommands = useMemo(() => {
    return cliCommands.filter((cmd) => {
      if (cliGroupFilter !== "all" && cmd.group !== cliGroupFilter) {
        return false;
      }
      if (!normalizedQuery) return true;
      return (
        cmd.command.toLowerCase().includes(normalizedQuery) ||
        cmd.help.toLowerCase().includes(normalizedQuery) ||
        cmd.symbol.toLowerCase().includes(normalizedQuery)
      );
    });
  }, [cliCommands, cliGroupFilter, normalizedQuery]);

  const filteredApiRoutes = useMemo(() => {
    return apiRoutes.filter((route) => {
      if (!normalizedQuery) return true;
      return (
        route.path.toLowerCase().includes(normalizedQuery) ||
        route.handler_symbol.toLowerCase().includes(normalizedQuery) ||
        route.response_model.toLowerCase().includes(normalizedQuery) ||
        route.summary.toLowerCase().includes(normalizedQuery)
      );
    });
  }, [apiRoutes, normalizedQuery]);

  const allRoutesReadOnly = useMemo(
    () =>
      apiRoutes.every(
        (r) => r.method.toUpperCase() === "GET" && r.read_only === true,
      ),
    [apiRoutes],
  );

  const activeAnchorPair = policyAnchors?.[activePolicy];
  const activeAnchorDefaults = SIMULATOR_ANCHOR_DEFAULTS[activePolicy];
  const activeSimAnchor = {
    implFile: activeAnchorPair?.impl.file ?? activeAnchorDefaults.implFile,
    implSymbol: activeAnchorPair?.impl.symbol ?? activeAnchorDefaults.implSymbol,
    testFile: activeAnchorPair?.test.file ?? activeAnchorDefaults.testFile,
    testSymbol: activeAnchorPair?.test.symbol ?? activeAnchorDefaults.testSymbol,
  };

  const openAnchorSpotlight = (kind: "impl" | "test") => {
    const resolved = activeAnchorPair?.[kind];
    if (resolved) {
      setSpotlight({
        title: `${kind === "impl" ? "源码实现" : "单元测试"} · ${resolved.symbol}`,
        file: resolved.file,
        symbol: resolved.symbol,
        startLine: resolved.start_line,
        endLine: resolved.end_line,
        snippetStartLine: resolved.snippet_start_line,
        fallbackCode: resolved.snippet,
        truncated: resolved.truncated,
        moduleJumpPath: kind === "impl" ? resolved.file : undefined,
      });
      return;
    }
    const file =
      kind === "impl"
        ? activeAnchorDefaults.implFile
        : activeAnchorDefaults.testFile;
    const symbol =
      kind === "impl"
        ? activeAnchorDefaults.implSymbol
        : activeAnchorDefaults.testSymbol;
    setSpotlight({
      title: `${kind === "impl" ? "源码实现" : "单元测试"} · ${symbol}`,
      file,
      symbol,
      startLine: 1,
      endLine: 1,
      fallbackCode: `# 当前快照未包含 ${file}:${symbol} 的 AST 提取片段；请运行 npm run extract 重新提取。`,
      moduleJumpPath: kind === "impl" ? file : undefined,
    });
  };

  const handleCopyCli = async (cli: string) => {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(cli);
      }
      setCopiedCli(cli);
      window.setTimeout(() => setCopiedCli(null), 1500);
    } catch {
      setCopiedCli(null);
    }
  };

  const handleLessonStatusChange = (
    lessonId: string,
    status: LessonStatusInput,
  ) => {
    setActivePresetId("");
    setLabLessons((prev) =>
      prev.map((item) => (item.id === lessonId ? { ...item, status } : item)),
    );
  };

  // One-click engineering scenario presets across all 4 simulators
  const applyGatePreset = (presetId: string) => {
    setActivePresetId(presetId);
    if (presetId === "gate-auto-close") {
      setGateKind("fix");
      setGateSpecApproved(true);
      setGateTargetBranch("feat/stream");
      setGateAllowedPaths("forgecruise/");
      setGateAuthorizedProtected("");
      setGateTouchedFile("forgecruise/engine.py");
      setGateAutofixExhausted(false);
      setGatePrApproved(false);
    } else if (presetId === "gate-tests-blocked") {
      setGateKind("fix");
      setGateSpecApproved(true);
      setGateTargetBranch("feat/stream");
      setGateAllowedPaths("forgecruise/");
      setGateAuthorizedProtected("");
      setGateTouchedFile("tests/test_engine.py");
      setGateAutofixExhausted(false);
      setGatePrApproved(false);
    } else if (presetId === "gate-github-blocked") {
      setGateKind("fix");
      setGateSpecApproved(true);
      setGateTargetBranch("feat/stream");
      setGateAllowedPaths("forgecruise/");
      setGateAuthorizedProtected("");
      setGateTouchedFile(".github/workflows/ci.yml");
      setGateAutofixExhausted(false);
      setGatePrApproved(false);
    } else if (presetId === "gate-spec-review") {
      setGateKind("feat");
      setGateSpecApproved(false);
      setGateTargetBranch("main");
      setGateAllowedPaths("forgecruise/");
      setGateAuthorizedProtected("");
      setGateTouchedFile("forgecruise/engine.py");
      setGateAutofixExhausted(false);
      setGatePrApproved(false);
    } else if (presetId === "gate-main-pr") {
      setGateKind("feat");
      setGateSpecApproved(true);
      setGateTargetBranch("main");
      setGateAllowedPaths("forgecruise/");
      setGateAuthorizedProtected("");
      setGateTouchedFile("forgecruise/engine.py");
      setGateAutofixExhausted(false);
      setGatePrApproved(false);
    }
  };

  const applyPocPreset = (presetId: string) => {
    setActivePresetId(presetId);
    setPocMode("blocking_only");
    setPocSeverity("blocker");
    setPocCategory("correctness");
    setPocFilePath("forgecruise/engine.py");
    setPocExit1OutputKind("assertion_failure");
    if (presetId === "poc-exit-0") {
      setPocExitCode(0);
      setPocInconclusivePolicy("keep_blocking");
    } else if (presetId === "poc-exit-1") {
      setPocExitCode(1);
      setPocInconclusivePolicy("keep_blocking");
    } else if (presetId === "poc-exit-124") {
      setPocExitCode(124);
      setPocInconclusivePolicy("keep_blocking");
    } else if (presetId === "poc-exit-2") {
      setPocExitCode(2);
      setPocInconclusivePolicy("keep_blocking");
    }
  };

  const applyEpistemicPreset = (presetId: string) => {
    setActivePresetId(presetId);
    if (presetId === "epi-all-active") {
      setLabLessons(
        DEFAULT_LAB_LESSONS.map((item) => ({ ...item, status: "active" })),
      );
      setLessonSpecPaths("forgecruise/workspace.py, forgecruise/engine.py, web/src/App.tsx");
    } else if (presetId === "epi-candidates-only") {
      setLabLessons(
        DEFAULT_LAB_LESSONS.map((item) => ({ ...item, status: "candidate" })),
      );
      setLessonSpecPaths("forgecruise/workspace.py, forgecruise/engine.py");
    } else if (presetId === "epi-mixed") {
      setLabLessons(DEFAULT_LAB_LESSONS.map((item) => ({ ...item })));
      setLessonSpecPaths("forgecruise/workspace.py, forgecruise/engine.py");
    }
  };

  const applyConcurrencyPreset = (presetId: string) => {
    setActivePresetId(presetId);
    if (presetId === "conc-defer-overlap") {
      setOverlapPolicy("defer");
      setFreshnessPolicy("trial_merge_verify");
      setSpecABranch("feat/concurrent");
      setSpecAPaths("forgecruise/engine.py");
      setSpecBBranch("feat/concurrent");
      setSpecBPaths("forgecruise/");
      setTargetAdvanced(true);
      setGitMergeClean(true);
    } else if (presetId === "conc-disjoint-trial") {
      setOverlapPolicy("defer");
      setFreshnessPolicy("trial_merge_verify");
      setSpecABranch("feat/concurrent");
      setSpecAPaths("forgecruise/engine.py");
      setSpecBBranch("feat/concurrent");
      setSpecBPaths("web/src/");
      setTargetAdvanced(true);
      setGitMergeClean(true);
    } else if (presetId === "conc-diff-branch") {
      setOverlapPolicy("defer");
      setFreshnessPolicy("trial_merge_verify");
      setSpecABranch("feat/stream-a");
      setSpecAPaths("forgecruise/engine.py");
      setSpecBBranch("feat/stream-b");
      setSpecBPaths("forgecruise/engine.py");
      setTargetAdvanced(false);
      setGitMergeClean(true);
    }
  };

  return (
    <div
      className="mx-auto max-w-[1520px] space-y-5 px-4 py-4 sm:px-6"
      data-testid="policy-lab-view"
    >
      {/* Interactive Policy Simulators Lab */}
      <section className="fc-panel p-4 sm:p-5" data-testid="policy-simulators">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Sliders className="h-4 w-4 text-[var(--fc-accent)]" />
            <h1 className="m-0 text-[15px] font-semibold text-[var(--fc-text)]">
              契约、配置与门控策略真值实验台（Policy Truth Lab）
            </h1>
            <span className="fc-pill fc-pill-emerald text-[10.5px]">
              100% 镜像 Python 控制面纯函数规则
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              data-testid="sim-anchor-impl"
              onClick={() => openAnchorSpotlight("impl")}
              className="fc-btn px-2.5 py-1 text-[11.5px]"
            >
              <Code2 className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
              <span>源码锚点：{activeSimAnchor.implSymbol}</span>
            </button>
            <button
              type="button"
              data-testid="sim-anchor-test"
              onClick={() => openAnchorSpotlight("test")}
              className="fc-btn px-2.5 py-1 text-[11.5px]"
            >
              <FlaskConical className="h-3.5 w-3.5 text-[var(--fc-emerald)]" />
              <span>单元测试锚点</span>
            </button>
            <button
              type="button"
              onClick={() =>
                onJumpToModule(
                  activeSimAnchor.implFile,
                  activeSimAnchor.implSymbol,
                )
              }
              className="fc-btn fc-btn-accent px-2.5 py-1 text-[11.5px]"
            >
              <Layers className="h-3.5 w-3.5" />
              <span>在架构图谱打开</span>
            </button>
          </div>
        </div>

        {/* Simulator Switcher Tabs */}
        <div
          role="tablist"
          aria-label="策略推演器切换"
          className="mb-4 grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-4"
        >
          {(
            [
              {
                id: "gates",
                title: "1. 四道门控与路径边界",
                sub: "4-Gate Pipeline & Dotdir Guard",
                icon: ShieldAlert,
              },
              {
                id: "poc",
                title: "2. PoC 沙箱裁决矩阵",
                sub: "Exit Code 0/1/2/124/127 Verdict",
                icon: FlaskConical,
              },
              {
                id: "epistemic",
                title: "3. 认识论隔离与经验周期",
                sub: "Coding Delta vs Review 0 Lessons",
                icon: Lock,
              },
              {
                id: "concurrency",
                title: "4. 并发重叠与合并新鲜度",
                sub: "Path Overlap Defer & Trial-Merge",
                icon: GitBranch,
              },
            ] as const
          ).map((tab) => {
            const Icon = tab.icon;
            const active = activePolicy === tab.id;
            return (
              <button
                key={tab.id}
                type="button"
                role="tab"
                aria-selected={active}
                data-testid={`policy-tab-${tab.id}`}
                onClick={() => onPolicyChange(tab.id)}
                className={`fc-card cursor-pointer p-3 text-left transition-all ${
                  active
                    ? "border-[var(--fc-accent)] bg-[var(--fc-accent-bg)]/45 ring-1 ring-[var(--fc-accent-border)]"
                    : "hover:border-[var(--fc-border-strong)]"
                }`}
              >
                <div className="flex items-center gap-1.5 text-[12.5px] font-semibold text-[var(--fc-text)]">
                  <Icon className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
                  <span>{tab.title}</span>
                </div>
                <div className="fc-mono mt-1 text-[10.5px] text-[var(--fc-text-muted)]">
                  {tab.sub}
                </div>
              </button>
            );
          })}
        </div>

        {/* Simulator 1: Four-Gate & Path Boundary */}
        {activePolicy === "gates" ? (
          <div className="space-y-3" data-testid="sim-gates-panel">
            {/* One-Click Scenario Presets */}
            <div
              className="flex flex-wrap items-center gap-1.5 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3 py-2"
              data-testid="sim-gates-presets"
            >
              <span className="mr-1 inline-flex items-center gap-1 text-[11px] font-semibold text-[var(--fc-text-muted)]">
                <Sparkles className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
                <span>一键工程场景：</span>
              </span>
              {(
                [
                  { id: "gate-auto-close", label: "① 特性分支全自动闭环" },
                  {
                    id: "gate-tests-blocked",
                    label: "② 越权修改 tests/ 被硬拦截",
                  },
                  {
                    id: "gate-github-blocked",
                    label: "③ 未授权触碰 .github/ CI 配置",
                  },
                  {
                    id: "gate-spec-review",
                    label: "④ 新特性前置审批 (0 Token)",
                  },
                  {
                    id: "gate-main-pr",
                    label: "⑤ 受保护主干 main 等待 PR 审批",
                  },
                ] as const
              ).map((preset) => (
                <button
                  key={preset.id}
                  type="button"
                  data-testid={`scenario-preset-${preset.id}`}
                  onClick={() => applyGatePreset(preset.id)}
                  className={`fc-pill cursor-pointer text-[11px] transition-all ${
                    activePresetId === preset.id
                      ? "fc-pill-accent font-semibold ring-1 ring-[var(--fc-accent)]"
                      : "fc-pill-neutral hover:border-[var(--fc-accent)]"
                  }`}
                >
                  {preset.label}
                </button>
              ))}
            </div>

            <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
              <div className="fc-panel-recessed space-y-3 p-4 lg:col-span-4">
              <div className="text-[12px] font-semibold text-[var(--fc-text)]">
                推演输入参数
              </div>

              <div className="grid grid-cols-2 gap-2.5">
                <label className="block space-y-1 text-[11.5px]">
                  <span className="text-[var(--fc-text-secondary)]">
                    Spec 类型 (kind)
                  </span>
                  <select
                    aria-label="Spec kind"
                    data-testid="sim-gates-kind"
                    value={gateKind}
                    onChange={(e) =>
                      setGateKind(e.target.value as SpecKindInput)
                    }
                    className="w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2.5 py-1.5 text-[12px] text-[var(--fc-text)]"
                  >
                    <option value="feat">feat（普通 Spec 默认 spec_review=true；Promotion 默认 false）</option>
                    <option value="fix">fix（默认免前置审批）</option>
                    <option value="refactor">refactor</option>
                    <option value="perf">perf</option>
                  </select>
                </label>

                <label className="block space-y-1 text-[11.5px]">
                  <span className="text-[var(--fc-text-secondary)]">
                    目标分支 (target_branch)
                  </span>
                  <select
                    aria-label="Target branch"
                    data-testid="sim-gates-branch"
                    value={gateTargetBranch}
                    onChange={(e) => setGateTargetBranch(e.target.value)}
                    className="w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2.5 py-1.5 text-[12px] text-[var(--fc-text)]"
                  >
                    <option value="main">main（受保护）</option>
                    <option value="master">master（受保护）</option>
                    <option value="release/1.2">release/1.2（受保护）</option>
                    <option value="release/2026/hotfix">release/2026/hotfix（受保护 · fnmatchcase）</option>
                    <option value="feat/stream">feat/stream（非受保护）</option>
                  </select>
                </label>
              </div>

              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <label className="block space-y-1 text-[11.5px]">
                  <span className="text-[var(--fc-text-secondary)]">
                    allowed_paths
                  </span>
                  <input
                    type="text"
                    aria-label="allowed_paths"
                    data-testid="sim-gates-allowed"
                    value={gateAllowedPaths}
                    onChange={(e) => setGateAllowedPaths(e.target.value)}
                    className="fc-mono w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2.5 py-1.5 text-[11.5px] text-[var(--fc-text)]"
                  />
                </label>
                <label className="block space-y-1 text-[11.5px]">
                  <span className="text-[var(--fc-text-secondary)]">
                    authorized_protected_paths
                  </span>
                  <input
                    type="text"
                    aria-label="authorized_protected_paths"
                    data-testid="sim-gates-authorized"
                    value={gateAuthorizedProtected}
                    onChange={(e) =>
                      setGateAuthorizedProtected(e.target.value)
                    }
                    placeholder="如 tests/ 或 .github/"
                    className="fc-mono w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2.5 py-1.5 text-[11.5px] text-[var(--fc-text)]"
                  />
                </label>
              </div>

              <div className="space-y-1.5">
                <label className="block space-y-1 text-[11.5px]">
                  <span className="text-[var(--fc-text-secondary)]">
                    改动文件 (touched_file，支持点目录验证)
                  </span>
                  <input
                    type="text"
                    aria-label="touched_file"
                    data-testid="sim-gates-touched"
                    value={gateTouchedFile}
                    onChange={(e) => setGateTouchedFile(e.target.value)}
                    className="fc-mono w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2.5 py-1.5 text-[11.5px] text-[var(--fc-text)]"
                  />
                </label>
                <div className="flex flex-wrap gap-1.5">
                  {[
                    "forgecruise/engine.py",
                    ".github/workflows/ci.yml",
                    "tests/test_app.py",
                    "web/src/App.tsx",
                  ].map((preset) => (
                    <button
                      key={preset}
                      type="button"
                      data-testid={`sim-gates-preset-${preset}`}
                      onClick={() => setGateTouchedFile(preset)}
                      className="fc-pill fc-pill-neutral fc-mono cursor-pointer text-[10px] hover:border-[var(--fc-accent)]"
                    >
                      {preset}
                    </button>
                  ))}
                </div>
              </div>

              <div className="flex flex-wrap gap-3 pt-1 text-[12px]">
                <label className="inline-flex cursor-pointer items-center gap-1.5">
                  <input
                    type="checkbox"
                    data-testid="sim-gates-spec-approved"
                    checked={gateSpecApproved}
                    onChange={(e) => setGateSpecApproved(e.target.checked)}
                  />
                  <span>spec_approved</span>
                </label>
                <label className="inline-flex cursor-pointer items-center gap-1.5">
                  <input
                    type="checkbox"
                    data-testid="sim-gates-autofix-exhausted"
                    checked={gateAutofixExhausted}
                    onChange={(e) => setGateAutofixExhausted(e.target.checked)}
                  />
                  <span>达修复轮次上限</span>
                </label>
                <label className="inline-flex cursor-pointer items-center gap-1.5">
                  <input
                    type="checkbox"
                    data-testid="sim-gates-pr-approved"
                    checked={gatePrApproved}
                    onChange={(e) => setGatePrApproved(e.target.checked)}
                  />
                  <span>pr_approved</span>
                </label>
              </div>
            </div>

              <div className="lg:col-span-8" data-testid="sim-gates-output">
                <GatePipelineDiagram
                  result={gateResult}
                  targetBranch={gateTargetBranch}
                  copiedCli={copiedCli}
                  onCopyCli={(cli) => void handleCopyCli(cli)}
                />
              </div>
            </div>
          </div>
        ) : null}

        {/* Simulator 2: PoC Sandbox Gate Verdict Matrix */}
        {activePolicy === "poc" ? (
          <div className="space-y-3" data-testid="sim-poc-panel">
            {/* One-Click Scenario Presets */}
            <div
              className="flex flex-wrap items-center gap-1.5 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3 py-2"
              data-testid="sim-poc-presets"
            >
              <span className="mr-1 inline-flex items-center gap-1 text-[11px] font-semibold text-[var(--fc-text-muted)]">
                <Sparkles className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
                <span>一键 PoC 场景：</span>
              </span>
              {(
                [
                  {
                    id: "poc-exit-0",
                    label: "① 退出码 0 证伪误报 (放行)",
                  },
                  {
                    id: "poc-exit-1",
                    label: "② 退出码 1 红灯实锤 (阻断+注入修复)",
                  },
                  {
                    id: "poc-exit-124",
                    label: "③ 退出码 124 超时 (保守拦截 vs 宽松降级)",
                  },
                  {
                    id: "poc-exit-2",
                    label: "④ 退出码 2 收集报错 (inconclusive)",
                  },
                ] as const
              ).map((preset) => (
                <button
                  key={preset.id}
                  type="button"
                  data-testid={`scenario-preset-${preset.id}`}
                  onClick={() => applyPocPreset(preset.id)}
                  className={`fc-pill cursor-pointer text-[11px] transition-all ${
                    activePresetId === preset.id
                      ? "fc-pill-accent font-semibold ring-1 ring-[var(--fc-accent)]"
                      : "fc-pill-neutral hover:border-[var(--fc-accent)]"
                  }`}
                >
                  {preset.label}
                </button>
              ))}
            </div>

            <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
              <div className="fc-panel-recessed space-y-3 p-4 lg:col-span-5">
              <div className="text-[12px] font-semibold text-[var(--fc-text)]">
                PoC 沙箱门控参数
              </div>

              <div className="grid grid-cols-2 gap-2.5">
                <label className="block space-y-1 text-[11.5px]">
                  <span className="text-[var(--fc-text-secondary)]">
                    poc_gate_mode
                  </span>
                  <select
                    aria-label="poc_gate_mode"
                    data-testid="sim-poc-mode"
                    value={pocMode}
                    onChange={(e) =>
                      setPocMode(e.target.value as PocGateModeInput)
                    }
                    className="w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2.5 py-1.5 text-[12px] text-[var(--fc-text)]"
                  >
                    <option value="off">off（关闭）</option>
                    <option value="core_paths">core_paths（核心路径）</option>
                    <option value="blocking_only">
                      blocking_only（全部阻塞发现）
                    </option>
                  </select>
                </label>

                <label className="block space-y-1 text-[11.5px]">
                  <span className="text-[var(--fc-text-secondary)]">
                    poc_inconclusive_policy
                  </span>
                  <select
                    aria-label="poc_inconclusive_policy"
                    data-testid="sim-poc-inconclusive"
                    value={pocInconclusivePolicy}
                    onChange={(e) =>
                      setPocInconclusivePolicy(
                        e.target.value as PocInconclusivePolicyInput,
                      )
                    }
                    className="w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2.5 py-1.5 text-[12px] text-[var(--fc-text)]"
                  >
                    <option value="keep_blocking">
                      keep_blocking（默认 fail-safe）
                    </option>
                    <option value="downgrade">downgrade（降级放行）</option>
                  </select>
                </label>
              </div>

              <div className="grid grid-cols-2 gap-2.5">
                <label className="block space-y-1 text-[11.5px]">
                  <span className="text-[var(--fc-text-secondary)]">
                    Finding Severity
                  </span>
                  <select
                    aria-label="Finding Severity"
                    data-testid="sim-poc-severity"
                    value={pocSeverity}
                    onChange={(e) =>
                      setPocSeverity(e.target.value as FindingSeverityInput)
                    }
                    className="w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2.5 py-1.5 text-[12px] text-[var(--fc-text)]"
                  >
                    <option value="blocker">blocker</option>
                    <option value="major">major</option>
                    <option value="minor">minor（非阻塞）</option>
                  </select>
                </label>

                <label className="block space-y-1 text-[11.5px]">
                  <span className="text-[var(--fc-text-secondary)]">
                    Finding Category
                  </span>
                  <select
                    aria-label="Finding Category"
                    data-testid="sim-poc-category"
                    value={pocCategory}
                    onChange={(e) =>
                      setPocCategory(e.target.value as FindingCategoryInput)
                    }
                    className="w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2.5 py-1.5 text-[12px] text-[var(--fc-text)]"
                  >
                    <option value="correctness">correctness</option>
                    <option value="boundary">boundary</option>
                    <option value="security">security</option>
                    <option value="style">style（不在默认列表）</option>
                  </select>
                </label>
              </div>

              <label className="block space-y-1 text-[11.5px]">
                <span className="text-[var(--fc-text-secondary)]">
                  Finding 命中路径（core_paths 规则：forgecruise/**, app/**）
                </span>
                <input
                  type="text"
                  aria-label="PoC file path"
                  data-testid="sim-poc-path"
                  value={pocFilePath}
                  onChange={(e) => setPocFilePath(e.target.value)}
                  className="fc-mono w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2.5 py-1.5 text-[11.5px] text-[var(--fc-text)]"
                />
              </label>

              <div className="space-y-1.5">
                <div className="text-[11.5px] text-[var(--fc-text-secondary)]">
                  临时沙箱 PoC 执行退出码 (exit_code)
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {(
                    [
                      { code: 0, label: "0 · 通过(误报)" },
                      { code: 1, label: "1 · 断言失败(复现)" },
                      { code: 2, label: "2 · 语法/收集错" },
                      { code: 124, label: "124 · 超时" },
                      { code: 127, label: "127 · 缺少命令" },
                    ] as const
                  ).map((item) => (
                    <button
                      key={item.code}
                      type="button"
                      data-testid={`sim-poc-exit-${item.code}`}
                      onClick={() => setPocExitCode(item.code)}
                      className={`fc-pill fc-mono cursor-pointer ${
                        pocExitCode === item.code
                          ? "fc-pill-accent"
                          : "fc-pill-neutral"
                      }`}
                    >
                      {item.label}
                    </button>
                  ))}
                </div>
              </div>

              {pocExitCode === 1 ? (
                <label className="block space-y-1 text-[11.5px]">
                  <span className="text-[var(--fc-text-secondary)]">
                    Exit 1 输出类别（镜像 classify_poc_execution）
                  </span>
                  <select
                    aria-label="Exit 1 output kind"
                    data-testid="sim-poc-exit1-output"
                    value={pocExit1OutputKind}
                    onChange={(e) =>
                      setPocExit1OutputKind(
                        e.target.value as PocExit1OutputKind,
                      )
                    }
                    className="w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2.5 py-1.5 text-[12px] text-[var(--fc-text)]"
                  >
                    <option value="assertion_failure">
                      AssertionError 非空断言失败（confirmed）
                    </option>
                    <option value="collection_or_import_error">
                      ImportError / SyntaxError 环境收集错（inconclusive）
                    </option>
                    <option value="empty_output">
                      空输出（inconclusive）
                    </option>
                  </select>
                </label>
              ) : null}
            </div>

            <div
              className="fc-panel-recessed space-y-3 p-4 lg:col-span-7"
              data-testid="sim-poc-output"
            >
              <div className="flex flex-wrap items-center gap-2">
                <span
                  data-testid="sim-poc-blocking-badge"
                  className={`fc-pill font-semibold ${
                    pocResult.blocksMerge ? "fc-pill-rose" : "fc-pill-emerald"
                  }`}
                >
                  {pocResult.blocksMerge
                    ? "BLOCKS MERGE · 阻断合入"
                    : "NON-BLOCKING · 放行降级"}
                </span>
                <span
                  data-testid="sim-poc-status-badge"
                  className="fc-pill fc-pill-blue fc-mono"
                >
                  poc_status: {pocResult.pocStatus ?? "skipped"}
                </span>
                <span
                  data-testid="sim-poc-disposition-badge"
                  className="fc-pill fc-pill-accent fc-mono"
                >
                  disposition: {pocResult.finalDisposition}
                </span>
                <span className="fc-pill fc-pill-neutral fc-mono">
                  severity: {pocResult.finalSeverity}
                </span>
              </div>

              <div className="rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface)] p-3">
                <div className="fc-mono text-[11.5px] font-semibold text-[var(--fc-text)]">
                  {pocResult.exitCodeMeaningZh}
                </div>
                <p className="m-0 mt-1.5 text-[12px] text-[var(--fc-text-secondary)]">
                  {pocResult.skipReasonZh ?? pocResult.explanationZh}
                </p>
              </div>

              {/* Compact exit-code verdict truth matrix */}
              <div className="overflow-x-auto rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface)]">
                <table className="w-full border-collapse text-left text-[11.5px]">
                  <thead>
                    <tr className="border-b border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] text-[var(--fc-text-muted)]">
                      <th className="px-3 py-2">退出码</th>
                      <th className="px-3 py-2">分类 (poc_status)</th>
                      <th className="px-3 py-2">keep_blocking 裁决</th>
                      <th className="px-3 py-2">downgrade 裁决</th>
                    </tr>
                  </thead>
                  <tbody className="fc-mono divide-y divide-[var(--fc-border)]">
                    {[
                      ["0", "refuted", "降级 minor (refuted_by_poc)", "降级 minor (refuted_by_poc)"],
                      ["1 (Assert)", "confirmed", "阻断 (confirmed_by_poc)", "阻断 (confirmed_by_poc)"],
                      ["2 / 124 / 127", "inconclusive", "保持阻断 (fail-safe)", "降级 minor (refuted_by_poc)"],
                    ].map(([code, status, keep, down]) => (
                      <tr key={code}>
                        <td className="px-3 py-1.5 font-semibold text-[var(--fc-text)]">{code}</td>
                        <td className="px-3 py-1.5 text-[var(--fc-accent)]">{status}</td>
                        <td className="px-3 py-1.5 text-[var(--fc-text-secondary)]">{keep}</td>
                        <td className="px-3 py-1.5 text-[var(--fc-text-secondary)]">{down}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
            </div>
          </div>
        ) : null}

        {/* Simulator 3: Epistemic Isolation & Lesson Lifecycle Lab */}
        {activePolicy === "epistemic" ? (
          <div className="space-y-3" data-testid="sim-epistemic-panel">
            {/* One-Click Scenario Presets */}
            <div
              className="flex flex-wrap items-center gap-1.5 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3 py-2"
              data-testid="sim-epistemic-presets"
            >
              <span className="mr-1 inline-flex items-center gap-1 text-[11px] font-semibold text-[var(--fc-text-muted)]">
                <Sparkles className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
                <span>一键隔离场景：</span>
              </span>
              {(
                [
                  {
                    id: "epi-all-active",
                    label: "① 全部激活 (观察单向分流)",
                  },
                  {
                    id: "epi-candidates-only",
                    label: "② 仅候选态 (0 注入)",
                  },
                  {
                    id: "epi-mixed",
                    label: "③ 混合三态对比",
                  },
                ] as const
              ).map((preset) => (
                <button
                  key={preset.id}
                  type="button"
                  data-testid={`scenario-preset-${preset.id}`}
                  onClick={() => applyEpistemicPreset(preset.id)}
                  className={`fc-pill cursor-pointer text-[11px] transition-all ${
                    activePresetId === preset.id
                      ? "fc-pill-accent font-semibold ring-1 ring-[var(--fc-accent)]"
                      : "fc-pill-neutral hover:border-[var(--fc-accent)]"
                  }`}
                >
                  {preset.label}
                </button>
              ))}
            </div>

            <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
              <div className="fc-panel-recessed space-y-3 p-4 lg:col-span-5">
              <div className="text-[12px] font-semibold text-[var(--fc-text)]">
                切换经验生命周期状态（specs/lessons/*.yaml）
              </div>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                <label className="block space-y-1 text-[11.5px] sm:col-span-2">
                  <span className="text-[var(--fc-text-secondary)]">
                    当前 Spec allowed_paths
                  </span>
                  <input
                    type="text"
                    aria-label="Spec allowed paths for lessons"
                    data-testid="sim-epistemic-spec-paths"
                    value={lessonSpecPaths}
                    onChange={(e) => setLessonSpecPaths(e.target.value)}
                    className="fc-mono w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2.5 py-1.5 text-[11.5px] text-[var(--fc-text)]"
                  />
                </label>
                <label className="block space-y-1 text-[11.5px]">
                  <span className="text-[var(--fc-text-secondary)]">
                    Spec 类型 (kind)
                  </span>
                  <select
                    aria-label="Spec kind for lessons"
                    data-testid="sim-epistemic-spec-kind"
                    value={lessonSpecKind}
                    onChange={(e) =>
                      setLessonSpecKind(e.target.value as SpecKindInput)
                    }
                    className="w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2 py-1.5 text-[12px] text-[var(--fc-text)]"
                  >
                    <option value="fix">fix</option>
                    <option value="feat">feat</option>
                    <option value="refactor">refactor</option>
                    <option value="perf">perf</option>
                  </select>
                </label>
              </div>

              <div className="space-y-2">
                {labLessons.map((lesson) => (
                  <div
                    key={lesson.id}
                    data-testid={`sim-lesson-card-${lesson.id}`}
                    className="rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface)] p-2.5"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="fc-mono text-[11.5px] font-semibold text-[var(--fc-text)]">
                        {lesson.id} · {lesson.title}
                      </span>
                      <div className="inline-flex rounded border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] p-0.5">
                        {(["candidate", "active", "archived"] as const).map(
                          (st) => (
                            <button
                              key={st}
                              type="button"
                              data-testid={`sim-lesson-${lesson.id}-${st}`}
                              onClick={() =>
                                handleLessonStatusChange(lesson.id, st)
                              }
                              className={`cursor-pointer rounded px-2 py-0.5 text-[10.5px] font-medium ${
                                lesson.status === st
                                  ? st === "active"
                                    ? "bg-[var(--fc-emerald-bg)] text-[var(--fc-emerald)]"
                                    : st === "candidate"
                                      ? "bg-[var(--fc-amber-bg)] text-[var(--fc-amber)]"
                                      : "bg-[var(--fc-surface)] text-[var(--fc-text-muted)]"
                                  : "text-[var(--fc-text-secondary)]"
                              }`}
                            >
                              {st}
                            </button>
                          ),
                        )}
                      </div>
                    </div>
                    <div className="fc-mono mt-1 text-[10.5px] text-[var(--fc-text-muted)]">
                      path_globs: [{lesson.pathGlobs.join(", ")}] · applies_to_kinds: [{lesson.appliesToKinds.join(", ")}]
                    </div>
                  </div>
                ))}
              </div>
            </div>

            <div
              className="space-y-3 lg:col-span-7"
              data-testid="sim-epistemic-output"
            >
              {/* Live Left-to-Right Epistemic Firewall Routing SVG Diagram */}
              <EpistemicRoutingDiagram
                lessons={labLessons}
                result={epistemicResult}
              />

              <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                {/* Coding side */}
                <div className="fc-panel-recessed flex flex-col justify-between space-y-2.5 p-4">
                <div className="space-y-2">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[12px] font-semibold text-[var(--fc-text)]">
                      run_coding(req, lessons)
                    </span>
                    <span
                      data-testid="sim-epistemic-coding-count"
                      className="fc-pill fc-pill-accent fc-mono"
                    >
                      注入 {epistemicResult.codingInjectedLessons.length} 条经验
                    </span>
                  </div>
                  <pre
                    data-testid="sim-epistemic-coding-prompt"
                    className="fc-mono max-h-44 overflow-auto rounded-md border border-[var(--fc-border)] bg-[var(--fc-code-bg)] p-2.5 text-[11px] whitespace-pre-wrap text-[var(--fc-text)]"
                  >
                    {epistemicResult.codingPromptPreview}
                  </pre>
                </div>
                {epistemicResult.skippedLessons.length > 0 ? (
                  <div className="space-y-1 text-[11px] text-[var(--fc-text-muted)]">
                    {epistemicResult.skippedLessons.map((s) => (
                      <div key={s.lesson.id}>
                        • <span className="fc-mono">{s.lesson.id}</span>:{" "}
                        {s.reasonZh}
                      </div>
                    ))}
                  </div>
                ) : null}
              </div>

              {/* Review Firewall side */}
              <div className="fc-boundary-wall flex flex-col justify-between space-y-2.5 bg-[var(--fc-emerald-bg)]/40 p-4">
                <div className="space-y-2">
                  <div className="flex items-center justify-between gap-2">
                    <span className="inline-flex items-center gap-1.5 text-[12px] font-semibold text-[var(--fc-emerald)]">
                      <Lock className="h-3.5 w-3.5" />
                      run_review(req) · 物理隔离墙
                    </span>
                    <span
                      data-testid="sim-epistemic-review-count"
                      className="fc-pill fc-pill-emerald fc-mono"
                    >
                      lessons_injected: [] (0)
                    </span>
                  </div>
                  <pre className="fc-mono rounded-md border border-[var(--fc-emerald-border)] bg-[var(--fc-code-bg)] p-2.5 text-[11px] whitespace-pre-wrap text-[var(--fc-emerald)]">
                    {`# Independent Review Input\nlessons_injected = []  # ALWAYS 0\n# Protocol signature excludes lessons entirely:\n# def run_review(self, request: ReviewRequest) -> ReviewResult`}
                  </pre>
                </div>
                <p className="m-0 text-[11.5px] text-[var(--fc-text-secondary)]">
                  {epistemicResult.reviewPromptNoteZh}
                </p>
              </div>
              </div>
            </div>
            </div>
          </div>
        ) : null}

        {/* Simulator 4: Concurrency Overlap & Merge Freshness */}
        {activePolicy === "concurrency" ? (
          <div className="space-y-3" data-testid="sim-concurrency-panel">
            {/* One-Click Scenario Presets */}
            <div
              className="flex flex-wrap items-center gap-1.5 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3 py-2"
              data-testid="sim-concurrency-presets"
            >
              <span className="mr-1 inline-flex items-center gap-1 text-[11px] font-semibold text-[var(--fc-text-muted)]">
                <Sparkles className="h-3.5 w-3.5 text-[var(--fc-accent)]" />
                <span>一键并发场景：</span>
              </span>
              {(
                [
                  {
                    id: "conc-defer-overlap",
                    label: "① 同分支路径重叠 -> Defer 避让",
                  },
                  {
                    id: "conc-disjoint-trial",
                    label: "② 同分支路径不相交 -> 并行 + 试合并复验",
                  },
                  {
                    id: "conc-diff-branch",
                    label: "③ 不同分支 -> 零阻塞并行",
                  },
                ] as const
              ).map((preset) => (
                <button
                  key={preset.id}
                  type="button"
                  data-testid={`scenario-preset-${preset.id}`}
                  onClick={() => applyConcurrencyPreset(preset.id)}
                  className={`fc-pill cursor-pointer text-[11px] transition-all ${
                    activePresetId === preset.id
                      ? "fc-pill-accent font-semibold ring-1 ring-[var(--fc-accent)]"
                      : "fc-pill-neutral hover:border-[var(--fc-accent)]"
                  }`}
                >
                  {preset.label}
                </button>
              ))}
            </div>

            <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
              <div className="fc-panel-recessed space-y-3 p-4 lg:col-span-5">
              <div className="text-[12px] font-semibold text-[var(--fc-text)]">
                并发调度与合入队列参数
              </div>

              <div className="grid grid-cols-2 gap-2.5">
                <label className="block space-y-1 text-[11.5px]">
                  <span className="text-[var(--fc-text-secondary)]">
                    path_overlap_policy
                  </span>
                  <select
                    aria-label="path_overlap_policy"
                    data-testid="sim-conc-overlap-policy"
                    value={overlapPolicy}
                    onChange={(e) =>
                      setOverlapPolicy(e.target.value as PathOverlapPolicyInput)
                    }
                    className="w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2.5 py-1.5 text-[12px] text-[var(--fc-text)]"
                  >
                    <option value="defer">defer（默认避让排队）</option>
                    <option value="allow">allow（放行并发）</option>
                  </select>
                </label>

                <label className="block space-y-1 text-[11.5px]">
                  <span className="text-[var(--fc-text-secondary)]">
                    merge_freshness_policy
                  </span>
                  <select
                    aria-label="merge_freshness_policy"
                    data-testid="sim-conc-freshness-policy"
                    value={freshnessPolicy}
                    onChange={(e) =>
                      setFreshnessPolicy(
                        e.target.value as MergeFreshnessPolicyInput,
                      )
                    }
                    className="w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2.5 py-1.5 text-[12px] text-[var(--fc-text)]"
                  >
                    <option value="trial_merge_verify">
                      trial_merge_verify（默认试合并重验）
                    </option>
                    <option value="merge_if_clean">
                      merge_if_clean（无冲突快合）
                    </option>
                  </select>
                </label>
              </div>

              <div className="grid grid-cols-2 gap-2.5">
                <label className="block space-y-1 text-[11.5px]">
                  <span className="text-[var(--fc-text-secondary)]">
                    Spec A (FIX-001) 分支
                  </span>
                  <input
                    type="text"
                    aria-label="Spec A target branch"
                    data-testid="sim-conc-branch-a"
                    value={specABranch}
                    onChange={(e) => setSpecABranch(e.target.value)}
                    className="fc-mono w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2 py-1.5 text-[11.5px] text-[var(--fc-text)]"
                  />
                </label>
                <label className="block space-y-1 text-[11.5px]">
                  <span className="text-[var(--fc-text-secondary)]">
                    Spec A allowed_paths
                  </span>
                  <input
                    type="text"
                    aria-label="Spec A allowed paths"
                    data-testid="sim-conc-paths-a"
                    value={specAPaths}
                    onChange={(e) => setSpecAPaths(e.target.value)}
                    className="fc-mono w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2 py-1.5 text-[11.5px] text-[var(--fc-text)]"
                  />
                </label>
              </div>

              <div className="grid grid-cols-2 gap-2.5">
                <label className="block space-y-1 text-[11.5px]">
                  <span className="text-[var(--fc-text-secondary)]">
                    Spec B (FIX-002) 分支
                  </span>
                  <input
                    type="text"
                    aria-label="Spec B target branch"
                    data-testid="sim-conc-branch-b"
                    value={specBBranch}
                    onChange={(e) => setSpecBBranch(e.target.value)}
                    className="fc-mono w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2 py-1.5 text-[11.5px] text-[var(--fc-text)]"
                  />
                </label>
                <label className="block space-y-1 text-[11.5px]">
                  <span className="text-[var(--fc-text-secondary)]">
                    Spec B allowed_paths
                  </span>
                  <input
                    type="text"
                    aria-label="Spec B allowed paths"
                    data-testid="sim-conc-paths-b"
                    value={specBPaths}
                    onChange={(e) => setSpecBPaths(e.target.value)}
                    className="fc-mono w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] px-2 py-1.5 text-[11.5px] text-[var(--fc-text)]"
                  />
                </label>
              </div>

              <div className="flex flex-wrap gap-3 text-[12px]">
                <label className="inline-flex cursor-pointer items-center gap-1.5">
                  <input
                    type="checkbox"
                    data-testid="sim-conc-target-advanced"
                    checked={targetAdvanced}
                    onChange={(e) => setTargetAdvanced(e.target.checked)}
                  />
                  <span>目标分支 HEAD 已前进</span>
                </label>
                <label className="inline-flex cursor-pointer items-center gap-1.5">
                  <input
                    type="checkbox"
                    data-testid="sim-conc-git-clean"
                    checked={gitMergeClean}
                    onChange={(e) => setGitMergeClean(e.target.checked)}
                  />
                  <span>Git 三方合并无冲突</span>
                </label>
              </div>
            </div>

            <div
              className="fc-panel-recessed space-y-3 p-4 lg:col-span-7"
              data-testid="sim-concurrency-output"
            >
              <div className="flex flex-wrap items-center gap-2">
                <span
                  data-testid="sim-conc-dispatch-badge"
                  className={`fc-pill font-semibold ${
                    concurrencyResult.dispatchDecision === "deferred"
                      ? "fc-pill-amber"
                      : "fc-pill-emerald"
                  }`}
                >
                  {concurrencyResult.dispatchDecision === "deferred"
                    ? "DEFERRED · scheduler.deferred"
                    : "PARALLEL · run.started"}
                </span>
                <span className="fc-pill fc-pill-neutral fc-mono">
                  paths_may_overlap: {String(concurrencyResult.pathsOverlap)}
                </span>
                <span className="fc-pill fc-pill-neutral fc-mono">
                  same_branch: {String(concurrencyResult.sameTargetBranch)}
                </span>
                <span
                  data-testid="sim-conc-merge-badge"
                  className={`fc-pill fc-mono ${
                    concurrencyResult.mergeOutcome ===
                    "conflict_circuit_breaker"
                      ? "fc-pill-rose"
                      : concurrencyResult.mergeOutcome === "trial_merge_verify"
                        ? "fc-pill-blue"
                        : "fc-pill-emerald"
                  }`}
                >
                  merge: {concurrencyResult.mergeOutcome}
                </span>
              </div>

              <div className="rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface)] p-3">
                <div className="text-[12px] font-semibold text-[var(--fc-text)]">
                  阶段 1 · 调度器派发裁决 ({concurrencyResult.schedulerEventType})
                </div>
                <p className="m-0 mt-1 text-[12px] text-[var(--fc-text-secondary)]">
                  {concurrencyResult.dispatchDetailZh}
                </p>
              </div>

              <div className="rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface)] p-3">
                <div className="text-[12px] font-semibold text-[var(--fc-text)]">
                  阶段 2 · 按分支串行 Merge Queue 与新鲜度校验
                </div>
                <p className="m-0 mt-1 text-[12px] text-[var(--fc-text-secondary)]">
                  {concurrencyResult.mergeDetailZh}
                </p>
              </div>
            </div>
            </div>
          </div>
        ) : null}
      </section>

      {/* Auto-Reflected Truth Reference Table + Live CodeSpotlight */}
      <section className="fc-panel p-4 sm:p-5" data-testid="policy-reference-catalog">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2">
            <FileText className="h-4 w-4 text-[var(--fc-blue)]" />
            <h2 className="m-0 text-[14.5px] font-semibold text-[var(--fc-text)]">
              实时自动内省参考目录（Auto-Reflected Truth Reference）
            </h2>
            <span className="fc-pill fc-pill-neutral text-[10.5px]">
              点击任意行打开源码 Spotlight
            </span>
          </div>

          <div className="relative w-full sm:w-72">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--fc-text-muted)]" />
            <input
              type="text"
              value={refQuery}
              onChange={(e) => setRefQuery(e.target.value)}
              placeholder="筛选配置键、环境变量、模型、CLI 或 API..."
              aria-label="筛选契约与参考目录"
              data-testid="policy-ref-search"
              className="w-full rounded-md border border-[var(--fc-border)] bg-[var(--fc-surface)] py-1.5 pl-8 pr-2.5 text-[12px] text-[var(--fc-text)] outline-none focus:border-[var(--fc-accent)]"
            />
          </div>
        </div>

        {/* Reference Tabs */}
        <div
          role="tablist"
          aria-label="自动内省参考分类"
          className="mb-4 flex flex-wrap items-center gap-1.5 border-b border-[var(--fc-border)] pb-3"
        >
          {(
            [
              {
                id: "configs",
                label: `配置项与五层覆盖 (${flatConfigRows.length})`,
              },
              {
                id: "models",
                label: `领域枚举与模型 (${allModelsAndEnums.length})`,
              },
              {
                id: "cli",
                label: `CLI 命令树 (${cliCommands.length})`,
              },
              {
                id: "api",
                label: `只读 API 路由 (${apiRoutes.length})`,
              },
            ] as const
          ).map((tab) => (
            <button
              key={tab.id}
              type="button"
              role="tab"
              aria-selected={activeLabTab === tab.id}
              data-testid={`ref-tab-${tab.id}`}
              onClick={() => onLabTabChange(tab.id)}
              className={`fc-btn px-3 py-1.5 text-[12px] ${
                activeLabTab === tab.id ? "fc-btn-accent" : ""
              }`}
            >
              {tab.label}
            </button>
          ))}
        </div>

        <div
          className={`grid grid-cols-1 gap-4 ${
            spotlight ? "xl:grid-cols-12" : ""
          }`}
        >
          <div className={spotlight ? "xl:col-span-7" : "w-full"}>
            {/* TAB 1: Configs */}
            {activeLabTab === "configs" ? (
              <div className="space-y-3" data-testid="ref-panel-configs">
                {/* 5-Layer Override Precedence Chain */}
                {configs.precedence_layers.length > 0 ? (
                  <div className="fc-panel-recessed p-3">
                    <div className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-[var(--fc-text-muted)]">
                      五层配置覆盖优先级（低 → 高）
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5">
                      {configs.precedence_layers.map((layer, idx) => (
                        <div
                          key={layer.layer}
                          className="inline-flex items-center gap-1.5"
                        >
                          <span
                            title={`${layer.path_pattern} — ${layer.description_zh}`}
                            className="fc-pill fc-pill-accent fc-mono text-[10.5px]"
                          >
                            {layer.rank}. {layer.layer}
                          </span>
                          {idx < configs.precedence_layers.length - 1 ? (
                            <ArrowRight className="h-3 w-3 text-[var(--fc-text-muted)]" />
                          ) : null}
                        </div>
                      ))}
                    </div>
                  </div>
                ) : null}

                {/* Progressive Disclosure Toggle: Curated Core (~16) vs Full 219-Item Catalog */}
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-3 py-2">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <button
                      type="button"
                      data-testid="config-mode-core"
                      aria-pressed={!effectiveShowAllConfigs}
                      onClick={() => {
                        setShowAllConfigs(false);
                        setConfigSchemaFilter("all");
                        setRefQuery("");
                      }}
                      className={`fc-pill cursor-pointer text-[11px] ${
                        !effectiveShowAllConfigs
                          ? "fc-pill-accent font-semibold"
                          : "fc-pill-neutral"
                      }`}
                    >
                      核心高频策略（{coreConfigRows.length} 项）
                    </button>
                    <button
                      type="button"
                      data-testid="config-mode-all"
                      aria-pressed={effectiveShowAllConfigs}
                      onClick={() => setShowAllConfigs(true)}
                      className={`fc-pill cursor-pointer text-[11px] ${
                        effectiveShowAllConfigs
                          ? "fc-pill-blue font-semibold"
                          : "fc-pill-neutral"
                      }`}
                    >
                      查看全部 {flatConfigRows.length} 项完整内省目录
                    </button>
                  </div>

                  <div className="flex items-center gap-2 text-[11px] text-[var(--fc-text-muted)]">
                    {normalizedQuery.length > 0 && !showAllConfigs ? (
                      <span
                        data-testid="config-auto-expanded-badge"
                        className="fc-pill fc-pill-amber text-[10px]"
                      >
                        搜索已自动展开全部 {flatConfigRows.length} 项
                      </span>
                    ) : null}
                    <span
                      data-testid="config-visible-count"
                      className="fc-mono text-[10.5px]"
                    >
                      当前显示 {filteredConfigRows.length} /{" "}
                      {flatConfigRows.length} 项
                    </span>
                  </div>
                </div>

                {/* Schema filter pills (shown when viewing full catalog) */}
                {effectiveShowAllConfigs ? (
                  <div className="flex flex-wrap items-center gap-1.5">
                    <button
                      type="button"
                      onClick={() => setConfigSchemaFilter("all")}
                      className={`fc-pill cursor-pointer ${
                        configSchemaFilter === "all"
                          ? "fc-pill-accent"
                          : "fc-pill-neutral"
                      }`}
                    >
                      全部配置模型 ({flatConfigRows.length})
                    </button>
                    {configs.schemas.map((schema) => (
                      <button
                        key={schema.name}
                        type="button"
                        onClick={() =>
                          setConfigSchemaFilter(
                            configSchemaFilter === schema.name
                              ? "all"
                              : schema.name,
                          )
                        }
                        className={`fc-pill fc-mono cursor-pointer ${
                          configSchemaFilter === schema.name
                            ? "fc-pill-blue"
                            : "fc-pill-neutral"
                        }`}
                      >
                        {schema.name} ({schema.fields.length})
                      </button>
                    ))}
                  </div>
                ) : null}

                {/* Config Fields Table */}
                <div className="max-h-[460px] overflow-auto rounded-lg border border-[var(--fc-border)]">
                  <table className="w-full border-collapse text-left text-[11.5px]">
                    <thead className="sticky top-0 z-10 bg-[var(--fc-surface-recessed)] text-[var(--fc-text-muted)]">
                      <tr className="border-b border-[var(--fc-border)]">
                        <th className="px-3 py-2">字段 (Schema.Field)</th>
                        <th className="px-3 py-2">类型</th>
                        <th className="px-3 py-2">默认值</th>
                        <th className="px-3 py-2">覆盖优先级 & 环境变量</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-[var(--fc-border)]">
                      {filteredConfigRows.map((row) => (
                        <tr
                          key={row.id}
                          data-testid={`config-row-${row.id}`}
                          onClick={() =>
                            setSpotlight({
                              title: `配置字段 · ${row.id}`,
                              file: row.file,
                              symbol: `${row.schemaName}.${row.field.name}`,
                              startLine: row.startLine,
                              endLine: row.endLine,
                              fallbackCode: buildConfigFieldFallback(
                                row.schemaName,
                                row.field,
                              ),
                              moduleJumpPath: row.file,
                            })
                          }
                          className="cursor-pointer transition-colors hover:bg-[var(--fc-accent-bg)]/35"
                        >
                          <td className="px-3 py-2">
                            <div className="fc-mono font-semibold text-[var(--fc-text)]">
                              {row.field.name}
                            </div>
                            <div className="fc-mono text-[10px] text-[var(--fc-text-muted)]">
                              {row.schemaName}
                            </div>
                          </td>
                          <td className="fc-mono px-3 py-2 text-[var(--fc-blue)]">
                            {row.field.type}
                          </td>
                          <td className="fc-mono px-3 py-2 text-[var(--fc-text-secondary)]">
                            {formatDefaultValue(row.field.default)}
                          </td>
                          <td className="px-3 py-2">
                            <div className="fc-mono text-[10.5px] text-[var(--fc-text-secondary)]">
                              {row.precedenceChain}
                            </div>
                            {row.field.env_var ? (
                              <span className="fc-pill fc-pill-amber fc-mono mt-1 text-[9.5px]">
                                {row.field.env_var}
                              </span>
                            ) : null}
                          </td>
                        </tr>
                      ))}
                      {filteredConfigRows.length === 0 ? (
                        <tr>
                          <td
                            colSpan={4}
                            className="py-8 text-center text-[var(--fc-text-muted)]"
                          >
                            没有匹配的配置字段。
                          </td>
                        </tr>
                      ) : null}
                    </tbody>
                  </table>
                </div>
              </div>
            ) : null}

            {/* TAB 2: Domain Enums & Models */}
            {activeLabTab === "models" ? (
              <div className="space-y-3" data-testid="ref-panel-models">
                <div className="flex flex-wrap items-center gap-1.5">
                  {(
                    [
                      { id: "all", label: `全部 (${allModelsAndEnums.length})` },
                      {
                        id: "enum",
                        label: `枚举 Enum (${allModelsAndEnums.filter((m) => m.kind === "enum").length})`,
                      },
                      {
                        id: "model",
                        label: `Pydantic 模型 (${allModelsAndEnums.filter((m) => m.kind === "model").length})`,
                      },
                    ] as const
                  ).map((opt) => (
                    <button
                      key={opt.id}
                      type="button"
                      onClick={() => setModelKindFilter(opt.id)}
                      className={`fc-pill cursor-pointer ${
                        modelKindFilter === opt.id
                          ? "fc-pill-accent"
                          : "fc-pill-neutral"
                      }`}
                    >
                      {opt.label}
                    </button>
                  ))}
                </div>

                <div className="max-h-[460px] space-y-2 overflow-y-auto pr-1">
                  {filteredModels.map((item) => (
                    <button
                      key={`${item.file}:${item.name}`}
                      type="button"
                      data-testid={`model-row-${item.name}`}
                      onClick={() =>
                        setSpotlight({
                          title: `${item.kind === "enum" ? "枚举" : "模型"} · ${item.name}`,
                          file: item.file,
                          symbol: item.name,
                          startLine: item.start_line,
                          endLine: item.end_line,
                          fallbackCode: buildModelFallback(item),
                          moduleJumpPath: item.file,
                        })
                      }
                      className="fc-card fc-card-interactive block w-full p-3 text-left"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-2">
                          <span
                            className={`fc-pill fc-mono text-[10px] ${
                              item.kind === "enum"
                                ? "fc-pill-amber"
                                : "fc-pill-blue"
                            }`}
                          >
                            {item.kind}
                          </span>
                          <span className="fc-mono text-[12.5px] font-semibold text-[var(--fc-text)]">
                            {item.name}
                          </span>
                        </div>
                        <span className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
                          {item.file}:L{item.start_line}-L{item.end_line}
                        </span>
                      </div>
                      {item.docstring ? (
                        <div className="mt-1 text-[11.5px] text-[var(--fc-text-secondary)]">
                          {item.docstring}
                        </div>
                      ) : null}
                      {item.kind === "enum" ? (
                        <div className="mt-2 flex flex-wrap gap-1">
                          {item.values.map((v) => (
                            <span
                              key={v}
                              className="fc-pill fc-pill-neutral fc-mono text-[10px]"
                            >
                              {v}
                            </span>
                          ))}
                        </div>
                      ) : (
                        <div className="fc-mono mt-2 flex flex-wrap gap-1 text-[10px] text-[var(--fc-text-muted)]">
                          {item.fields.slice(0, 8).map((f) => (
                            <span
                              key={f.name}
                              className="rounded border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-1.5 py-0.5"
                            >
                              {f.name}: {f.type}
                            </span>
                          ))}
                          {item.fields.length > 8 ? (
                            <span>+{item.fields.length - 8} 字段</span>
                          ) : null}
                        </div>
                      )}
                    </button>
                  ))}
                </div>
              </div>
            ) : null}

            {/* TAB 3: CLI Command Tree */}
            {activeLabTab === "cli" ? (
              <div className="space-y-3" data-testid="ref-panel-cli">
                <div className="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => setCliGroupFilter("all")}
                    className={`fc-pill cursor-pointer ${
                      cliGroupFilter === "all"
                        ? "fc-pill-accent"
                        : "fc-pill-neutral"
                    }`}
                  >
                    全部命令组 ({cliCommands.length})
                  </button>
                  {cliGroups.map((group) => (
                    <button
                      key={group}
                      type="button"
                      onClick={() =>
                        setCliGroupFilter(
                          cliGroupFilter === group ? "all" : group,
                        )
                      }
                      className={`fc-pill fc-mono cursor-pointer ${
                        cliGroupFilter === group
                          ? "fc-pill-blue"
                          : "fc-pill-neutral"
                      }`}
                    >
                      {group}
                    </button>
                  ))}
                </div>

                <div className="max-h-[460px] overflow-auto rounded-lg border border-[var(--fc-border)]">
                  <table className="w-full border-collapse text-left text-[11.5px]">
                    <thead className="sticky top-0 z-10 bg-[var(--fc-surface-recessed)] text-[var(--fc-text-muted)]">
                      <tr className="border-b border-[var(--fc-border)]">
                        <th className="px-3 py-2">CLI 命令</th>
                        <th className="px-3 py-2">分组</th>
                        <th className="px-3 py-2">说明与参数</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-[var(--fc-border)]">
                      {filteredCliCommands.map((cmd) => (
                        <tr
                          key={cmd.command}
                          data-testid={`cli-row-${cmd.command}`}
                          onClick={() =>
                            setSpotlight({
                              title: `CLI · ${cmd.command}`,
                              file: cmd.file,
                              symbol: cmd.symbol,
                              startLine: cmd.start_line,
                              endLine: cmd.end_line,
                              fallbackCode: buildCliFallback(cmd),
                              moduleJumpPath: cmd.file,
                            })
                          }
                          className="cursor-pointer transition-colors hover:bg-[var(--fc-accent-bg)]/35"
                        >
                          <td className="fc-mono px-3 py-2 font-semibold text-[var(--fc-accent)]">
                            {cmd.command}
                          </td>
                          <td className="px-3 py-2">
                            <span className="fc-pill fc-pill-neutral fc-mono text-[10px]">
                              {cmd.group}
                            </span>
                          </td>
                          <td className="px-3 py-2 text-[var(--fc-text-secondary)]">
                            <div>{cmd.help}</div>
                            {cmd.options.length > 0 ? (
                              <div className="fc-mono mt-1 flex flex-wrap gap-1 text-[10px] text-[var(--fc-text-muted)]">
                                {cmd.options.slice(0, 6).map((opt) => (
                                  <span
                                    key={opt.name}
                                    className="rounded border border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-1"
                                  >
                                    {opt.flags[0] ?? opt.name}
                                  </span>
                                ))}
                              </div>
                            ) : null}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ) : null}

            {/* TAB 4: Read-Only API Routes */}
            {activeLabTab === "api" ? (
              <div className="space-y-3" data-testid="ref-panel-api">
                <div
                  className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--fc-emerald-border)] bg-[var(--fc-emerald-bg)]/45 px-3.5 py-2.5"
                  data-testid="api-readonly-proof"
                >
                  <div className="flex items-center gap-2 text-[12px] font-semibold text-[var(--fc-emerald)]">
                    <ShieldCheck className="h-4 w-4" />
                    <span>
                      {allRoutesReadOnly
                        ? `只读契约校验通过：共 ${apiRoutes.length} 个 FastAPI 端点，100% 为 GET / SSE，零 POST / PUT / PATCH / DELETE 写接口`
                        : "检测到非只读路由"}
                    </span>
                  </div>
                  <span className="fc-pill fc-pill-emerald fc-mono text-[10px]">
                    0 WRITE ENDPOINTS
                  </span>
                </div>

                <div className="overflow-auto rounded-lg border border-[var(--fc-border)]">
                  <table className="w-full border-collapse text-left text-[11.5px]">
                    <thead className="bg-[var(--fc-surface-recessed)] text-[var(--fc-text-muted)]">
                      <tr className="border-b border-[var(--fc-border)]">
                        <th className="px-3 py-2">方法</th>
                        <th className="px-3 py-2">路径</th>
                        <th className="px-3 py-2">响应模型</th>
                        <th className="px-3 py-2">处理符号</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-[var(--fc-border)]">
                      {filteredApiRoutes.map((route) => (
                        <tr
                          key={`${route.method}:${route.path}`}
                          data-testid={`api-row-${route.path}`}
                          onClick={() =>
                            setSpotlight({
                              title: `只读 API · ${route.method} ${route.path}`,
                              file: route.file,
                              symbol: route.handler_symbol,
                              startLine: route.start_line,
                              endLine: route.end_line,
                              fallbackCode: buildApiFallback(route),
                              moduleJumpPath: route.file,
                            })
                          }
                          className="cursor-pointer transition-colors hover:bg-[var(--fc-accent-bg)]/35"
                        >
                          <td className="px-3 py-2">
                            <span className="fc-pill fc-pill-emerald fc-mono text-[10px]">
                              {route.method}
                            </span>
                          </td>
                          <td className="fc-mono px-3 py-2 font-semibold text-[var(--fc-text)]">
                            {route.path}
                          </td>
                          <td className="fc-mono px-3 py-2 text-[var(--fc-blue)]">
                            {route.response_model}
                          </td>
                          <td className="fc-mono px-3 py-2 text-[var(--fc-text-secondary)]">
                            {route.handler_symbol}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ) : null}
          </div>

          {/* Inline Live Shiki CodeSpotlight Drawer */}
          {spotlight ? (
            <aside
              className="space-y-2.5 xl:col-span-5"
              data-testid="policy-spotlight-drawer"
            >
              <div className="flex items-center justify-between gap-2">
                <div className="flex min-w-0 items-center gap-1.5 text-[12px] font-semibold text-[var(--fc-text)]">
                  <FileCode2 className="h-4 w-4 shrink-0 text-[var(--fc-accent)]" />
                  <span className="truncate">{spotlight.title}</span>
                </div>
                <div className="flex shrink-0 items-center gap-1.5">
                  {spotlight.moduleJumpPath ? (
                    <button
                      type="button"
                      onClick={() =>
                        onJumpToModule(
                          spotlight.moduleJumpPath!,
                          spotlight.symbol,
                        )
                      }
                      className="fc-btn px-2 py-1 text-[11px]"
                    >
                      <Layers className="h-3 w-3 text-[var(--fc-accent)]" />
                      <span>查看模块</span>
                    </button>
                  ) : null}
                  <button
                    type="button"
                    onClick={() => setSpotlight(null)}
                    aria-label="关闭源码预览"
                    className="fc-btn p-1"
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>

              <CodeSpotlight
                file={spotlight.file}
                symbol={spotlight.symbol}
                language="python"
                code={liveSnippet?.snippet ?? spotlight.fallbackCode}
                snippetStartLine={
                  liveSnippet?.snippet_start_line ??
                  spotlight.snippetStartLine ??
                  spotlight.startLine
                }
                highlightStartLine={spotlight.startLine}
                highlightEndLine={spotlight.endLine}
                truncated={liveSnippet?.truncated ?? spotlight.truncated ?? false}
                theme={theme}
                explorerMeta={explorerMeta}
                compact
              />
            </aside>
          ) : null}
        </div>
      </section>
    </div>
  );
}
