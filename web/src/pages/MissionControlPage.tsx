import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangleIcon,
  CornerDownRightIcon,
  Loader2Icon,
  RefreshCwIcon,
  ShieldAlertIcon,
  WifiOffIcon,
} from "lucide-react";
import { MissionControlCard } from "@/components/mission-control/MissionControlCard";
import { PageScroll } from "@/components/PageScroll";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { CompactKbd } from "@/components/ui/kbd";
import { useMissionControlActivity } from "@/hooks/useMissionControl";
import { useDocumentTitle } from "@/lib/documentTitle";
import { isFocusInDialogOrMenu, isKeyOwningOverlayOpen, isTextEntry } from "@/lib/hotkeys";
import type { MissionControlBotActivity, MissionControlState } from "@/lib/missionControlApi";
import { relativeTime } from "@/lib/relativeTime";
import { cn } from "@/lib/utils";

type FilterValue = "all" | MissionControlState;

const FILTERS: { value: FilterValue; label: string }[] = [
  { value: "all", label: "All" },
  { value: "needs_attention", label: "Needs attention" },
  { value: "working", label: "Working" },
  { value: "offline", label: "Offline" },
  { value: "idle", label: "Idle" },
];

function isBlocker(row: MissionControlBotActivity): boolean {
  return (
    row.state === "needs_attention" ||
    row.pending_approval_count > 0 ||
    Boolean(row.approval_link) ||
    Boolean(row.failed_run_link) ||
    Boolean(row.failed_run)
  );
}

