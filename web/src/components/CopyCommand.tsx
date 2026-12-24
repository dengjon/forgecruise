import { AlertCircle, Check, Copy, Terminal } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import {
  copyCommandToClipboard,
  sanitizeCommandText,
} from "../utils/clipboard";

type CopyStatus = "idle" | "copied" | "failed";

function useCopyStatus(resetDelayMs = 1600) {
  const [status, setStatus] = useState<CopyStatus>("idle");
  const timerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
        timerRef.current = null;
      }
    };
  }, []);

  const triggerCopy = async (rawCommand: string) => {
    const ok = await copyCommandToClipboard(rawCommand);
    setStatus(ok ? "copied" : "failed");
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
    }
    timerRef.current = window.setTimeout(() => {
      setStatus("idle");
      timerRef.current = null;
    }, resetDelayMs);
    return ok;
  };

  return { status, triggerCopy };
}

interface CopyCommandButtonProps {
  command: string;
  label?: string;
  ariaLabel?: string;
  stopPropagation?: boolean;
  className?: string;
}

export function CopyCommandButton({
  command,
  label = "Copy",
  ariaLabel,
  stopPropagation = false,
  className = "fc-btn shrink-0 !px-2 !py-0.5 !text-[11px]",
}: CopyCommandButtonProps) {
  const { status, triggerCopy } = useCopyStatus();
  const displayCommand = sanitizeCommandText(command);

  const handleClick = (e: React.MouseEvent<HTMLButtonElement>) => {
    if (stopPropagation) {
      e.stopPropagation();
    }
    void triggerCopy(command);
  };

  return (
    <button
      type="button"
      onClick={handleClick}
      aria-label={ariaLabel ?? `Copy command: ${displayCommand}`}
      title={displayCommand}
      data-copy-status={status}
      className={className}
    >
      {status === "copied" ? (
        <>
          <Check className="h-3 w-3 text-[var(--fc-emerald)]" />
          <span>Copied</span>
        </>
      ) : status === "failed" ? (
        <>
          <AlertCircle className="h-3 w-3 text-[var(--fc-rose)]" />
          <span className="text-[var(--fc-rose)]">Copy failed</span>
        </>
      ) : (
        <>
          <Copy className="h-3 w-3 opacity-70" />
          <span>{label}</span>
        </>
      )}
    </button>
  );
}

interface CopyCommandProps {
  command: string;
  compact?: boolean;
}

export function CopyCommand({ command, compact = false }: CopyCommandProps) {
  const displayCommand = sanitizeCommandText(command);

  return (
    <div
      className={`fc-panel-muted flex items-center justify-between gap-2 ${
        compact ? "px-2.5 py-1.5" : "px-3 py-2"
      }`}
    >
      <div className="flex min-w-0 items-center gap-2">
        <Terminal className="h-3.5 w-3.5 shrink-0 text-[var(--fc-accent)] opacity-80" />
        <code className="fc-mono truncate text-xs" title={displayCommand}>
          {displayCommand}
        </code>
      </div>
      <CopyCommandButton command={command} />
    </div>
  );
}
