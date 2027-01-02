import {
  AlertTriangleIcon,
  ArrowUpRightIcon,
  CheckCircle2Icon,
  CircleDashedIcon,
  ClockIcon,
  RadioTowerIcon,
} from "lucide-react";
import { BotAvatar } from "@/components/bots/BotAvatar";
import { Badge } from "@/components/ui/badge";
import type { BotLiveStatus } from "@/lib/botsApi";
import type { MissionControlBotActivity, MissionControlState } from "@/lib/missionControlApi";
import { relativeTime } from "@/lib/relativeTime";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";

const STATE_COPY: Record<MissionControlState, string> = {
  needs_attention: "Needs attention",
  working: "Working",
  offline: "Offline",
  idle: "Idle",
};

const STATE_STYLES: Record<MissionControlState, string> = {
  needs_attention: "border-destructive/30 bg-destructive/10 text-destructive",
  working: "border-brand-accent/30 bg-brand-accent/10 text-brand-accent",
  offline: "border-border bg-muted text-muted-foreground",
  idle: "border-border bg-card text-muted-foreground",
};

function avatarStatusFor(row: MissionControlBotActivity): BotLiveStatus {
  if (row.state === "working") return "working";
  if (row.state === "needs_attention") {
    return row.failed_run || row.blocked_reason ? "blocked" : "waiting";
  }
  return "idle";
}

function relativeFromSeconds(timestamp: number | null | undefined): string {
  if (!timestamp || !Number.isFinite(timestamp)) return "";
  const relative = relativeTime(timestamp * 1000);
  return relative === "now" ? "just now" : `${relative} ago`;
}

function costLabel(row: MissionControlBotActivity): string {
  const usage = row.usage;
  const known =
    usage?.cost_known ??
    row.cost_known ??
    (typeof row.cost_usd === "number" && Number.isFinite(row.cost_usd));
  const value = usage?.cost_usd ?? row.cost_usd;
  if (!known || typeof value !== "number" || !Number.isFinite(value)) return "Unknown";
  return new Intl.NumberFormat(undefined, {
    style: "currency",
    currency: "USD",
    maximumFractionDigits: value >= 1 ? 2 : 4,
  }).format(value);
}

function StateIcon({ state }: { state: MissionControlState }) {
  if (state === "needs_attention")
    return <AlertTriangleIcon aria-hidden="true" className="size-3.5" />;
  if (state === "working") return <RadioTowerIcon aria-hidden="true" className="size-3.5" />;
  if (state === "offline") return <CircleDashedIcon aria-hidden="true" className="size-3.5" />;
  return <CheckCircle2Icon aria-hidden="true" className="size-3.5" />;
}

export interface MissionControlCardProps {
  row: MissionControlBotActivity;
  focused?: boolean;
  stale?: boolean;
  cardRef?: (element: HTMLElement | null) => void;
}