export function MissionControlPage() {
  useDocumentTitle("Mission Control");
  const {
    rows,
    counts,
    asOf,
    stale,
    isLoading,
    isFetching,
    isError,
    error,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
    refresh,
    lastUpdatedAt,
  } = useMissionControlActivity();

  const [filter, setFilter] = useState<FilterValue>("all");
  const [focusedBotId, setFocusedBotId] = useState<string | null>(null);
  const [jumpStatus, setJumpStatus] = useState("");
  const blockerCursorRef = useRef(-1);
  const rowRefs = useRef<Map<string, HTMLElement>>(new Map());

  const filteredRows = useMemo(
    () => (filter === "all" ? rows : rows.filter((row) => row.state === filter)),
    [rows, filter],
  );
  const blockers = useMemo(() => rows.filter(isBlocker), [rows]);

  const filterCount = useCallback(
    (value: FilterValue) => {
      if (value === "all") {
        return counts.needs_attention + counts.working + counts.offline + counts.idle;
      }
      return counts[value];
    },
    [counts],
  );

  const jumpToNextBlocker = useCallback(() => {
    if (blockers.length === 0) {
      setJumpStatus("No blockers right now");
      return;
    }
    blockerCursorRef.current = (blockerCursorRef.current + 1) % blockers.length;
    const next = blockers[blockerCursorRef.current]!;
    setFilter((current) =>
      current === "all" || current === "needs_attention" ? current : "needs_attention",
    );
    setFocusedBotId(next.bot_id);
    setJumpStatus(`Jumped to ${next.name}`);
  }, [blockers]);

  useEffect(() => {
    if (!focusedBotId) return;
    const element = rowRefs.current.get(focusedBotId);
    if (!element) return;
    if (typeof element.scrollIntoView === "function") {
      element.scrollIntoView({ block: "nearest" });
    }
    element.focus({ preventScroll: true });
  }, [focusedBotId, filteredRows]);

  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return;
      const key = event.key.toLowerCase();
      if (key !== "b" && key !== "j") return;
      if (event.shiftKey) return;
      const target = event.target;
      if (
        target instanceof HTMLElement &&
        (isTextEntry(target) || isFocusInDialogOrMenu(target) || isKeyOwningOverlayOpen(target))
      ) {
        return;
      }
      event.preventDefault();
      jumpToNextBlocker();
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [jumpToNextBlocker]);

  const staleReason = stale
    ? "Showing the last loaded snapshot. Reconnecting will refresh it."
    : null;
  const updatedRelative = lastUpdatedAt > 0 ? relativeTime(lastUpdatedAt) : "";
  const updatedLabel =
    updatedRelative === ""
      ? ""
      : updatedRelative === "now"
        ? "Updated just now"
        : `Updated ${updatedRelative} ago`;

  return (
    <PageScroll
      data-testid="mission-control-page"
      maxWidthClassName="max-w-5xl"
      contentClassName="px-3 pb-6 sm:px-6"
    >
      <header className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="text-xl font-semibold tracking-tight text-foreground">
              Mission Control
            </h1>
            {stale ? (
              <Badge
                variant="destructive"
                data-testid="mission-control-stale"
                className="gap-1 text-[11px]"
              >
                <WifiOffIcon aria-hidden="true" className="size-3" />
                Stale
              </Badge>
            ) : asOf ? (
              <span
                data-testid="mission-control-live"
                className="inline-flex items-center gap-1 text-[11px] text-muted-foreground"
              >
                <span aria-hidden="true" className="size-1.5 rounded-full bg-success" />
                Live
              </span>
            ) : null}
          </div>
          <p className="mt-1 text-xs text-muted-foreground sm:text-sm">
            What every bot is doing and which decisions need you.
            {updatedLabel ? ` ${updatedLabel}.` : ""}
          </p>
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-1.5">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={jumpToNextBlocker}
            disabled={blockers.length === 0}
            data-testid="mission-control-next-blocker"
            title="Jump to the next blocker (B)"
            className="gap-1.5"
          >
            <CornerDownRightIcon aria-hidden="true" className="size-3.5" />
            Next blocker
            <CompactKbd>B</CompactKbd>
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void refresh()}
            disabled={isFetching}
            data-testid="mission-control-refresh"
            className="gap-1.5"
          >
            {isFetching ? (
              <Loader2Icon aria-hidden="true" className="size-3.5 animate-spin" />
            ) : (
              <RefreshCwIcon aria-hidden="true" className="size-3.5" />
            )}
            Refresh
          </Button>
        </div>
      </header>

      <div
        role="tablist"
        aria-label="Filter bots by activity"
        data-testid="mission-control-filters"
        className="mt-4 flex flex-wrap gap-1.5"
      >
        {FILTERS.map(({ value, label }) => {
          const active = filter === value;
          return (
            <button
              key={value}
              type="button"
              role="tab"
              aria-selected={active}
              data-testid={`mission-control-filter-${value}`}
              onClick={() => setFilter(value)}
              className={cn(
                "inline-flex h-7 cursor-pointer items-center gap-1.5 rounded-full border px-2.5 text-xs font-medium transition-colors focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/40 focus-visible:outline-none",
                active
                  ? "border-foreground/20 bg-foreground text-background"
                  : "border-border bg-background text-muted-foreground hover:bg-muted hover:text-foreground",
                value === "needs_attention" && !active && counts.needs_attention > 0
                  ? "border-destructive/30 text-destructive"
                  : null,
              )}
            >
              {label}
              <span
                data-testid={`mission-control-count-${value}`}
                className={cn(
                  "inline-flex min-w-4 items-center justify-center rounded-full px-1 text-[10px] tabular-nums",
                  active ? "bg-background/20" : "bg-muted",
                )}
              >
                {filterCount(value)}
              </span>
            </button>
          );
        })}
      </div>

      {jumpStatus ? (
        <p role="status" aria-live="polite" className="sr-only">
          {jumpStatus}
        </p>
      ) : null}

      {staleReason ? (
        <div
          role="status"
          className="mt-4 flex items-center gap-2 rounded-lg border border-warning/40 bg-warning/10 px-3 py-2 text-xs text-foreground"
        >
          <ShieldAlertIcon aria-hidden="true" className="size-3.5 shrink-0 text-warning" />
          <span>{staleReason}</span>
        </div>
      ) : null}

      {isError && rows.length === 0 ? (
        <div
          role="alert"
          data-testid="mission-control-error"
          className="mt-6 flex flex-col items-center gap-3 rounded-xl border border-destructive/30 bg-destructive/5 p-6 text-center"
        >
          <AlertTriangleIcon aria-hidden="true" className="size-5 text-destructive" />
          <p className="text-sm font-medium text-foreground">Could not load bot activity.</p>
          <p className="text-xs text-muted-foreground">
            {error instanceof Error ? error.message : "The server did not return activity."}
          </p>
          <Button type="button" size="sm" variant="outline" onClick={() => void refresh()}>
            Retry
          </Button>
        </div>
      ) : null}

      {isLoading ? (
        <div
          data-testid="mission-control-loading"
          className="mt-6 flex items-center gap-2 text-sm text-muted-foreground"
        >
          <Loader2Icon aria-hidden="true" className="size-4 animate-spin" />
          Loading bot activity…
        </div>
      ) : null}

      {!isLoading && !isError && filteredRows.length === 0 ? (
        <div
          data-testid="mission-control-empty"
          className="mt-6 rounded-xl border border-dashed border-border p-6 text-center text-sm text-muted-foreground"
        >
          {rows.length === 0
            ? "No bots yet. Create a bot from the Bots page to see its activity here."
            : `No bots are ${FILTERS.find((entry) => entry.value === filter)?.label.toLowerCase()}.`}
        </div>
      ) : null}

      {filteredRows.length > 0 ? (
        <div
          data-testid="mission-control-list"
          className="mt-4 flex flex-col gap-2.5"
          aria-busy={isFetching || undefined}
        >
          {filteredRows.map((row) => (
            <MissionControlCard
              key={row.bot_id}
              row={row}
              stale={stale}
              focused={focusedBotId === row.bot_id}
              cardRef={(element) => {
                if (element) rowRefs.current.set(row.bot_id, element);
                else rowRefs.current.delete(row.bot_id);
              }}
            />
          ))}
        </div>
      ) : null}

      {hasNextPage ? (
        <div className="mt-4 flex justify-center">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void fetchNextPage()}
            disabled={isFetchingNextPage}
            data-testid="mission-control-load-more"
          >
            {isFetchingNextPage ? (
              <Loader2Icon aria-hidden="true" className="size-3.5 animate-spin" />
            ) : null}
            Load more bots
          </Button>
        </div>
      ) : null}

      <footer className="mt-6 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
        <span>Progress counts appear only when a run reports steps.</span>
        <span>Spend shows Unknown until pricing is available.</span>
        <span>Approvals open the existing approval flow.</span>
      </footer>
    </PageScroll>
  );
}
