/**
 * Shared semantic palette helpers for ForgeCruise's 5 architectural domains
 * and causal graph edge semantics.
 */

export interface DomainVisualStyle {
  pillClass: string;
  accentColor: string;
  bgTint: string;
  borderTint: string;
  shortLabel: string;
}

export const DOMAIN_STYLES: Record<string, DomainVisualStyle> = {
  "domain-surface": {
    pillClass: "fc-pill-blue",
    accentColor: "var(--fc-blue)",
    bgTint: "var(--fc-blue-bg)",
    borderTint: "var(--fc-blue-border)",
    shortLabel: "写入口与契约",
  },
  "domain-control-plane": {
    pillClass: "fc-pill-accent",
    accentColor: "var(--fc-accent)",
    bgTint: "var(--fc-accent-bg)",
    borderTint: "var(--fc-accent-border)",
    shortLabel: "编排与持久化",
  },
  "domain-sandbox-adapters": {
    pillClass: "fc-pill-amber",
    accentColor: "var(--fc-amber)",
    bgTint: "var(--fc-amber-bg)",
    borderTint: "var(--fc-amber-border)",
    shortLabel: "沙箱与适配层",
  },
  "domain-review-isolation": {
    pillClass: "fc-pill-rose",
    accentColor: "var(--fc-rose)",
    bgTint: "var(--fc-rose-bg)",
    borderTint: "var(--fc-rose-border)",
    shortLabel: "审查与隔离墙",
  },
  "domain-observability-harness": {
    pillClass: "fc-pill-emerald",
    accentColor: "var(--fc-emerald)",
    bgTint: "var(--fc-emerald-bg)",
    borderTint: "var(--fc-emerald-border)",
    shortLabel: "只读观测与 Harness",
  },
};

const FALLBACK_DOMAIN_STYLE: DomainVisualStyle = {
  pillClass: "fc-pill-neutral",
  accentColor: "var(--fc-accent)",
  bgTint: "var(--fc-accent-bg)",
  borderTint: "var(--fc-accent-border)",
  shortLabel: "领域模块",
};

export function getDomainStyle(domainId: string): DomainVisualStyle {
  return DOMAIN_STYLES[domainId] ?? FALLBACK_DOMAIN_STYLE;
}

export interface EdgeSemanticStyle {
  color: string;
  strokeDasharray?: string;
  labelZh: string;
}

export const EDGE_SEMANTICS: Record<string, EdgeSemanticStyle> = {
  control: {
    color: "var(--fc-accent)",
    labelZh: "控制流",
  },
  data: {
    color: "var(--fc-emerald)",
    labelZh: "数据/工件流",
  },
  guard: {
    color: "var(--fc-amber)",
    strokeDasharray: "6 3",
    labelZh: "门控/守卫校验",
  },
  blocked: {
    color: "var(--fc-rose)",
    strokeDasharray: "4 4",
    labelZh: "隔离阻断",
  },
  async: {
    color: "var(--fc-blue)",
    strokeDasharray: "2 4",
    labelZh: "异步唤醒/SSE",
  },
  flow: {
    color: "var(--fc-accent)",
    labelZh: "主链路",
  },
};

export function getEdgeSemantic(kind: string): EdgeSemanticStyle {
  return EDGE_SEMANTICS[kind.toLowerCase()] ?? EDGE_SEMANTICS.flow;
}

export function basenameOf(filePath: string): string {
  const parts = filePath.split("/");
  return parts[parts.length - 1] ?? filePath;
}
