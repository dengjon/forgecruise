/**
 * Deterministic, pure TypeScript simulators mirroring ForgeCruise's Python control plane:
 * 1. Four-Gate & Path Boundary evaluation (`forgecruise/workspace.py`, `forgecruise/engine.py`)
 * 2. PoC Sandbox Gate Verdict Matrix (`forgecruise/review.py`)
 * 3. Epistemic Isolation & Lesson Lifecycle (`forgecruise/harness/lessons.py`, `forgecruise/ports.py`)
 * 4. Concurrency Overlap & Merge Freshness (`forgecruise/workspace.py`, `forgecruise/engine.py`)
 */

// ---------------------------------------------------------------------------
// Path Normalization & Glob Matching (mirrors forgecruise/workspace.py)
// ---------------------------------------------------------------------------

export function normalizeRepoRelPath(raw: string): string {
  let cleaned = raw.trim().replace(/\\/g, "/");
  while (cleaned.startsWith("./")) {
    cleaned = cleaned.slice(2);
  }
  return cleaned.replace(/^\/+/, "");
}

function escapeRegexChar(ch: string): string {
  return /[.*+?^${}()|[\]\\]/.test(ch) ? `\\${ch}` : ch;
}

function globToRegex(pattern: string): RegExp {
  let i = 0;
  let out = "^";
  while (i < pattern.length) {
    const ch = pattern[i];
    if (ch === "*") {
      if (pattern[i + 1] === "*") {
        if (pattern[i + 2] === "/") {
          out += "(?:.*/)?";
          i += 3;
          continue;
        }
        out += ".*";
        i += 2;
        continue;
      }
      out += "[^/]*";
      i += 1;
      continue;
    }
    if (ch === "?") {
      out += "[^/]";
      i += 1;
      continue;
    }
    out += escapeRegexChar(ch);
    i += 1;
  }
  out += "$";
  return new RegExp(out);
}

export function matchRepoPathRule(relPath: string, rule: string): boolean {
  const normPath = normalizeRepoRelPath(relPath);
  const normRule = normalizeRepoRelPath(rule);
  if (!normPath || !normRule) return false;

  if (normRule.endsWith("/")) {
    return normPath.startsWith(normRule);
  }
  if (normRule.includes("*") || normRule.includes("?")) {
    return globToRegex(normRule).test(normPath);
  }
  return normPath === normRule || normPath.startsWith(`${normRule}/`);
}

function segmentGlobsIntersect(patA: string, patB: string): boolean {
  const lenA = patA.length;
  const lenB = patB.length;
  const memo = new Map<string, boolean>();

  const dp = (i: number, j: number): boolean => {
    const key = `${i}:${j}`;
    const cached = memo.get(key);
    if (cached !== undefined) return cached;

    let res = false;
    if (i === lenA && j === lenB) {
      res = true;
    } else if (i < lenA && patA[i] === "*") {
      res = dp(i + 1, j) || (j < lenB && dp(i, j + 1));
    } else if (j < lenB && patB[j] === "*") {
      res = dp(i, j + 1) || (i < lenA && dp(i + 1, j));
    } else if (i < lenA && j < lenB) {
      if (patA[i] === "?" || patB[j] === "?" || patA[i] === patB[j]) {
        res = dp(i + 1, j + 1);
      }
    }
    memo.set(key, res);
    return res;
  };

  return dp(0, 0);
}

function segmentsMayOverlap(segsA: string[], segsB: string[]): boolean {
  const lenA = segsA.length;
  const lenB = segsB.length;
  const memo = new Map<string, boolean>();

  const dp = (i: number, j: number): boolean => {
    const key = `${i}:${j}`;
    const cached = memo.get(key);
    if (cached !== undefined) return cached;

    let res = false;
    if (i === lenA && j === lenB) {
      res = true;
    } else if (i < lenA && segsA[i] === "**") {
      res = dp(i + 1, j) || (j < lenB && dp(i, j + 1));
    } else if (j < lenB && segsB[j] === "**") {
      res = dp(i, j + 1) || (i < lenA && dp(i + 1, j));
    } else if (i < lenA && j < lenB) {
      if (segmentGlobsIntersect(segsA[i], segsB[j])) {
        res = dp(i + 1, j + 1);
      }
    }
    memo.set(key, res);
    return res;
  };

  return dp(0, 0);
}

