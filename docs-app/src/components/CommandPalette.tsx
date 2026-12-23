import {
  Activity,
  ArrowRight,
  Code2,
  Compass,
  CornerDownLeft,
  FileText,
  GitBranch,
  Layers,
  Route,
  Search,
  ShieldCheck,
  Sliders,
  Terminal,
  X,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import type { ExplorerData } from "../types/explorer";
import type {
  ArchitectureZoom,
  ExplorerUrlState,
  PolicyLabRefTab,
  PolicySimulatorId,
} from "../utils/urlState";

export type CommandItemCategory =
  | "domain"
  | "module"
  | "symbol"
  | "tour"
  | "step"
  | "deep_dive"
  | "config"
  | "model"
  | "cli"
  | "api"
  | "trace";

export interface CommandPaletteNavigation {
  urlPatch: Partial<ExplorerUrlState>;
  focusSymbol?: string;
  labSearchQuery?: string;
}

export interface CommandIndexItem {
  id: string;
  category: CommandItemCategory;
  title: string;
  subtitle: string;
  badge: string;
  searchText: string;
  navigation: CommandPaletteNavigation;
}

export interface CommandPaletteProps {
  open: boolean;
  data: ExplorerData;
  onClose: () => void;
  onSelect: (nav: CommandPaletteNavigation) => void;
}

type CategoryFilter =
  | "all"
  | "code"
  | "tours"
  | "contracts"
  | "traces";

const CATEGORY_META: Record<
  CommandItemCategory,
  { label: string; pillClass: string; icon: typeof Layers; group: CategoryFilter }
> = {
  domain: {
    label: "架构领域",
    pillClass: "fc-pill-accent",
    icon: Compass,
    group: "code",
  },
  module: {
    label: "源码模块",
    pillClass: "fc-pill-blue",
    icon: Layers,
    group: "code",
  },
  symbol: {
    label: "AST 符号",
    pillClass: "fc-pill-violet",
    icon: Code2,
    group: "code",
  },
  tour: {
    label: "实现链路",
    pillClass: "fc-pill-emerald",
    icon: Route,
    group: "tours",
  },
  step: {
    label: "宏观步骤",
    pillClass: "fc-pill-emerald",
    icon: Route,
    group: "tours",
  },
  deep_dive: {
    label: "细节分支",
    pillClass: "fc-pill-violet",
    icon: GitBranch,
    group: "tours",
  },
  config: {
    label: "配置项",
    pillClass: "fc-pill-amber",
    icon: Sliders,
    group: "contracts",
  },
  model: {
    label: "模型/枚举",
    pillClass: "fc-pill-blue",
    icon: FileText,
    group: "contracts",
  },
  cli: {
    label: "CLI 命令",
    pillClass: "fc-pill-accent",
    icon: Terminal,
    group: "contracts",
  },
  api: {
    label: "只读 API",
    pillClass: "fc-pill-emerald",
    icon: ShieldCheck,
    group: "contracts",
  },
  trace: {
    label: "实录轨迹",
    pillClass: "fc-pill-amber",
    icon: Activity,
    group: "traces",
  },
};

export function buildCommandIndex(data: ExplorerData): CommandIndexItem[] {
  const items: CommandIndexItem[] = [];

  // 1. Architecture domains
  for (const dom of data.domains) {
    items.push({
      id: `domain:${dom.id}`,
      category: "domain",
      title: `${dom.order}. ${dom.name_zh}`,
      subtitle: `${dom.subtitle_zh} · ${dom.module_count} 模块`,
      badge: dom.id,
      searchText: `${dom.id} ${dom.name_zh} ${dom.subtitle_zh} ${dom.description_zh}`.toLowerCase(),
      navigation: {
        urlPatch: {
          view: "architecture",
          zoom: "panorama" as ArchitectureZoom,
          module: "",
        },
      },
    });
  }

  // 2. Modules & 3. AST Symbols
  for (const mod of data.modules) {
    items.push({
      id: `module:${mod.path}`,
      category: "module",
      title: mod.path,
      subtitle: mod.title_zh,
      badge: `${mod.loc} LOC`,
      searchText: `${mod.path} ${mod.title_zh} ${mod.summary_zh} ${mod.domain}`.toLowerCase(),
      navigation: {
        urlPatch: {
          view: "architecture",
          zoom: "graph" as ArchitectureZoom,
          module: mod.path,
        },
      },
    });

    for (const sym of mod.symbols) {
      items.push({
        id: `symbol:${mod.path}:${sym.qualified_name}:${sym.start_line}`,
        category: "symbol",
        title: sym.qualified_name,
        subtitle: `${mod.path}:L${sym.start_line} · ${sym.signature}`,
        badge: sym.kind,
        searchText: `${sym.qualified_name} ${sym.name} ${sym.kind} ${sym.signature} ${mod.path}`.toLowerCase(),
        navigation: {
          urlPatch: {
            view: "architecture",
            zoom: "graph" as ArchitectureZoom,
            module: mod.path,
          },
          focusSymbol: sym.qualified_name,
        },
      });
    }
  }

  // 4. Tours, 5. Overview Steps, 6. Deep Dives
  for (const tour of data.tours) {
    items.push({
      id: `tour:${tour.id}`,
      category: "tour",
      title: tour.title,
      subtitle: `${tour.subtitle} · ${tour.steps.length} 步`,
      badge: tour.id,
      searchText: `${tour.id} ${tour.title} ${tour.subtitle} ${tour.category} ${tour.entry_trigger}`.toLowerCase(),
      navigation: {
        urlPatch: {
          view: "tours",
          tour: tour.id,
          step: tour.steps[0]?.id ?? "",
          detail: "",
        },
      },
    });

    for (const step of tour.steps) {
      items.push({
        id: `step:${tour.id}:${step.id}`,
        category: "step",
        title: step.title,
        subtitle: `${tour.title} · ${step.summary}`,
        badge: step.id,
        searchText: `${step.id} ${step.title} ${step.summary} ${step.why} ${tour.title} ${step.boundary_tags.join(" ")}`.toLowerCase(),
        navigation: {
          urlPatch: {
            view: "tours",
            tour: tour.id,
            step: step.id,
            detail: "",
          },
        },
      });

      for (const dd of step.deep_dives) {
        items.push({
          id: `deep_dive:${tour.id}:${step.id}:${dd.id}`,
          category: "deep_dive",
          title: dd.title,
          subtitle: `${tour.title} → ${step.title}`,
          badge: dd.id,
          searchText: `${dd.id} ${dd.title} ${dd.explanation} ${step.title} ${tour.title}`.toLowerCase(),
          navigation: {
            urlPatch: {
              view: "tours",
              tour: tour.id,
              step: step.id,
              detail: dd.id,
            },
          },
        });
      }
    }
  }

  // 7. Config keys & env overrides
  for (const schema of data.configs.schemas) {
    for (const field of schema.fields) {
      items.push({
        id: `config:${schema.name}.${field.name}`,
        category: "config",
        title: `${schema.name}.${field.name}`,
        subtitle: `${field.type}${field.env_var ? ` · ${field.env_var}` : ""} · ${field.description || schema.file}`,
        badge: field.env_var ?? schema.name,
        searchText: `${schema.name} ${field.name} ${field.type} ${field.env_var ?? ""} ${field.description}`.toLowerCase(),
        navigation: {
          urlPatch: {
            view: "contracts",
            lab: "configs" as PolicyLabRefTab,
          },
          labSearchQuery: field.name,
        },
      });
    }
  }

  // 8. Domain Models & Enums
  const seenModels = new Set<string>();
  for (const item of [...data.models, ...data.configs.enums]) {
    if (seenModels.has(item.name)) continue;
    seenModels.add(item.name);
    const valuesText =
      item.kind === "enum"
        ? item.values.join(", ")
        : item.fields.map((f) => f.name).join(", ");
    items.push({
      id: `model:${item.name}`,
      category: "model",
      title: item.name,
      subtitle:
        item.kind === "enum"
          ? `Enum: ${valuesText}`
          : `${item.file} · ${item.fields.length} 字段`,
      badge: item.kind,
      searchText: `${item.name} ${item.kind} ${item.docstring} ${valuesText}`.toLowerCase(),
      navigation: {
        urlPatch: {
          view: "contracts",
          lab: "models" as PolicyLabRefTab,
        },
        labSearchQuery: item.name,
      },
    });
  }

  // 9. CLI Commands
  for (const cmd of data.cli_commands) {
    items.push({
      id: `cli:${cmd.command}`,
      category: "cli",
      title: cmd.command,
      subtitle: cmd.help || cmd.symbol,
      badge: cmd.group,
      searchText: `${cmd.command} ${cmd.group} ${cmd.help} ${cmd.symbol}`.toLowerCase(),
      navigation: {
        urlPatch: {
          view: "contracts",
          lab: "cli" as PolicyLabRefTab,
        },
        labSearchQuery: cmd.command,
      },
    });
  }

  // 10. Read-Only API Routes
  for (const route of data.api_routes) {
    items.push({
      id: `api:${route.path}`,
      category: "api",
      title: `${route.method} ${route.path}`,
      subtitle: `${route.response_model} · ${route.handler_symbol}`,
      badge: "GET Read-Only",
      searchText: `${route.method} ${route.path} ${route.response_model} ${route.handler_symbol} ${route.summary}`.toLowerCase(),
      navigation: {
        urlPatch: {
          view: "contracts",
          lab: "api" as PolicyLabRefTab,
        },
        labSearchQuery: route.path,
      },
    });
  }

  // 11. Golden Traces
  for (const trace of data.traces) {
    items.push({
      id: `trace:${trace.id}`,
      category: "trace",
      title: trace.title_zh,
      subtitle: `${trace.subtitle_zh} · ${trace.events.length} WAL 事件`,
      badge: trace.id,
      searchText: `${trace.id} ${trace.title_zh} ${trace.subtitle_zh} ${trace.scenario_summary_zh}`.toLowerCase(),
      navigation: {
        urlPatch: {
          view: "traces",
          trace: trace.id,
          cursor: trace.events.length > 0 ? trace.events.length - 1 : 0,
        },
      },
    });
  }

  // Quick policy simulator entries
  const policyShortcuts: Array<{
    id: PolicySimulatorId;
    title: string;
    subtitle: string;
  }> = [
    {
      id: "gates",
      title: "推演器：四道门控与路径边界（Four-Gate Simulator）",
      subtitle: "spec_review_required / path_boundary_violation / circuit_breaker / pr_approval",
    },
    {
      id: "poc",
      title: "推演器：PoC 沙箱门控裁决矩阵（Exit Code 0/1/2/124/127）",
      subtitle: "poc_gate_mode / poc_inconclusive_policy / confirmed_by_poc",
    },
    {
      id: "epistemic",
      title: "推演器：认识论隔离与经验周期（Epistemic Firewall Lab）",
      subtitle: "candidate / active / archived -> run_coding vs run_review 0 lessons",
    },
    {
      id: "concurrency",
      title: "推演器：并发路径重叠与合并新鲜度（Merge Queue Simulator）",
      subtitle: "path_overlap_policy defer/allow & merge_freshness_policy trial_merge_verify",
    },
  ];
  for (const sim of policyShortcuts) {
    items.push({
      id: `sim:${sim.id}`,
      category: "config",
      title: sim.title,
      subtitle: sim.subtitle,
      badge: "Policy Lab",
      searchText: `${sim.id} ${sim.title} ${sim.subtitle}`.toLowerCase(),
      navigation: {
        urlPatch: {
          view: "contracts",
          policy: sim.id,
        },
      },
    });
  }

  return items;
}

function isSubsequence(needle: string, haystack: string): boolean {
  let ni = 0;
  for (let hi = 0; hi < haystack.length && ni < needle.length; hi += 1) {
    if (haystack[hi] === needle[ni]) {
      ni += 1;
    }
  }
  return ni === needle.length;
}

function scoreCommandItem(item: CommandIndexItem, rawQuery: string): number {
  const q = rawQuery.trim().toLowerCase();
  if (!q) {
    // Curated landing priority when query is empty
    const priority: Record<CommandItemCategory, number> = {
      tour: 90,
      trace: 85,
      domain: 80,
      deep_dive: 75,
      module: 70,
      config: 60,
      cli: 55,
      api: 50,
      model: 45,
      step: 40,
      symbol: 30,
    };
    return priority[item.category];
  }

  const titleLower = item.title.toLowerCase();
  const badgeLower = item.badge.toLowerCase();
  if (titleLower === q || badgeLower === q) return 1000;
  if (titleLower.startsWith(q)) return 850;
  if (titleLower.includes(q)) return 700;
  if (badgeLower.includes(q)) return 620;
  if (item.searchText.includes(q)) return 520;

  // Multi-token AND match
  const tokens = q.split(/\s+/).filter(Boolean);
  if (tokens.length > 1) {
    const allMatch = tokens.every((tok) => item.searchText.includes(tok));
    if (allMatch) {
      const titleHits = tokens.filter((tok) => titleLower.includes(tok)).length;
      return 420 + titleHits * 40;
    }
  }

  // Fuzzy subsequence fallback on title for concise queries
  if (q.length >= 2 && q.length <= 24 && isSubsequence(q, titleLower)) {
    return 250;
  }

  return 0;
}

export function CommandPalette({
  open,
  data,
  onClose,
  onSelect,
}: CommandPaletteProps) {
  const [query, setQuery] = useState("");
  const [categoryFilter, setCategoryFilter] = useState<CategoryFilter>("all");
  const [activeIndex, setActiveIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);

  const index = useMemo(() => buildCommandIndex(data), [data]);

  const results = useMemo(() => {
    const scored: Array<{ item: CommandIndexItem; score: number }> = [];
    for (const item of index) {
      const meta = CATEGORY_META[item.category];
      if (categoryFilter !== "all" && meta.group !== categoryFilter) {
        continue;
      }
      const score = scoreCommandItem(item, query);
      if (score > 0) {
        scored.push({ item, score });
      }
    }
    scored.sort(
      (a, b) =>
        b.score - a.score || a.item.title.localeCompare(b.item.title),
    );
    return scored.slice(0, 40).map((entry) => entry.item);
  }, [index, categoryFilter, query]);

  useEffect(() => {
    if (open) {
      setQuery("");
      setCategoryFilter("all");
      setActiveIndex(0);
      window.setTimeout(() => inputRef.current?.focus(), 0);
    }
  }, [open]);

  useEffect(() => {
    setActiveIndex(0);
  }, [query, categoryFilter]);

  if (!open) return null;

  const clampedIndex = Math.min(
    activeIndex,
    Math.max(0, results.length - 1),
  );

  const handleKeyDown = (event: React.KeyboardEvent) => {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      if (results.length > 0) {
        setActiveIndex((prev) => (prev + 1) % results.length);
      }
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      if (results.length > 0) {
        setActiveIndex((prev) => (prev - 1 + results.length) % results.length);
      }
    } else if (event.key === "Enter") {
      event.preventDefault();
      const target = results[clampedIndex];
      if (target) {
        onSelect(target.navigation);
        onClose();
      }
    } else if (event.key === "Escape") {
      event.preventDefault();
      onClose();
    }
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="全局命令与符号检索面板"
      data-testid="command-palette-modal"
      className="fixed inset-0 z-50 flex items-start justify-center bg-black/45 px-4 pt-16 backdrop-blur-xs sm:pt-20"
      onClick={onClose}
    >
      <div
        className="fc-panel flex max-h-[78vh] w-full max-w-2xl flex-col overflow-hidden shadow-xl"
        onClick={(e) => e.stopPropagation()}
        onKeyDown={handleKeyDown}
      >
        {/* Search Input Header */}
        <div className="flex items-center gap-2.5 border-b border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-4 py-3">
          <Search className="h-4 w-4 shrink-0 text-[var(--fc-accent)]" />
          <input
            ref={inputRef}
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="模糊搜索模块、AST 符号、实现链路、细节分支、配置键、枚举、CLI 或轨迹..."
            aria-label="全局搜索输入框"
            data-testid="command-palette-input"
            className="w-full border-0 bg-transparent text-[13px] text-[var(--fc-text)] outline-none placeholder:text-[var(--fc-text-muted)]"
          />
          {query ? (
            <button
              type="button"
              onClick={() => setQuery("")}
              aria-label="清空搜索词"
              className="fc-btn px-1.5 py-0.5 text-[11px]"
            >
              清空
            </button>
          ) : null}
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭命令面板"
            className="fc-btn p-1"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>

        {/* Category Filter Strip */}
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--fc-border)] bg-[var(--fc-surface)] px-4 py-2">
          <div className="flex flex-wrap items-center gap-1.5">
            {(
              [
                { id: "all", label: `全部 (${index.length})` },
                { id: "code", label: "领域 / 模块 / 符号" },
                { id: "tours", label: "链路 / 步骤 / 细节分支" },
                { id: "contracts", label: "配置 / 契约 / CLI / API" },
                { id: "traces", label: "Golden Traces" },
              ] as const
            ).map((cat) => (
              <button
                key={cat.id}
                type="button"
                data-testid={`cmdk-filter-${cat.id}`}
                onClick={() => setCategoryFilter(cat.id)}
                className={`fc-pill cursor-pointer text-[10.5px] ${
                  categoryFilter === cat.id
                    ? "fc-pill-accent"
                    : "fc-pill-neutral"
                }`}
              >
                {cat.label}
              </button>
            ))}
          </div>
          <span className="fc-mono text-[10.5px] text-[var(--fc-text-muted)]">
            命中 {results.length} 条
          </span>
        </div>

        {/* Results List */}
        <div
          role="listbox"
          aria-label="搜索结果列表"
          data-testid="command-palette-results"
          className="flex-1 overflow-y-auto p-2"
        >
          {results.length === 0 ? (
            <div className="py-10 text-center text-[12.5px] text-[var(--fc-text-muted)]">
              未找到与 <code className="fc-mono">“{query}”</code> 匹配的架构资产。
            </div>
          ) : (
            <div className="space-y-1">
              {results.map((item, idx) => {
                const meta = CATEGORY_META[item.category];
                const Icon = meta.icon;
                const active = idx === clampedIndex;
                return (
                  <button
                    key={item.id}
                    type="button"
                    role="option"
                    aria-selected={active}
                    data-testid={`cmdk-result-${item.id}`}
                    onMouseEnter={() => setActiveIndex(idx)}
                    onClick={() => {
                      onSelect(item.navigation);
                      onClose();
                    }}
                    className={`flex w-full cursor-pointer items-center justify-between gap-3 rounded-lg border px-3 py-2 text-left transition-colors ${
                      active
                        ? "border-[var(--fc-accent-border)] bg-[var(--fc-accent-bg)]/65"
                        : "border-transparent hover:bg-[var(--fc-surface-muted)]"
                    }`}
                  >
                    <div className="flex min-w-0 items-start gap-2.5">
                      <span
                        className={`fc-pill ${meta.pillClass} mt-0.5 shrink-0 p-1`}
                      >
                        <Icon className="h-3 w-3" />
                      </span>
                      <div className="min-w-0">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="fc-mono truncate text-[12px] font-semibold text-[var(--fc-text)]">
                            {item.title}
                          </span>
                          <span
                            className={`fc-pill ${meta.pillClass} px-1.5 py-0 text-[9.5px]`}
                          >
                            {meta.label}
                          </span>
                        </div>
                        <div className="mt-0.5 truncate text-[11px] text-[var(--fc-text-secondary)]">
                          {item.subtitle}
                        </div>
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-1.5">
                      <span className="fc-mono hidden max-w-[140px] truncate text-[10px] text-[var(--fc-text-muted)] sm:inline">
                        {item.badge}
                      </span>
                      <ArrowRight className="h-3.5 w-3.5 text-[var(--fc-text-muted)]" />
                    </div>
                  </button>
                );
              })}
            </div>
          )}
        </div>

        {/* Footer keyboard hints */}
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--fc-border)] bg-[var(--fc-surface-recessed)] px-4 py-2 text-[11px] text-[var(--fc-text-muted)]">
          <div className="flex items-center gap-3">
            <span className="inline-flex items-center gap-1">
              <kbd className="fc-mono rounded border border-[var(--fc-border)] bg-[var(--fc-surface)] px-1">
                ↑↓
              </kbd>
              选择
            </span>
            <span className="inline-flex items-center gap-1">
              <kbd className="fc-mono inline-flex items-center rounded border border-[var(--fc-border)] bg-[var(--fc-surface)] px-1">
                <CornerDownLeft className="h-2.5 w-2.5" />
              </kbd>
              直达定位
            </span>
            <span className="inline-flex items-center gap-1">
              <kbd className="fc-mono rounded border border-[var(--fc-border)] bg-[var(--fc-surface)] px-1">
                Esc
              </kbd>
              关闭
            </span>
          </div>
          <span>索引覆盖 {index.length} 项仓内实时架构资产</span>
        </div>
      </div>
    </div>
  );
}
