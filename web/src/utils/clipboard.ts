/**
 * Safe single-line CLI clipboard helper with control-character stripping,
 * execCommand fallback for non-localhost HTTP sessions, focus restoration,
 * and honest failure reporting.
 */

const CONTROL_CHARS_RE = /[\r\n\u0000-\u001f\u007f]+/g;

export function sanitizeCommandText(raw: string): string {
  return raw.replace(CONTROL_CHARS_RE, " ").trim();
}

export async function copyCommandToClipboard(
  rawCommand: string,
): Promise<boolean> {
  const sanitized = sanitizeCommandText(rawCommand);
  if (!sanitized) {
    return false;
  }

  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(sanitized);
      return true;
    } catch {
      // Fall through to execCommand fallback (e.g., LAN HTTP or denied clipboard permission)
    }
  }

  if (typeof document === "undefined" || !document.body) {
    return false;
  }

  const previouslyFocused =
    document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null;

  const textarea = document.createElement("textarea");
  textarea.value = sanitized;
  textarea.setAttribute("readonly", "");
  textarea.setAttribute("aria-hidden", "true");
  textarea.style.position = "fixed";
  textarea.style.top = "-9999px";
  textarea.style.left = "-9999px";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);

  try {
    textarea.focus({ preventScroll: true });
    textarea.select();
    textarea.setSelectionRange(0, sanitized.length);
    if (typeof document.execCommand !== "function") {
      return false;
    }
    return Boolean(document.execCommand("copy"));
  } catch {
    return false;
  } finally {
    textarea.remove();
    if (previouslyFocused && previouslyFocused.isConnected) {
      try {
        previouslyFocused.focus({ preventScroll: true });
      } catch {
        // Ignore focus restoration errors
      }
    }
  }
}