function ruleToSegments(normRule: string, otherNorm: string): string[] | null {
  if (normRule.endsWith("/")) {
    const parts = normRule.replace(/\/+$/, "").split("/").filter(Boolean);
    if (parts.length === 0) return null;
    if (parts.some((seg) => seg.includes("**") && seg !== "**")) return null;
    return [...parts, "*", "**"];
  }
  const hasGlob = normRule.includes("*") || normRule.includes("?");
  const parts = normRule.split("/").filter(Boolean);
  if (parts.length === 0) return null;
  if (!hasGlob) {
    const last = parts[parts.length - 1];
    const looksLikeFile = last.slice(1).includes(".");
    if (looksLikeFile && !otherNorm.startsWith(`${normRule}/`)) {
      return parts;
    }
    return [...parts, "**"];
  }
  if (parts.some((seg) => seg.includes("**") && seg !== "**")) return null;
  return parts;
}

function staticPrefixSegments(normRule: string): string[] {
  const prefix: string[] = [];
  for (const seg of normRule.replace(/\/+$/, "").split("/")) {
    if (!seg || seg.includes("*") || seg.includes("?")) break;
    prefix.push(seg);
  }
  return prefix;
}

function pathRulesMayOverlap(ruleA: string, ruleB: string): boolean {
  const normA = normalizeRepoRelPath(ruleA);
  const normB = normalizeRepoRelPath(ruleB);
  if (!normA || !normB) return false;

  const hasGlobA = normA.includes("*") || normA.includes("?");
  const hasGlobB = normB.includes("*") || normB.includes("?");
  if (!hasGlobA && !hasGlobB) {
    const baseA = normA.replace(/\/+$/, "");
    const baseB = normB.replace(/\/+$/, "");
    if (!baseA || !baseB) return false;
    return (
      baseA === baseB ||
      baseA.startsWith(`${baseB}/`) ||
      baseB.startsWith(`${baseA}/`)
    );
  }

  const segsA = ruleToSegments(normA, normB);
  const segsB = ruleToSegments(normB, normA);
  if (segsA && segsB) {
    return segmentsMayOverlap(segsA, segsB);
  }

  const prefixA = staticPrefixSegments(normA);
  const prefixB = staticPrefixSegments(normB);
  const minLen = Math.min(prefixA.length, prefixB.length);
  for (let i = 0; i < minLen; i += 1) {
    if (prefixA[i] !== prefixB[i]) return false;
  }
  return true;
}

export function pathsMayOverlap(pathsA: string[], pathsB: string[]): boolean {
  const normA = pathsA.map(normalizeRepoRelPath).filter(Boolean);
  const normB = pathsB.map(normalizeRepoRelPath).filter(Boolean);
  if (normA.length === 0 || normB.length === 0) return false;
  for (const a of normA) {
    for (const b of normB) {
      if (pathRulesMayOverlap(a, b)) return true;
    }
  }
  return false;
}

// ---------------------------------------------------------------------------
// Simulator 1: Four-Gate & Path Boundary Simulator
// ---------------------------------------------------------------------------

export type SpecKindInput = "fix" | "feat" | "refactor" | "perf";

export interface FourGateInput {
  specId: string;
  kind: SpecKindInput;
  specReviewOverride: boolean | null;
  specApproved: boolean;
  targetBranch: string;
  protectedBranches: string[];
  protectedPaths: string[];
  allowedPaths: string[];
  authorizedProtectedPaths: string[];
  touchedFiles: string[];
  autofixExhausted: boolean;
  prApproved: boolean;
}

export type GateStageStatus = "passed" | "blocked" | "skipped";

export interface GateStageResult {
  gateId:
    | "spec_review_required"
    | "path_boundary_violation"
    | "circuit_breaker_tripped"
    | "awaiting_pr_approval";
  titleZh: string;
  status: GateStageStatus;
  detailZh: string;
  suggestedCli: string | null;
}

export interface FourGateSimulationResult {
  passedAllGates: boolean;
  activeGate: GateStageResult["gateId"] | null;
  overallVerdictZh: string;
  suggestedCli: string | null;
  unauthorizedProtected: string[];
  outsideAllowed: string[];
  targetBranchProtected: boolean;
  specReviewRequired: boolean;
  stages: GateStageResult[];
}

