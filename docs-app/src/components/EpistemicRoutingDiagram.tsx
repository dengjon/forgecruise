import { Lock } from "lucide-react";
import type {
  EpistemicSimulationResult,
  SampleLessonItem,
} from "../utils/policySimulators";

export interface EpistemicRoutingDiagramProps {
  lessons: SampleLessonItem[];
  result: EpistemicSimulationResult;
}

export function EpistemicRoutingDiagram({
  lessons,
  result,
}: EpistemicRoutingDiagramProps) {
  const totalCount = lessons.length;
  const activeCount = lessons.filter((l) => l.status === "active").length;
  const candidateCount = lessons.filter((l) => l.status === "candidate").length;
  const archivedCount = lessons.filter((l) => l.status === "archived").length;
  const injectedIds = result.codingInjectedLessons.map((l) => l.id);
  const hasCodingFlow = injectedIds.length > 0;
  const injectedLabel =
    injectedIds.length > 0 ? `[${injectedIds.join(", ")}]` : "[] (0)";

  return (
    <div
      className="fc-panel-recessed space-y-2.5 p-3.5"
      data-testid="epistemic-routing-diagram"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 text-[12px] font-semibold text-[var(--fc-text)]">
          <Lock className="h-3.5 w-3.5 text-[var(--fc-emerald)]" />
          <span>认识论防火墙实时路由图（Epistemic Firewall Routing）</span>
        </div>
        <div className="flex flex-wrap items-center gap-1.5 text-[10.5px]">
          <span
            data-testid="epistemic-routing-active-count"
            className="fc-pill fc-pill-accent fc-mono font-semibold"
          >
            active: {activeCount} / {totalCount}
          </span>
          <span className="fc-pill fc-pill-emerald fc-mono">
            Review: [] (0)
          </span>
        </div>
      </div>

      {/* Left-to-Right Interactive SVG Firewall Routing Diagram */}
      <div className="overflow-x-auto rounded-lg border border-[var(--fc-border)] bg-[var(--fc-surface)] p-2">
        <svg
          viewBox="0 0 780 212"
          className="h-auto w-full min-w-[600px]"
          role="img"
          aria-label={`认识论隔离路由图：active ${activeCount}/${totalCount}，run_coding 注入 ${injectedIds.length} 条，run_review 物理隔离恒为 0 条`}
        >
          <defs>
            <marker
              id="fc-epi-arrow-accent"
              viewBox="0 0 10 10"
              refX="8"
              refY="5"
              markerWidth="6"
              markerHeight="6"
              orient="auto"
            >
              <path d="M 0 1 L 9 5 L 0 9 z" fill="var(--fc-accent)" />
            </marker>
            <marker
              id="fc-epi-arrow-muted"
              viewBox="0 0 10 10"
              refX="8"
              refY="5"
              markerWidth="6"
              markerHeight="6"
              orient="auto"
            >
              <path d="M 0 1 L 9 5 L 0 9 z" fill="var(--fc-border-strong)" />
            </marker>
          </defs>

          {/* Left Node: specs/lessons/*.yaml */}
          <g>
            <rect
              x="12"
              y="56"
              width="162"
              height="96"
              rx="10"
              fill="var(--fc-surface-recessed)"
              stroke="var(--fc-border-strong)"
              strokeWidth="1.5"
            />
            <text
              x="93"
              y="82"
              textAnchor="middle"
              fontSize="12"
              fontWeight="700"
              fill="var(--fc-text)"
              className="fc-mono"
            >
              specs/lessons/*.yaml
            </text>
            <text
              x="93"
              y="102"
              textAnchor="middle"
              fontSize="11"
              fill="var(--fc-text-secondary)"
            >
              Git 持久化工件库 ({totalCount} 条)
            </text>
            <text
              x="93"
              y="124"
              textAnchor="middle"
              fontSize="10.5"
              fill="var(--fc-emerald)"
              className="fc-mono"
            >
              active:{activeCount} · cand:{candidateCount}
            </text>
            <text
              x="93"
              y="140"
              textAnchor="middle"
              fontSize="10.5"
              fill="var(--fc-text-muted)"
              className="fc-mono"
            >
              archived:{archivedCount}
            </text>
          </g>

          {/* Connector: Lessons -> LessonInjector */}
          <path
            d="M 174 104 L 222 104"
            fill="none"
            stroke={
              activeCount > 0 ? "var(--fc-accent)" : "var(--fc-border-strong)"
            }
            strokeWidth={activeCount > 0 ? 2.4 : 1.6}
            className={activeCount > 0 ? "fc-flow-animated" : undefined}
            markerEnd={
              activeCount > 0
                ? "url(#fc-epi-arrow-accent)"
                : "url(#fc-epi-arrow-muted)"
            }
          />

          {/* Center Node: LessonInjector */}
          <g>
            <rect
              x="226"
              y="56"
              width="164"
              height="96"
              rx="10"
              fill="var(--fc-accent-bg)"
              stroke="var(--fc-accent)"
              strokeWidth="1.8"
            />
            <text
              x="308"
              y="81"
              textAnchor="middle"
              fontSize="12.5"
              fontWeight="700"
              fill="var(--fc-accent)"
              className="fc-mono"
            >
              LessonInjector
            </text>
            <text
              x="308"
              y="101"
              textAnchor="middle"
              fontSize="10.5"
              fill="var(--fc-text-secondary)"
            >
              仅筛选 active + 路径命中
            </text>
            <rect
              x="248"
              y="112"
              width="120"
              height="26"
              rx="13"
              fill="var(--fc-surface)"
              stroke="var(--fc-accent-border)"
            />
            <text
              x="308"
              y="129"
              textAnchor="middle"
              fontSize="11"
              fontWeight="700"
              fill="var(--fc-accent)"
              className="fc-mono"
            >
              active: {activeCount} / {totalCount}
            </text>
          </g>

          {/* Upper Path: LessonInjector -> run_coding(req, lessons) */}
          <path
            d="M 390 86 C 448 86, 456 50, 540 50"
            fill="none"
            stroke={
              hasCodingFlow ? "var(--fc-accent)" : "var(--fc-border-strong)"
            }
            strokeWidth={hasCodingFlow ? 2.8 : 1.6}
            strokeDasharray={hasCodingFlow ? undefined : "5 5"}
            className={hasCodingFlow ? "fc-flow-animated" : undefined}
            markerEnd={
              hasCodingFlow
                ? "url(#fc-epi-arrow-accent)"
                : "url(#fc-epi-arrow-muted)"
            }
          />
          <rect
            x="418"
            y="24"
            width="116"
            height="20"
            rx="10"
            fill={
              hasCodingFlow
                ? "var(--fc-accent-bg)"
                : "var(--fc-surface-recessed)"
            }
            stroke={
              hasCodingFlow ? "var(--fc-accent-border)" : "var(--fc-border)"
            }
          />
          <text
            x="476"
            y="38"
            textAnchor="middle"
            fontSize="10"
            fontWeight="600"
            fill={
              hasCodingFlow ? "var(--fc-accent)" : "var(--fc-text-muted)"
            }
            className="fc-mono"
          >
            {injectedLabel}
          </text>

          {/* Upper Destination Node: run_coding(req, lessons) */}
          <g data-testid="epistemic-route-coding">
            <rect
              x="546"
              y="16"
              width="220"
              height="74"
              rx="10"
              fill={
                hasCodingFlow
                  ? "var(--fc-accent-bg)"
                  : "var(--fc-surface-recessed)"
              }
              stroke={
                hasCodingFlow ? "var(--fc-accent)" : "var(--fc-border-strong)"
              }
              strokeWidth="1.8"
            />
            <text
              x="656"
              y="40"
              textAnchor="middle"
              fontSize="12"
              fontWeight="700"
              fill="var(--fc-text)"
              className="fc-mono"
            >
              run_coding(req, lessons)
            </text>
            <text
              x="656"
              y="59"
              textAnchor="middle"
              fontSize="10.5"
              fill="var(--fc-text-secondary)"
            >
              编码 & Auto-Fix 单向注入通道
            </text>
            <text
              x="656"
              y="77"
              textAnchor="middle"
              fontSize="10.5"
              fontWeight="700"
              fill={
                hasCodingFlow ? "var(--fc-accent)" : "var(--fc-text-muted)"
              }
              className="fc-mono"
            >
              已注入 {injectedIds.length} 条 · {injectedLabel}
            </text>
          </g>

          {/* Lower Blocked Path: Red dashed line stopped dead at Green Physical Firewall */}
          <path
            d="M 390 124 C 424 124, 434 158, 466 158"
            fill="none"
            stroke="var(--fc-rose)"
            strokeWidth="2.2"
            strokeDasharray="5 4"
          />

          {/* Green Physical Firewall Wall */}
          <g data-testid="epistemic-firewall-barrier">
            <line
              x1="472"
              y1="112"
              x2="472"
              y2="198"
              stroke="var(--fc-emerald)"
              strokeWidth="3.5"
              strokeDasharray="6 3"
            />
            <rect
              x="402"
              y="166"
              width="138"
              height="34"
              rx="8"
              fill="var(--fc-emerald-bg)"
              stroke="var(--fc-emerald)"
              strokeWidth="1.6"
            />
            <text
              x="471"
              y="181"
              textAnchor="middle"
              fontSize="10"
              fontWeight="700"
              fill="var(--fc-emerald)"
            >
              ✕ 物理隔离墙
            </text>
            <text
              x="471"
              y="194"
              textAnchor="middle"
              fontSize="9.5"
              fill="var(--fc-emerald)"
              className="fc-mono"
            >
              签名零参数 · 阻断透传
            </text>
          </g>

          {/* Lower Destination Node: run_review(req) */}
          <g data-testid="epistemic-route-review">
            <rect
              x="546"
              y="120"
              width="220"
              height="74"
              rx="10"
              fill="var(--fc-emerald-bg)"
              stroke="var(--fc-emerald)"
              strokeWidth="1.8"
            />
            <text
              x="656"
              y="144"
              textAnchor="middle"
              fontSize="12"
              fontWeight="700"
              fill="var(--fc-emerald)"
              className="fc-mono"
            >
              run_review(req)
            </text>
            <text
              x="656"
              y="163"
              textAnchor="middle"
              fontSize="10.5"
              fill="var(--fc-text-secondary)"
            >
              独立审查与 Skeptic / PoC 通道
            </text>
            <text
              x="656"
              y="181"
              textAnchor="middle"
              fontSize="10.5"
              fontWeight="700"
              fill="var(--fc-emerald)"
              className="fc-mono"
            >
              lessons_injected: [] (恒为 0)
            </text>
          </g>
        </svg>
      </div>
    </div>
  );
}
