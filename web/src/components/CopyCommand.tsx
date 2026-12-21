import { Check, Copy, Terminal } from "lucide-react";
import { useState } from "react";

interface CopyCommandProps {
  command: string;
  compact?: boolean;
}

export function CopyCommand({ command, compact = false }: CopyCommandProps) {
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(command);
      }
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    } catch {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    }
  };

  return (
    <div
      className={`fc-panel-muted flex items-center justify-between gap-2 ${
        compact ? "px-2.5 py-1.5" : "px-3 py-2"
      }`}
    >
      <div className="flex min-w-0 items-center gap-2">
        <Terminal className="h-3.5 w-3.5 shrink-0 text-[var(--fc-accent)] opacity-80" />
        <code className="fc-mono truncate text-xs" title={command}>
          {command}
        </code>
      </div>
      <button
        type="button"
        onClick={() => void handleCopy()}
        aria-label={`Copy command: ${command}`}
        className="fc-btn shrink-0 !px-2 !py-0.5 !text-[11px]"
      >
        {copied ? (
          <>
            <Check className="h-3 w-3 text-[var(--fc-emerald)]" />
            <span>Copied</span>
          </>
        ) : (
          <>
            <Copy className="h-3 w-3 opacity-70" />
            <span>Copy</span>
          </>
        )}
      </button>
    </div>
  );
}