function fnmatchcaseToRegex(pattern: string): RegExp {
  // Mirrors Python fnmatch.translate(pattern) semantics (* matches across '/')
  let i = 0;
  let out = "^";
  while (i < pattern.length) {
    const ch = pattern[i];
    if (ch === "*") {
      out += ".*";
      i += 1;
      continue;
    }
    if (ch === "?") {
      out += ".";
      i += 1;
      continue;
    }
    if (ch === "[") {
      let j = i + 1;
      if (j < pattern.length && pattern[j] === "!") j += 1;
      if (j < pattern.length && pattern[j] === "]") j += 1;
      while (j < pattern.length && pattern[j] !== "]") j += 1;
      if (j >= pattern.length) {
        out += "\\[";
        i += 1;
      } else {
        let stuff = pattern.slice(i + 1, j).replace(/\\/g, "\\\\");
        if (stuff.startsWith("!")) {
          stuff = `^${stuff.slice(1)}`;
        } else if (stuff.startsWith("^")) {
          stuff = `\\${stuff}`;
        }
        out += `[${stuff}]`;
        i = j + 1;
      }
      continue;
    }
    out += escapeRegexChar(ch);
    i += 1;
  }
  out += "$";
  return new RegExp(out);
}

export function isBranchProtected(
  branch: string,
  protectedPatterns: string[],
): boolean {
  const trimmed = branch.trim();
  if (!trimmed) return false;
  return protectedPatterns.some((pattern) => {
    const clean = pattern.trim();
    if (!clean) return false;
    return fnmatchcaseToRegex(clean).test(trimmed);
  });
}

