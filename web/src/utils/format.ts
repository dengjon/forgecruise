/**
 * Deterministic formatting helpers for durations, relative timestamps,
 * live elapsed calculations, and safe external URL validation.
 */

export function formatDurationMs(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms) || ms <= 0) {
    return "0s";
  }
  if (ms < 1000) {
    return `${Math.round(ms)}ms`;
  }
  const totalSeconds = Math.floor(ms / 1000);
  if (totalSeconds < 60) {
    return `${totalSeconds}s`;
  }
  const totalMinutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  if (totalMinutes < 60) {
    return `${totalMinutes}m ${String(seconds).padStart(2, "0")}s`;
  }
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  return `${hours}h ${String(minutes).padStart(2, "0")}m`;
}

export function formatMeasuredDurationMs(
  ms: number | null | undefined,
  measuredCountOrFlag: number | boolean | null | undefined,
): string {
  const isMeasured =
    typeof measuredCountOrFlag === "boolean"
      ? measuredCountOrFlag
      : typeof measuredCountOrFlag === "number" &&
        Number.isFinite(measuredCountOrFlag) &&
        measuredCountOrFlag > 0;
  if (!isMeasured || ms == null || !Number.isFinite(ms) || ms < 0) {
    return "Unmeasured";
  }
  if (ms === 0) {
    return "0ms";
  }
  return formatDurationMs(ms);
}

export function computeElapsedMs(
  startedAt: string | null | undefined,
  nowMs: number = Date.now(),
): number | null {
  if (!startedAt) return null;
  const parsed = Date.parse(startedAt);
  if (Number.isNaN(parsed)) return null;
  return Math.max(0, nowMs - parsed);
}

export function formatElapsed(
  startedAt: string | null | undefined,
  nowMs: number = Date.now(),
): string {
  const elapsed = computeElapsedMs(startedAt, nowMs);
  if (elapsed == null) return "";
  return formatDurationMs(elapsed);
}

export function formatRelativeTime(
  iso: string | null | undefined,
  nowMs: number = Date.now(),
): string {
  if (!iso) return "";
  const parsed = Date.parse(iso);
  if (Number.isNaN(parsed)) return "";

  const diffMs = nowMs - parsed;
  if (diffMs < 5_000) {
    return "just now";
  }
  const totalSeconds = Math.floor(diffMs / 1000);
  if (totalSeconds < 60) {
    return `${totalSeconds}s ago`;
  }
  const totalMinutes = Math.floor(totalSeconds / 60);
  if (totalMinutes < 60) {
    return `${totalMinutes}m ago`;
  }
  const totalHours = Math.floor(totalMinutes / 60);
  if (totalHours < 24) {
    return `${totalHours}h ago`;
  }
  const totalDays = Math.floor(totalHours / 24);
  return `${totalDays}d ago`;
}

export function isSafeHttpUrl(rawUrl: string | null | undefined): boolean {
  if (!rawUrl) return false;
  const trimmed = rawUrl.trim();
  if (!trimmed || /[\u0000-\u001f\u007f]/.test(trimmed)) {
    return false;
  }
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

export function sanitizeControlChars(raw: string): string {
  return raw.replace(/[\r\n\u0000-\u001f\u007f]+/g, " ").trim();
}

export function quoteShellArg(arg: string): string {
  const cleaned = sanitizeControlChars(arg);
  if (/^[A-Za-z0-9_@%+=:,./-]+$/.test(cleaned)) {
    return cleaned;
  }
  return `'${cleaned.replace(/'/g, "'\"'\"'")}'`;
}