export function MissionControlCard({
  row,
  focused = false,
  stale = false,
  cardRef,
}: MissionControlCardProps) {
  const threadLink = row.thread_link ?? row.links?.thread ?? null;
  const approvalLink =
    row.approval_link ?? row.links?.approval ?? (row.pending_approval_count > 0 ? "/inbox" : null);
  const failedLink =
    row.failed_run_link ?? row.links?.failed_run ?? (row.failed_run ? threadLink : null);
  const blockedReason =
    row.blocked_reason ??
    (row.approval && row.pending_approval_count > 0
      ? row.approval.prompt || "Approval required"
      : null) ??
    (row.failed_run ? "Failed run" : null);
  const activeThread = row.active_thread;
  const nested = activeThread?.is_nested === true;
  const progress = row.progress;
  const role = row.role ?? row.runtime?.role ?? row.title;
  const activeModel = row.active_model ?? row.runtime?.model ?? null;
  const harness = row.harness ?? row.runtime?.harness ?? null;
  const lastEvent = row.last_event;
  const lastEventAt = lastEvent?.at ?? row.last_event_at;
  const usageAt = row.usage_updated_at ?? row.usage?.updated_at ?? row.usage_timestamp;
  const botLink = row.bot_link ?? row.links?.bot ?? `/bots/${row.slug || row.bot_id}`;

  return (
    <article
      ref={cardRef}
      tabIndex={-1}
      aria-label={`${row.name} — ${STATE_COPY[row.state]}`}
      data-testid={`mission-control-bot-${row.slug || row.bot_id}`}
      data-state={row.state}
      data-focused={focused || undefined}
      data-stale={stale || undefined}
      className={cn(
        "scroll-mt-4 rounded-xl border border-border bg-card p-3 shadow-xs outline-none transition-colors sm:p-4",
        "focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/40",
        focused && "border-ring ring-2 ring-ring/40",
        stale && "opacity-80",
        row.state === "needs_attention" && "border-destructive/30",
      )}
    >
      <div className="flex min-w-0 flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="flex min-w-0 items-start gap-2.5">
          <BotAvatar
            seed={row.avatar_seed}
            name={row.name}
            status={avatarStatusFor(row)}
            harness={harness}
            size={36}
          />
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-1.5">
              <Link
                to={botLink}
                className="truncate text-sm font-semibold text-foreground hover:underline"
                data-testid={`mission-control-bot-link-${row.slug || row.bot_id}`}
              >
                {row.name}
              </Link>
              <span
                data-testid={`mission-control-role-${row.slug || row.bot_id}`}
                className="truncate rounded-full border border-border bg-background px-2 py-0.5 text-[11px] text-muted-foreground"
              >
                {role}
              </span>
              {row.is_primary && role !== "Chief of Staff" && (
                <Badge variant="secondary" className="h-4 px-1.5 text-[10px]">
                  Chief of Staff
                </Badge>
              )}
              {nested && (
                <Badge variant="outline" className="h-4 px-1.5 text-[10px]">
                  Nested task
                </Badge>
              )}
            </div>
            <div className="mt-1 flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
              <span
                data-testid={`mission-control-model-${row.slug || row.bot_id}`}
                className="truncate"
              >
                {activeModel ? activeModel : "Model unknown"}
              </span>
              <span aria-hidden="true">·</span>
              <span className="truncate">{harness ?? "Runtime unknown"}</span>
              {row.host_name || row.host_id ? (
                <>
                  <span aria-hidden="true">·</span>
                  <span className="truncate" title={row.host_id ?? undefined}>
                    {row.host_name ?? row.host_id}
                    {row.host_online === false ? " (offline)" : ""}
                  </span>
                </>
              ) : null}
            </div>
          </div>
        </div>
        <span
          data-testid={`mission-control-state-${row.slug || row.bot_id}`}
          className={cn(
            "inline-flex h-6 shrink-0 items-center gap-1 self-start rounded-full border px-2 text-[11px] font-medium",
            STATE_STYLES[row.state],
          )}
        >
          <StateIcon state={row.state} />
          {STATE_COPY[row.state]}
        </span>
      </div>

      <div className="mt-3 flex min-w-0 flex-col gap-2 border-t border-border/70 pt-3">
        <div className="flex min-w-0 flex-wrap items-start justify-between gap-2">
          <div className="min-w-0 flex-1">
            <p
              className="truncate text-sm font-medium text-foreground"
              data-testid="mission-control-task"
            >
              {row.task || activeThread?.title || "No active task"}
            </p>
            {row.blocked_reason || blockedReason ? (
              <p
                data-testid={`mission-control-blocked-reason-${row.slug || row.bot_id}`}
                className="mt-1 flex items-start gap-1.5 text-xs text-destructive"
              >
                <AlertTriangleIcon aria-hidden="true" className="mt-0.5 size-3.5 shrink-0" />
                <span className="min-w-0 break-words">{row.blocked_reason || blockedReason}</span>
              </p>
            ) : null}
            {lastEvent ? (
              <p className="mt-1 truncate text-[11px] text-muted-foreground">
                Last event: {lastEvent.summary || lastEvent.type}
                {lastEventAt ? ` · ${relativeFromSeconds(lastEventAt)}` : ""}
              </p>
            ) : null}
          </div>
          <div className="flex shrink-0 flex-wrap items-center gap-1.5">
            {threadLink ? (
              <Link
                to={threadLink}
                data-testid={`mission-control-thread-link-${row.slug || row.bot_id}`}
                className="inline-flex h-6 items-center gap-1 rounded-md border border-border bg-background px-2 text-[11px] font-medium text-foreground hover:bg-muted"
              >
                Open thread
                <ArrowUpRightIcon aria-hidden="true" className="size-3" />
              </Link>
            ) : null}
            {approvalLink && (row.pending_approval_count > 0 || row.approval_link) ? (
              <Link
                to={approvalLink}
                data-testid={`mission-control-approval-link-${row.slug || row.bot_id}`}
                className="inline-flex h-6 items-center gap-1 rounded-md border border-destructive/30 bg-destructive/10 px-2 text-[11px] font-medium text-destructive hover:bg-destructive/15"
              >
                Review approval
                <ArrowUpRightIcon aria-hidden="true" className="size-3" />
              </Link>
            ) : null}
            {failedLink && row.failed_run ? (
              <Link
                to={failedLink}
                data-testid={`mission-control-failed-run-link-${row.slug || row.bot_id}`}
                className="inline-flex h-6 items-center gap-1 rounded-md border border-destructive/30 bg-destructive/10 px-2 text-[11px] font-medium text-destructive hover:bg-destructive/15"
              >
                Open failed run
                <ArrowUpRightIcon aria-hidden="true" className="size-3" />
              </Link>
            ) : null}
          </div>
        </div>

        {progress ? (
          <div
            data-testid={`mission-control-progress-${row.slug || row.bot_id}`}
            className="flex min-w-0 items-center gap-2 text-[11px] text-muted-foreground"
          >
            <div className="h-1.5 min-w-16 flex-1 overflow-hidden rounded-full bg-muted">
              <div
                className="h-full rounded-full bg-brand-accent transition-[width]"
                style={{
                  width: `${Math.min(100, Math.round((progress.completed / progress.total) * 100))}%`,
                }}
              />
            </div>
            <span className="shrink-0 tabular-nums">
              {progress.completed}/{progress.total} steps
            </span>
          </div>
        ) : null}

        <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
          <span className="inline-flex items-center gap-1" data-testid="mission-control-cost">
            <span>Cost:</span>
            <span
              data-testid={`mission-control-cost-${row.slug || row.bot_id}`}
              className={cn(costLabel(row) === "Unknown" ? "italic" : "tabular-nums")}
            >
              {costLabel(row)}
            </span>
          </span>
          {usageAt ? (
            <span className="inline-flex items-center gap-1">
              <ClockIcon aria-hidden="true" className="size-3" />
              Usage {relativeFromSeconds(usageAt)}
            </span>
          ) : null}
          {row.pending_approval_count > 0 ? (
            <span data-testid={`mission-control-pending-${row.slug || row.bot_id}`}>
              {row.pending_approval_count} pending{" "}
              {row.pending_approval_count === 1 ? "approval" : "approvals"}
            </span>
          ) : null}
          {activeThread?.id && activeThread.parent_thread_id ? (
            <Link
              to={`/c/${activeThread.parent_thread_id}`}
              className="inline-flex items-center gap-1 hover:text-foreground hover:underline"
            >
              Parent thread
            </Link>
          ) : null}
          {row.updated_at ? (
            <span className="ml-auto shrink-0">Updated {relativeFromSeconds(row.updated_at)}</span>
          ) : null}
        </div>
      </div>
    </article>
  );
}