export function simulateFourGatesAndPaths(
  input: FourGateInput,
): FourGateSimulationResult {
  const specId = input.specId.trim() || "SPEC-001";
  const specReviewRequired =
    input.specReviewOverride !== null
      ? input.specReviewOverride
      : input.kind === "feat";

  const dedupedFiles = Array.from(
    new Set(
      input.touchedFiles
        .map(normalizeRepoRelPath)
        .filter((item) => item.length > 0),
    ),
  ).sort();

  const unauthorizedProtected: string[] = [];
  const outsideAllowed: string[] = [];

  for (const relFile of dedupedFiles) {
    const isProtected = input.protectedPaths.some((rule) =>
      matchRepoPathRule(relFile, rule),
    );
    const isAuthorized = input.authorizedProtectedPaths.some((rule) =>
      matchRepoPathRule(relFile, rule),
    );
    if (isProtected && !isAuthorized) {
      unauthorizedProtected.push(relFile);
    }
    if (input.allowedPaths.length > 0) {
      const inAllowed = input.allowedPaths.some((rule) =>
        matchRepoPathRule(relFile, rule),
      );
      if (!inAllowed && !isAuthorized) {
        outsideAllowed.push(relFile);
      }
    }
  }

  const pathClean =
    unauthorizedProtected.length === 0 && outsideAllowed.length === 0;
  const targetBranchProtected = isBranchProtected(
    input.targetBranch,
    input.protectedBranches,
  );

  const stages: GateStageResult[] = [];
  let blocked = false;
  let activeGate: GateStageResult["gateId"] | null = null;
  let suggestedCli: string | null = null;

  // Gate 1: spec_review_required
  if (specReviewRequired && !input.specApproved) {
    blocked = true;
    activeGate = "spec_review_required";
    suggestedCli = `forgecruise spec approve ${specId}`;
    stages.push({
      gateId: "spec_review_required",
      titleZh: "门控 1 · 前置契约审批 (spec_review_required)",
      status: "blocked",
      detailZh: `kind=${input.kind} 默认开启前置审批且尚未批准，编排器不会创建 Worktree。`,
      suggestedCli,
    });
  } else {
    stages.push({
      gateId: "spec_review_required",
      titleZh: "门控 1 · 前置契约审批 (spec_review_required)",
      status: "passed",
      detailZh: specReviewRequired
        ? "Spec 契约已获人工批准，放行进入隔离 Worktree 编码。"
        : `kind=${input.kind} 无需前置审批，直接放行进入编码。`,
      suggestedCli: null,
    });
  }

  // Gate 2: path_boundary_violation
  if (blocked) {
    stages.push({
      gateId: "path_boundary_violation",
      titleZh: "门控 2 · 确定性路径边界守卫 (path_boundary_violation)",
      status: "skipped",
      detailZh: "前置门控已拦截，本阶段尚未执行。",
      suggestedCli: null,
    });
  } else if (!pathClean) {
    blocked = true;
    activeGate = "path_boundary_violation";
    suggestedCli = `forgecruise run retry ${specId}`;
    const reasons: string[] = [];
    if (unauthorizedProtected.length > 0) {
      reasons.push(
        `未授权触碰 protected_paths: ${unauthorizedProtected.join(", ")}`,
      );
    }
    if (outsideAllowed.length > 0) {
      reasons.push(`超出 allowed_paths 范围: ${outsideAllowed.join(", ")}`);
    }
    stages.push({
      gateId: "path_boundary_violation",
      titleZh: "门控 2 · 确定性路径边界守卫 (path_boundary_violation)",
      status: "blocked",
      detailZh: `${reasons.join("；")} —— 在 commit / 建 PR 前被 Python 控制面拦截。`,
      suggestedCli,
    });
  } else {
    stages.push({
      gateId: "path_boundary_violation",
      titleZh: "门控 2 · 确定性路径边界守卫 (path_boundary_violation)",
      status: "passed",
      detailZh:
        dedupedFiles.length > 0
          ? `全部 ${dedupedFiles.length} 个改动文件均在授权边界内（点目录与保护路径校验通过）。`
          : "当前无越界文件改动。",
      suggestedCli: null,
    });
  }

  // Gate 3: circuit_breaker_tripped
  if (blocked) {
    stages.push({
      gateId: "circuit_breaker_tripped",
      titleZh: "门控 3 · 有界自动修复熔断 (circuit_breaker_tripped)",
      status: "skipped",
      detailZh: "前置门控已拦截，本阶段尚未执行。",
      suggestedCli: null,
    });
  } else if (input.autofixExhausted) {
    blocked = true;
    activeGate = "circuit_breaker_tripped";
    suggestedCli = `forgecruise run retry ${specId}`;
    stages.push({
      gateId: "circuit_breaker_tripped",
      titleZh: "门控 3 · 有界自动修复熔断 (circuit_breaker_tripped)",
      status: "blocked",
      detailZh:
        "达到 max_autofix_rounds 上限后仍有阻塞级审查发现或验证失败，自动熔断交由人工介入。",
      suggestedCli,
    });
  } else {
    stages.push({
      gateId: "circuit_breaker_tripped",
      titleZh: "门控 3 · 有界自动修复熔断 (circuit_breaker_tripped)",
      status: "passed",
      detailZh: "独立审查与确定性验证在有界轮次内收敛通过。",
      suggestedCli: null,
    });
  }

  // Gate 4: awaiting_pr_approval
  if (blocked) {
    stages.push({
      gateId: "awaiting_pr_approval",
      titleZh: "门控 4 · 受保护分支 PR 审批 (awaiting_pr_approval)",
      status: "skipped",
      detailZh: "前置门控已拦截，尚未进入合入阶段。",
      suggestedCli: null,
    });
  } else if (targetBranchProtected && !input.prApproved) {
    blocked = true;
    activeGate = "awaiting_pr_approval";
    suggestedCli = `forgecruise pr approve ${specId}`;
    stages.push({
      gateId: "awaiting_pr_approval",
      titleZh: "门控 4 · 受保护分支 PR 审批 (awaiting_pr_approval)",
      status: "blocked",
      detailZh: `目标分支 '${input.targetBranch}' 命中 protected_branches，审查与测试全部通过后等待人工审批 PR。`,
      suggestedCli,
    });
  } else {
    stages.push({
      gateId: "awaiting_pr_approval",
      titleZh: "门控 4 · 受保护分支 PR 审批 (awaiting_pr_approval)",
      status: "passed",
      detailZh: targetBranchProtected
        ? `目标分支 '${input.targetBranch}' 已获人工 PR 审批，放行进入 Merge Queue。`
        : `目标分支 '${input.targetBranch}' 为非受保护分支，自动放行合入并归档。`,
      suggestedCli: null,
    });
  }

  return {
    passedAllGates: !blocked,
    activeGate,
    overallVerdictZh: blocked
      ? `暂停于 Needs You 门控：${activeGate}`
      : `全部四道门控放行 · 可自动合入 '${input.targetBranch}' 并归档`,
    suggestedCli,
    unauthorizedProtected,
    outsideAllowed,
    targetBranchProtected,
    specReviewRequired,
    stages,
  };
}

// ---------------------------------------------------------------------------
// Simulator 2: PoC Sandbox Gate Verdict Matrix Simulator
// ---------------------------------------------------------------------------

export type PocGateModeInput = "off" | "core_paths" | "blocking_only";
export type FindingSeverityInput = "blocker" | "major" | "minor";
export type FindingCategoryInput =
  | "correctness"
  | "boundary"
  | "security"
  | "style";
