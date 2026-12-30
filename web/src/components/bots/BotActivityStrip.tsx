import { useState } from "react";
import {
  ArrowLeftRightIcon,
  ArrowRightIcon,
  ChevronDownIcon,
  ChevronRightIcon,
  CpuIcon,
  FolderKanbanIcon,
  MessageSquareIcon,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import type { BotExchangeRecord } from "@/lib/botsApi";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";

function formatRelativeTime(timestampSeconds: number): string {
  const ms = timestampSeconds > 1e12 ? timestampSeconds : timestampSeconds * 1000;
  const diffSeconds = Math.max(0, Math.round((Date.now() - ms) / 1000));
  if (diffSeconds < 45) return "just now";
  const diffMinutes = Math.round(diffSeconds / 60);
  if (diffMinutes < 60) return `${diffMinutes}m ago`;
  const diffHours = Math.round(diffMinutes / 60);
  if (diffHours < 24) return `${diffHours}h ago`;
  const diffDays = Math.round(diffHours / 24);
  return `${diffDays}d ago`;
}

function exchangeHeadline(exchange: BotExchangeRecord): string {
  if (exchange.kind === "runtime_switch") {
    return exchange.response_summary || "Runtime switched";
  }
  if (exchange.kind === "bot_to_bot") {
    const from = exchange.source_bot_name ?? "Bot";
    const to = exchange.target_bot_name ?? "Bot";
    return `${from} ⇄ ${to}`;
  }
  if (exchange.kind === "session_to_bot") {
    return `Session → ${exchange.target_bot_name ?? "Bot"}`;
  }
  if (exchange.kind === "bot_to_session") {
    return `${exchange.source_bot_name ?? "Bot"} → Session`;
  }
  if (exchange.kind === "bot_to_project") {
    return `${exchange.source_bot_name ?? "Bot"} → ${exchange.project_name ?? "Project"}`;
  }
  return String(exchange.kind).replace(/_/g, " ");
}

function ExchangeIcon({ kind }: { kind: BotExchangeRecord["kind"] }) {
  if (kind === "runtime_switch") {
    return <CpuIcon aria-hidden="true" className="size-3.5 shrink-0 text-brand-accent" />;
  }
  if (kind === "bot_to_bot") {
    return (
      <ArrowLeftRightIcon aria-hidden="true" className="size-3.5 shrink-0 text-session-active" />
    );
  }
  if (kind === "bot_to_project") {
    return <FolderKanbanIcon aria-hidden="true" className="size-3.5 shrink-0 text-warning" />;
  }
  if (kind === "session_to_bot" || kind === "bot_to_session") {
    return <ArrowRightIcon aria-hidden="true" className="size-3.5 shrink-0 text-success" />;
  }
  return (
    <MessageSquareIcon aria-hidden="true" className="size-3.5 shrink-0 text-muted-foreground" />
  );
}

export interface BotActivityStripProps {
  exchanges: BotExchangeRecord[];
  defaultExpanded?: boolean;
  className?: string;
  testId?: string;
}

export function BotActivityStrip({
  exchanges,
  defaultExpanded = false,
  className,
  testId = "bot-activity-strip",
}: BotActivityStripProps) {
  const [expanded, setExpanded] = useState(defaultExpanded);

  if (exchanges.length === 0) {
    return null;
  }

  return (
    <section
      aria-label="Recent bot activity"
      data-testid={testId}
      className={cn("border-b border-border bg-background/80 px-4 py-2", className)}
    >
      <div className="flex items-center justify-between gap-2">
        <button
          type="button"
          aria-expanded={expanded}
          data-testid={`${testId}-toggle`}
          onClick={() => setExpanded((prev) => !prev)}
          className="inline-flex cursor-pointer items-center gap-1.5 rounded-md px-1 py-0.5 text-xs font-medium text-muted-foreground transition-colors hover:bg-muted/60 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
        >
          {expanded ? (
            <ChevronDownIcon aria-hidden="true" className="size-3.5 shrink-0" />
          ) : (
            <ChevronRightIcon aria-hidden="true" className="size-3.5 shrink-0" />
          )}
          <span>Activity</span>
          <Badge variant="secondary" className="h-4 px-1.5 text-[11px] font-medium">
            {exchanges.length}
          </Badge>
        </button>
        {!expanded && (
          <span className="truncate text-xs text-muted-foreground">
            {exchangeHeadline(exchanges[0]!)} · {formatRelativeTime(exchanges[0]!.created_at)}
          </span>
        )}
      </div>

      {expanded && (
        <ul className="mt-2 flex gap-2 overflow-x-auto pb-1">
          {exchanges.map((exchange) => {
            const targetLink = exchange.target_session_id
              ? `/c/${exchange.target_session_id}`
              : exchange.source_session_id
                ? `/c/${exchange.source_session_id}`
                : exchange.target_bot_id
                  ? `/bots/${exchange.target_bot_id}`
                  : null;
            const headline = exchangeHeadline(exchange);
            const detailText =
              exchange.response_summary ||
              exchange.task ||
              exchange.refusal_reason ||
              "Recorded event";
            return (
              <li
                key={exchange.id}
                className="flex min-w-52 max-w-72 shrink-0 flex-col gap-1 rounded-lg border border-border bg-card/80 px-3 py-2 text-xs transition-colors hover:bg-card"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="flex min-w-0 items-center gap-1.5 font-medium text-foreground">
                    <ExchangeIcon kind={exchange.kind} />
                    <span className="truncate">{headline}</span>
                  </span>
                  <span className="shrink-0 text-[11px] text-muted-foreground">
                    {formatRelativeTime(exchange.created_at)}
                  </span>
                </div>
                <p className="line-clamp-2 text-[11px] leading-snug text-muted-foreground">
                  {detailText}
                </p>
                <div className="flex items-center justify-between gap-2 pt-0.5">
                  <span className="flex items-center gap-1">
                    {exchange.context_mode && exchange.context_mode !== "none" && (
                      <Badge variant="outline" className="h-4 px-1.5 text-[10px]">
                        {exchange.context_mode}
                      </Badge>
                    )}
                    <Badge
                      variant={
                        exchange.status === "failed" || exchange.status === "refused"
                          ? "destructive"
                          : "secondary"
                      }
                      className="h-4 px-1.5 text-[10px]"
                    >
                      {exchange.status}
                    </Badge>
                  </span>
                  {targetLink && (
                    <Link
                      to={targetLink}
                      className="text-[11px] font-medium text-brand-accent hover:underline"
                    >
                      Open
                    </Link>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
