import { useState } from "react";
import { ChevronDownIcon, ChevronRightIcon, MoonStarIcon, RotateCcwIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import type { BotDreamMutation, BotDreamRunRecord } from "@/lib/botsApi";
import { cn } from "@/lib/utils";

export interface BotMemoryDreamLogProps {
  botName: string;
  dreamEnabled: boolean;
  runs: BotDreamRunRecord[];
  isLoading?: boolean;
  isDreaming?: boolean;
  isUpdatingToggle?: boolean;
  isUndoingRunId?: string | null;
  onToggleDreamEnabled: (enabled: boolean) => void;
  onDreamNow: () => void;
  onUndoRun: (runId: string) => void;
}

const ACTION_BADGE_CLASS: Record<BotDreamMutation["action"], string> = {
  folded: "border-sky-500/30 bg-sky-500/10 text-sky-700 dark:text-sky-300",
  promoted: "border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300",
  demoted: "border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300",
  pruned: "border-rose-500/30 bg-rose-500/10 text-rose-700 dark:text-rose-300",
  corrected: "border-violet-500/30 bg-violet-500/10 text-violet-700 dark:text-violet-300",
};

function formatRunTime(epochSeconds: number): string {
  if (!epochSeconds) return "just now";
  try {
    return new Date(epochSeconds * 1000).toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return String(epochSeconds);
  }
}

export function BotMemoryDreamLog({
  botName,
  dreamEnabled,
  runs,
  isLoading = false,
  isDreaming = false,
  isUpdatingToggle = false,
  isUndoingRunId = null,
  onToggleDreamEnabled,
  onDreamNow,
  onUndoRun,
}: BotMemoryDreamLogProps) {
  const [expandedRunId, setExpandedRunId] = useState<string | null | undefined>(undefined);
  const activeExpandedRunId = expandedRunId === undefined ? (runs[0]?.id ?? null) : expandedRunId;

  return (
    <div data-testid="bot-memory-dream-log" className="flex flex-col gap-3">
      <div className="flex flex-col gap-2.5 rounded-lg border border-border bg-card/50 p-3">
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <div className="flex items-center gap-1.5 text-xs font-medium text-foreground">
              <MoonStarIcon aria-hidden="true" className="size-3.5 text-brand-accent" />
              <span>Offline /dream consolidation</span>
            </div>
            <p className="mt-0.5 text-[11px] leading-snug text-muted-foreground">
              Verifies {botName}&apos;s notes against recent transcripts, folds working captures,
              balances Core budget, and prunes expired items. Every run is 1-click reversible.
            </p>
          </div>
          <Button
            type="button"
            size="sm"
            variant="secondary"
            loading={isDreaming}
            onClick={onDreamNow}
            data-testid="bot-dream-now"
            className="shrink-0"
          >
            Dream now
          </Button>
        </div>

        <label className="flex cursor-pointer items-center gap-2 border-t border-border/60 pt-2 text-[11px] text-muted-foreground">
          <Checkbox
            checked={dreamEnabled}
            disabled={isUpdatingToggle}
            onCheckedChange={(checked) => onToggleDreamEnabled(Boolean(checked))}
            data-testid="bot-dream-enabled-toggle"
          />
          <span>Allow automatic offline /dream runs for {botName}</span>
        </label>
      </div>

      {isLoading ? (
        <p className="rounded-lg border border-border bg-card/40 px-3 py-2 text-xs text-muted-foreground">
          Loading dream audit log…
        </p>
      ) : runs.length === 0 ? (
        <p
          data-testid="bot-dream-empty"
          className="rounded-lg border border-border bg-card/40 px-3 py-2.5 text-xs text-muted-foreground"
        >
          No dream runs yet. Click <strong>Dream now</strong> to verify and fold working notes.
        </p>
      ) : (
        <ul className="flex flex-col gap-2" data-testid="bot-dream-runs-list">
          {runs.map((run) => {
            const isExpanded = activeExpandedRunId === run.id;
            const isUndone = run.undone_at !== null;
            return (
              <li
                key={run.id}
                data-testid={`bot-dream-run-${run.id}`}
                className="rounded-lg border border-border bg-card/60 p-2.5 text-xs"
              >
                <div className="flex items-center justify-between gap-2">
                  <button
                    type="button"
                    onClick={() => setExpandedRunId(isExpanded ? null : run.id)}
                    className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
                    aria-expanded={isExpanded}
                  >
                    {isExpanded ? (
                      <ChevronDownIcon aria-hidden="true" className="size-3.5 shrink-0 text-muted-foreground" />
                    ) : (
                      <ChevronRightIcon aria-hidden="true" className="size-3.5 shrink-0 text-muted-foreground" />
                    )}
                    <Badge variant="outline" className="h-4 px-1.5 text-[10px] capitalize">
                      {run.trigger}
                    </Badge>
                    <span className="truncate font-medium text-foreground">
                      {run.entries_changed} changed / {run.entries_checked} checked
                    </span>
                    <span className="shrink-0 text-[10px] text-muted-foreground">
                      {formatRunTime(run.finished_at)}
                    </span>
                  </button>

                  {isUndone ? (
                    <Badge
                      variant="secondary"
                      data-testid={`bot-dream-undone-${run.id}`}
                      className="h-5 px-1.5 text-[10px] text-muted-foreground"
                    >
                      Undone
                    </Badge>
                  ) : (
                    <Button
                      type="button"
                      variant="ghost"
                      size="xs"
                      loading={isUndoingRunId === run.id}
                      onClick={() => onUndoRun(run.id)}
                      data-testid={`bot-dream-undo-${run.id}`}
                      className="h-6 gap-1 px-2 text-[11px]"
                    >
                      <RotateCcwIcon aria-hidden="true" className="size-3" />
                      Undo
                    </Button>
                  )}
                </div>

                {isExpanded && (
                  <div className="mt-2 flex flex-col gap-1.5 border-t border-border/60 pt-2">
                    {run.mutations.length === 0 ? (
                      <p className="text-[11px] text-muted-foreground">
                        All memory entries verified clean — no changes needed.
                      </p>
                    ) : (
                      run.mutations.map((m) => (
                        <div
                          key={`${run.id}-${m.action}-${m.path}-${m.summary}`}
                          className="rounded-md border border-border/70 bg-background/60 p-2"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <code className="truncate text-[11px] font-medium text-foreground">
                              {m.path}
                            </code>
                            <Badge
                              variant="outline"
                              className={cn(
                                "h-4 px-1.5 text-[10px] capitalize",
                                ACTION_BADGE_CLASS[m.action],
                              )}
                            >
                              {m.action}
                            </Badge>
                          </div>
                          <p className="mt-0.5 text-[11px] text-muted-foreground">{m.summary}</p>
                          {(m.before_status !== m.after_status ||
                            m.before_content !== m.after_content) && (
                            <div className="mt-1.5 flex flex-col gap-1 font-mono text-[10px]">
                              {m.before_status !== m.after_status && (
                                <div className="text-muted-foreground">
                                  status: {m.before_status ?? "none"} → {m.after_status ?? "deleted"}
                                </div>
                              )}
                              {m.before_content && m.before_content !== m.after_content && (
                                <div className="line-clamp-2 rounded bg-rose-500/10 px-1.5 py-0.5 text-rose-700 dark:text-rose-300">
                                  − {m.before_content}
                                </div>
                              )}
                              {m.after_content && m.before_content !== m.after_content && (
                                <div className="line-clamp-2 rounded bg-emerald-500/10 px-1.5 py-0.5 text-emerald-700 dark:text-emerald-300">
                                  + {m.after_content}
                                </div>
                              )}
                            </div>
                          )}
                        </div>
                      ))
                    )}
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