export type PocInconclusivePolicyInput = "keep_blocking" | "downgrade";
export type PocExitCodeInput = 0 | 1 | 2 | 124 | 127;

export type PocExit1OutputKind =
  | "assertion_failure"
  | "collection_or_import_error"
  | "empty_output";

export interface PocSimulatorInput {
  pocGateMode: PocGateModeInput;
  severity: FindingSeverityInput;
  category: FindingCategoryInput;
  filePath: string;
  corePathGlobs: string[];
  exitCode: PocExitCodeInput;
  exit1OutputKind?: PocExit1OutputKind;
  inconclusivePolicy: PocInconclusivePolicyInput;
}

export interface PocSimulationResult {
  eligible: boolean;
  skipReasonZh: string | null;
  pocStatus: "confirmed" | "refuted" | "inconclusive" | null;
  finalDisposition: "active" | "confirmed_by_poc" | "refuted_by_poc";
  finalSeverity: FindingSeverityInput;
  blocksMerge: boolean;
  exitCodeMeaningZh: string;
  explanationZh: string;
}

const POC_ALLOWED_CATEGORIES = new Set(["correctness", "boundary", "security"]);

const EXIT_CODE_MEANINGS: Record<PocExitCodeInput, string> = {
  0: "Exit 0 · PoC 测试在未修复代码上竟然通过（缺陷未被复现）",
  1: "Exit 1 · PoC 断言失败，成功复现缺陷（AssertionError）",
  2: "Exit 2 · pytest 语法错误或用例收集失败（环境/脚本问题）",
  124: "Exit 124 · 临时沙箱执行超时（Timeout）",
  127: "Exit 127 · 沙箱中缺少测试可执行文件（Command Not Found）",
};

export function simulatePocGateVerdict(
  input: PocSimulatorInput,
): PocSimulationResult {
  const initiallyBlocks =
    input.severity === "blocker" || input.severity === "major";
  const exitCodeMeaningZh = EXIT_CODE_MEANINGS[input.exitCode];

  if (input.pocGateMode === "off") {
    return {
      eligible: false,
      skipReasonZh: "poc_gate_mode=off，PoC 沙箱门控关闭，保留原始审查结论。",
      pocStatus: null,
      finalDisposition: "active",
      finalSeverity: input.severity,
      blocksMerge: initiallyBlocks,
      exitCodeMeaningZh,
      explanationZh: initiallyBlocks
        ? "未启用 PoC 复现门控，原始阻塞级发现继续阻断合入。"
        : "发现为非阻塞级别（minor），不阻断合入。",
    };
  }

  if (!initiallyBlocks) {
    return {
      eligible: false,
      skipReasonZh: `严重级为 ${input.severity}（非阻塞级），跳过临时沙箱 PoC 验证。`,
      pocStatus: null,
      finalDisposition: "active",
      finalSeverity: input.severity,
      blocksMerge: false,
      exitCodeMeaningZh,
      explanationZh: "仅 blocker / major 阻塞级发现会进入临时工作树 PoC 验证。",
    };
  }

  if (!POC_ALLOWED_CATEGORIES.has(input.category)) {
    return {
      eligible: false,
      skipReasonZh: `类别 '${input.category}' 不在默认 poc_categories (correctness/boundary/security) 内，跳过 PoC。`,
      pocStatus: null,
      finalDisposition: "active",
      finalSeverity: input.severity,
      blocksMerge: true,
      exitCodeMeaningZh,
      explanationZh: "非逻辑缺陷类别不执行 PoC，保留原阻塞裁决。",
    };
  }

  if (input.pocGateMode === "core_paths") {
    const matched = input.corePathGlobs.some((glob) =>
      matchRepoPathRule(input.filePath, glob),
    );
    if (!matched) {
      return {
        eligible: false,
        skipReasonZh: `路径 '${input.filePath}' 未命中 poc_path_globs (${input.corePathGlobs.join(", ")})，跳过 PoC。`,
        pocStatus: null,
        finalDisposition: "active",
        finalSeverity: input.severity,
        blocksMerge: true,
        exitCodeMeaningZh,
        explanationZh: "core_paths 模式下仅核心路径上的阻塞发现触发临时沙箱复现。",
      };
    }
  }

  // Classify exit code exactly like classify_poc_execution + apply_poc_outcome
  if (input.exitCode === 0) {
    return {
      eligible: true,
      skipReasonZh: null,
      pocStatus: "refuted",
      finalDisposition: "refuted_by_poc",
      finalSeverity: "minor",
      blocksMerge: false,
      exitCodeMeaningZh,
      explanationZh:
        "“无复现，不阻塞”生效：PoC 测试在未修复代码上以 exit=0 通过，证明该发现为不可复现误报，自动降级为 minor（refuted_by_poc），不再阻断合入。",
    };
  }

  if (input.exitCode === 1) {
    const outputKind = input.exit1OutputKind ?? "assertion_failure";
    if (outputKind === "assertion_failure") {
      return {
        eligible: true,
        skipReasonZh: null,
        pocStatus: "confirmed",
        finalDisposition: "confirmed_by_poc",
        finalSeverity: input.severity,
        blocksMerge: true,
        exitCodeMeaningZh,
        explanationZh:
          "真实缺陷已坐实：PoC 测试在临时隔离工作树以 exit=1 产生非空业务断言失败（无 ImportError/SyntaxError 环境异常），标记为 confirmed_by_poc，并将精简失败摘录注入下一轮 Auto-Fix。",
      };
    }

    const reasonPrefix =
      outputKind === "empty_output"
        ? "Exit 1 但输出为空（无法证实为有效业务断言失败）"
        : "Exit 1 但输出命中环境/收集异常（ImportError / ModuleNotFoundError / SyntaxError）";
    if (input.inconclusivePolicy === "downgrade") {
      return {
        eligible: true,
        skipReasonZh: null,
        pocStatus: "inconclusive",
        finalDisposition: "refuted_by_poc",
        finalSeverity: "minor",
        blocksMerge: false,
        exitCodeMeaningZh: `${reasonPrefix} -> inconclusive`,
        explanationZh: `${reasonPrefix}，与 forgecruise/review.py classify_poc_execution 一致判为 inconclusive；按 poc_inconclusive_policy=downgrade 降级放行。`,
      };
    }
    return {
      eligible: true,
      skipReasonZh: null,
      pocStatus: "inconclusive",
      finalDisposition: "active",
      finalSeverity: input.severity,
      blocksMerge: true,
      exitCodeMeaningZh: `${reasonPrefix} -> inconclusive`,
      explanationZh: `${reasonPrefix}，与 forgecruise/review.py classify_poc_execution 一致判为 inconclusive；按默认安全策略 poc_inconclusive_policy=keep_blocking 保持原阻塞级（fail-safe）。`,
    };
  }

  // Inconclusive exit codes (2 / 124 / 127)
  if (input.inconclusivePolicy === "downgrade") {
    return {
      eligible: true,
      skipReasonZh: null,
      pocStatus: "inconclusive",
      finalDisposition: "refuted_by_poc",
      finalSeverity: "minor",
      blocksMerge: false,
      exitCodeMeaningZh,
      explanationZh: `退出码 ${input.exitCode} 判定为 inconclusive；按 poc_inconclusive_policy=downgrade 降级为 minor（refuted_by_poc），不阻断合入。`,
    };
  }

  return {
    eligible: true,
    skipReasonZh: null,
    pocStatus: "inconclusive",
    finalDisposition: "active",
    finalSeverity: input.severity,
    blocksMerge: true,
    exitCodeMeaningZh,
    explanationZh: `退出码 ${input.exitCode} 判定为 inconclusive；按默认安全策略 poc_inconclusive_policy=keep_blocking 保持原严重级并继续阻塞合入（fail-safe）。`,
  };
}

// ---------------------------------------------------------------------------
// Simulator 3: Epistemic Isolation & Lesson Lifecycle Lab
// ---------------------------------------------------------------------------

export type LessonStatusInput = "candidate" | "active" | "archived";

export interface SampleLessonItem {
  id: string;
  title: string;
  status: LessonStatusInput;
  appliesToKinds: SpecKindInput[];
  pathGlobs: string[];
  avoidanceRule: string;
}

export interface EpistemicSimulationResult {
  codingInjectedLessons: SampleLessonItem[];
  skippedLessons: Array<{ lesson: SampleLessonItem; reasonZh: string }>;
  reviewInjectedLessons: SampleLessonItem[];
  codingPromptPreview: string;
  reviewPromptNoteZh: string;
}

export const DEFAULT_LAB_LESSONS: SampleLessonItem[] = [
  {
    id: "LES-001",
    title: "保留点目录前导点，禁止 lstrip('.')",
    status: "active",
    appliesToKinds: ["fix", "feat", "refactor", "perf"],
    pathGlobs: ["forgecruise/workspace.py", "forgecruise/"],
    avoidanceRule: "归一化仓库相对路径时仅移除 './' 前缀，保留 '.github/' 与 '.forgecruise/'。",
  },
  {
    id: "LES-002",
    title: "异步队列合入前执行 trial-merge 新鲜度校验",
    status: "candidate",
    appliesToKinds: ["fix", "feat", "refactor", "perf"],
    pathGlobs: ["forgecruise/engine.py", "forgecruise/scheduler.py"],
    avoidanceRule: "当目标分支 HEAD 前进时先执行临时合并验证再提交合入。",
  },
  {
    id: "LES-003",
    title: "只读前端严禁暴露状态变更按钮",
    status: "archived",
    appliesToKinds: ["fix", "feat", "refactor", "perf"],
    pathGlobs: ["web/src/"],
    avoidanceRule: "前端仅调用 GET /api/* 与 SSE，所有变更通过 CLI 提示引导。",
  },
];

export function lessonPathScopeMatches(
  specAllowedPaths: string[],
  lessonGlobs: string[],
): boolean {
  // Mirrors forgecruise/harness/lessons.py _path_scope_matches exactly
  if (specAllowedPaths.length === 0 || lessonGlobs.includes("**")) {
    return true;
  }
  for (const allowed of specAllowedPaths) {
    const clean = allowed.trim().replace(/\/+$/, "");
    const probeFile = `${clean}/_probe.py`;
    for (const glob of lessonGlobs) {
      const cleanGlob = glob.trim();
      const strippedGlob = cleanGlob.replace(/[/*]+$/, "");
      if (
        matchRepoPathRule(clean, cleanGlob) ||
        matchRepoPathRule(probeFile, cleanGlob) ||
        matchRepoPathRule(strippedGlob, allowed)
      ) {
        return true;
      }
    }
  }
  return false;
}

export function simulateEpistemicLessons(
  lessons: SampleLessonItem[],
  specAllowedPaths: string[],
  specKind: SpecKindInput = "fix",
): EpistemicSimulationResult {
  const codingInjectedLessons: SampleLessonItem[] = [];
  const skippedLessons: Array<{ lesson: SampleLessonItem; reasonZh: string }> =
    [];

  for (const lesson of lessons) {
    if (lesson.status !== "active") {
      skippedLessons.push({
        lesson,
        reasonZh:
          lesson.status === "candidate"
            ? "状态为 candidate（待人工 forgecruise lesson activate 激活），不会注入编码。"
            : "状态为 archived（已归档），已退出编码注入链路。",
      });
      continue;
    }
    if (!lesson.appliesToKinds.includes(specKind)) {
      skippedLessons.push({
        lesson,
        reasonZh: `applies_to_kinds ([${lesson.appliesToKinds.join(", ")}]) 不包含当前 Spec 类型 '${specKind}'。`,
      });
      continue;
    }
    if (!lessonPathScopeMatches(specAllowedPaths, lesson.pathGlobs)) {
      skippedLessons.push({
        lesson,
        reasonZh: `path_globs (${lesson.pathGlobs.join(", ")}) 与当前 Spec allowed_paths 未命中。`,
      });
      continue;
    }
    codingInjectedLessons.push(lesson);
  }

  const codingPromptPreview =
    codingInjectedLessons.length === 0
      ? "# Active Lessons (0)\n(无匹配激活经验，按纯 Spec 契约执行编码)"
      : [
          `# Active Lessons Injected into run_coding (${codingInjectedLessons.length})`,
          ...codingInjectedLessons.map(
            (item) => `- [${item.id}] ${item.title}: ${item.avoidanceRule}`,
          ),
        ].join("\n");

  return {
    codingInjectedLessons,
    skippedLessons,
    reviewInjectedLessons: [],
    codingPromptPreview,
    reviewPromptNoteZh:
      "物理类型防火墙：AgentRunner.run_review(req: ReviewRequest) 接口签名不接受 lessons 参数，无论存在多少 active 经验，独立审查阶段的 lessons_injected 恒为 []（0 条）。",
  };
}

// ---------------------------------------------------------------------------
// Simulator 4: Concurrency Overlap & Merge Freshness Simulator
// ---------------------------------------------------------------------------

export type PathOverlapPolicyInput = "defer" | "allow";
export type MergeFreshnessPolicyInput = "trial_merge_verify" | "merge_if_clean";

export interface ConcurrencySimulatorInput {
  pathOverlapPolicy: PathOverlapPolicyInput;
  mergeFreshnessPolicy: MergeFreshnessPolicyInput;
  specAId: string;
  specABranch: string;
  specAPaths: string[];
  specBId: string;
  specBBranch: string;
  specBPaths: string[];
  targetBranchAdvanced: boolean;
  gitMergeClean: boolean;
}

export interface ConcurrencySimulationResult {
  sameTargetBranch: boolean;
  pathsOverlap: boolean;
  dispatchDecision: "parallel" | "deferred";
  schedulerEventType: "run.started" | "scheduler.deferred";
  dispatchDetailZh: string;
  mergeQueueSerialized: boolean;
  mergeOutcome:
    | "direct_merge"
    | "trial_merge_verify"
    | "merge_if_clean_fast_path"
    | "conflict_circuit_breaker";
  mergeDetailZh: string;
}

export function simulateConcurrencyAndMerge(
  input: ConcurrencySimulatorInput,
): ConcurrencySimulationResult {
  const sameTargetBranch =
    input.specABranch.trim() === input.specBBranch.trim();
  const pathsOverlap = pathsMayOverlap(input.specAPaths, input.specBPaths);

  const shouldDefer =
    input.pathOverlapPolicy === "defer" && sameTargetBranch && pathsOverlap;

  const dispatchDecision: "parallel" | "deferred" = shouldDefer
    ? "deferred"
    : "parallel";
  const schedulerEventType = shouldDefer
    ? "scheduler.deferred"
    : "run.started";

  let dispatchDetailZh = "";
  if (shouldDefer) {
    dispatchDetailZh = `${input.specBId} 与运行中的 ${input.specAId} 同指向 '${input.specABranch}' 且 allowed_paths 重叠；path_overlap_policy=defer 触发延后排队（发射 scheduler.deferred），等待 ${input.specAId} 完成后再在最新基线上启动。`;
  } else if (!sameTargetBranch) {
    dispatchDetailZh = `两者目标分支不同（'${input.specABranch}' vs '${input.specBBranch}'），即使路径规则重叠也不会产生同分支冲突，调度器立即并发派发（发射 run.started）。`;
  } else if (!pathsOverlap) {
    dispatchDetailZh = `两者 allowed_paths 完全不相交，即使共享目标分支 '${input.specABranch}' 也可立即并发执行编码与审查（发射 run.started）。`;
  } else {
    dispatchDetailZh = `路径虽有重叠，但当前配置 path_overlap_policy=allow，调度器放行并发执行（发射 run.started），交由后续按分支串行 Merge Queue 处理冲突。`;
  }

  let mergeOutcome: ConcurrencySimulationResult["mergeOutcome"];
  let mergeDetailZh: string;

  if (!input.targetBranchAdvanced) {
    mergeOutcome = "direct_merge";
    mergeDetailZh = sameTargetBranch
      ? `目标分支 '${input.specBBranch}' HEAD 未发生漂移，通过单分支串行队列直接合入。`
      : `两个 Spec 分别归属各自目标分支队列（'${input.specABranch}' 与 '${input.specBBranch}'），且 '${input.specBBranch}' 未漂移，互不阻塞直接合入。`;
  } else if (!input.gitMergeClean) {
    mergeOutcome = "conflict_circuit_breaker";
    mergeDetailZh = `目标分支 '${input.specBBranch}' 在 ${input.specBId} 运行期间独立前进且存在真实 Git 合并冲突，Merge Queue 拒绝盲合，触发 circuit_breaker_tripped 暂停待人工解决。`;
  } else if (input.mergeFreshnessPolicy === "merge_if_clean") {
    mergeOutcome = "merge_if_clean_fast_path";
    mergeDetailZh = `目标分支 '${input.specBBranch}' 前进但 Git 三方合并无文本冲突；按 merge_freshness_policy=merge_if_clean 跳过重跑验证直接快速合入。`;
  } else {
    mergeOutcome = "trial_merge_verify";
    mergeDetailZh = `目标分支 '${input.specBBranch}' 前进；按默认 merge_freshness_policy=trial_merge_verify 在隔离工作树执行临时试合并并重跑 verify_cmd（发射 run.merge_reverified），确认语义无回归后再正式合入。`;
  }

  return {
    sameTargetBranch,
    pathsOverlap,
    dispatchDecision,
    schedulerEventType,
    dispatchDetailZh,
    mergeQueueSerialized: sameTargetBranch,
    mergeOutcome,
    mergeDetailZh,
  };
}
