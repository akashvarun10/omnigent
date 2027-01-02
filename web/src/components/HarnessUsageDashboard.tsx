import { useCallback, useEffect, useRef, useState } from "react";
import AntigravityColor from "@lobehub/icons/es/Antigravity/components/Color";
import {
  ActivityIcon,
  AlertTriangleIcon,
  ClockIcon,
  RefreshCwIcon,
  ShieldAlertIcon,
  TimerResetIcon,
} from "lucide-react";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { Button } from "@/components/ui/button";
import {
  fetchHarnessUsage,
  type BotBudgetStatus,
  type HarnessId,
  type HarnessUsageEntry,
  type HarnessUsageResponse,
  type RateLimitStatus,
  type RollingWindowUsage,
} from "@/lib/harnessUsageApi";
import { formatSessionCostUsd } from "@/lib/formatCost";
import {
  cancelAutoContinue,
  computeDefaultResumeAtMs,
  DEFAULT_AUTO_CONTINUE_PROMPT,
  formatCountdown,
  loadAutoContinueSchedules,
  scheduleAutoContinue,
  tryCancelSessionTimer,
  tryCreateSessionTimer,
  type QuotaAutoContinueEntry,
  type QuotaAutoContinueMap,
} from "@/lib/quotaAutoContinue";
import { cn } from "@/lib/utils";
import type { SettingsEntry } from "@/pages/settings/search/catalog/types";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";

const STATUS_META: Record<
  RateLimitStatus,
  {
    label: string;
    pillClassName: string;
    dotClassName: string;
    barClassName: string;
  }
> = {
  ok: {
    label: "Healthy",
    pillClassName:
      "border-emerald-500/25 bg-emerald-500/12 text-emerald-700 dark:border-emerald-500/30 dark:bg-emerald-500/15 dark:text-emerald-300",
    dotClassName: "bg-emerald-500 dark:bg-emerald-400",
    barClassName: "bg-primary",
  },
  approaching: {
    label: "Near limit",
    pillClassName:
      "border-amber-500/25 bg-amber-500/12 text-amber-700 dark:border-amber-500/30 dark:bg-amber-500/15 dark:text-amber-300",
    dotClassName: "bg-amber-500 dark:bg-amber-400",
    barClassName: "bg-amber-500",
  },
  rate_limited: {
    label: "Rate limited",
    pillClassName:
      "border-destructive/30 bg-destructive/12 text-destructive dark:border-destructive/35 dark:bg-destructive/20 dark:text-red-300",
    dotClassName: "bg-destructive",
    barClassName: "bg-destructive",
  },
};

function HarnessBrandIcon({ harness }: { harness: HarnessId }) {
  if (harness === "antigravity") {
    return <AntigravityColor size={20} className="shrink-0" />;
  }
  const agentMap: Record<Exclude<HarnessId, "antigravity">, { name: string; harness: string }> = {
    codex: { name: "codex-native-ui", harness: "codex-native" },
    claude: { name: "claude-native-ui", harness: "claude-native" },
    pi: { name: "pi-native-ui", harness: "pi-native" },
  };
  return <ComposerAgentIcon agent={agentMap[harness]} className="size-5 shrink-0" />;
}

function formatTokens(tokens: number): string {
  if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(1)}M`;
  if (tokens >= 1_000) return `${(tokens / 1_000).toFixed(1)}k`;
  return String(tokens);
}

function formatResetCountdown(resetsAt: number | null, nowSec: number): string | null {
  if (resetsAt == null) return null;
  const delta = resetsAt - nowSec;
  if (delta <= 0) return "Resetting soon";
  const totalMinutes = Math.ceil(delta / 60);
  if (totalMinutes < 60) return `Resets in ${totalMinutes}m`;
  const hours = Math.floor(totalMinutes / 60);
  const mins = totalMinutes % 60;
  if (hours < 24) return mins > 0 ? `Resets in ${hours}h ${mins}m` : `Resets in ${hours}h`;
  const days = Math.floor(hours / 24);
  const remHours = hours % 24;
  return remHours > 0 ? `Resets in ${days}d ${remHours}h` : `Resets in ${days}d`;
}

function barFillClass(pct: number, status: RateLimitStatus): string {
  if (status === "rate_limited" || pct >= 100) return STATUS_META.rate_limited.barClassName;
  if (status === "approaching" || pct >= 70) return STATUS_META.approaching.barClassName;
  return STATUS_META.ok.barClassName;
}

function WindowMeter({
  harnessName,
  windowData,
  status,
  nowSec,
  testId,
}: {
  harnessName: string;
  windowData: RollingWindowUsage;
  status: RateLimitStatus;
  nowSec: number;
  testId: string;
}) {
  const pct = Math.max(0, Math.min(100, windowData.utilization_pct ?? 0));
  const countdown = formatResetCountdown(windowData.resets_at, nowSec);
  const countLabel =
    windowData.session_limit !== null
      ? `${windowData.sessions_used} / ${windowData.session_limit} sessions`
      : `${windowData.sessions_used} sessions`;

  return (
    <div className="flex flex-col gap-1.5" data-testid={testId}>
      <div className="flex items-center justify-between gap-2 text-xs">
        <span className="font-medium text-foreground">{windowData.label}</span>
        <span className="tabular-nums text-muted-foreground">
          {countLabel}
          {windowData.utilization_pct !== null && ` (${Math.round(pct)}%)`}
        </span>
      </div>
      <div
        role="progressbar"
        aria-label={`${harnessName} ${windowData.label}`}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(pct)}
        className="h-2 w-full overflow-hidden rounded-full bg-muted"
      >
        <div
          className={cn(
            "h-full rounded-full transition-[width] duration-300",
            barFillClass(pct, status),
          )}
          style={{ width: `${pct}%` }}
        />
      </div>
      <div className="flex items-start justify-between gap-2 text-[11px] leading-snug text-muted-foreground">
        <span className="line-clamp-2">{windowData.reset_note}</span>
        {countdown && (
          <span className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap font-medium text-foreground/80">
            <ClockIcon className="size-3" aria-hidden="true" />
            {countdown}
          </span>
        )}
      </div>
    </div>
  );
}

function HarnessCard({
  entry,
  nowSec,
  nowMs,
  scheduled,
  onScheduleAutoContinue,
  onCancelAutoContinue,
}: {
  entry: HarnessUsageEntry;
  nowSec: number;
  nowMs: number;
  scheduled?: QuotaAutoContinueEntry;
  onScheduleAutoContinue: (harness: HarnessId, resumeAtMs: number) => void;
  onCancelAutoContinue: (harness: HarnessId) => void;
}) {
  const statusMeta = STATUS_META[entry.rate_limit_status];
  const concurrencyLabel =
    entry.concurrency_limit !== null
      ? `${entry.active_sessions} / ${entry.concurrency_limit} active`
      : `${entry.active_sessions} active`;

  return (
    <article
      data-testid={`harness-usage-card-${entry.harness}`}
      className="flex flex-col justify-between gap-4 rounded-xl border border-border bg-card p-4 shadow-xs transition-colors"
    >
      <div className="flex flex-col gap-4">
        <div className="flex items-start justify-between gap-3">
          <div className="flex min-w-0 items-center gap-3">
            <div className="flex size-10 shrink-0 items-center justify-center rounded-lg border border-border bg-muted/40">
              <HarnessBrandIcon harness={entry.harness} />
            </div>
            <div className="min-w-0">
              <h3 className="truncate text-sm font-semibold text-foreground">
                {entry.display_name}
              </h3>
              <p className="truncate text-xs text-muted-foreground">{entry.native_harness}</p>
            </div>
          </div>

          <span
            data-testid={`harness-status-pill-${entry.harness}`}
            className={cn(
              "inline-flex shrink-0 items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-medium",
              statusMeta.pillClassName,
            )}
          >
            <span className={cn("size-1.5 rounded-full", statusMeta.dotClassName)} aria-hidden />
            {statusMeta.label}
          </span>
        </div>

        <div className="grid grid-cols-3 gap-2 rounded-lg border border-border/80 bg-muted/30 px-3 py-2 text-xs">
          <div className="flex flex-col gap-0.5">
            <span className="text-[11px] text-muted-foreground">Concurrency</span>
            <span
              className="font-medium tabular-nums text-foreground"
              data-testid={`harness-concurrency-${entry.harness}`}
            >
              {concurrencyLabel}
            </span>
          </div>
          <div className="flex flex-col gap-0.5">
            <span className="text-[11px] text-muted-foreground">5h tokens</span>
            <span className="font-medium tabular-nums text-foreground">
              {formatTokens(entry.tokens_5h)}
            </span>
          </div>
          <div className="flex flex-col gap-0.5">
            <span className="text-[11px] text-muted-foreground">7d spend</span>
            <span className="font-medium tabular-nums text-foreground">
              {formatSessionCostUsd(entry.cost_7d_usd)}
            </span>
          </div>
        </div>

        <div className="flex flex-col gap-3.5">
          <WindowMeter
            harnessName={entry.display_name}
            windowData={entry.window_5h}
            status={entry.rate_limit_status}
            nowSec={nowSec}
            testId={`harness-window-5h-${entry.harness}`}
          />
          <WindowMeter
            harnessName={entry.display_name}
            windowData={entry.window_7d}
            status={entry.rate_limit_status}
            nowSec={nowSec}
            testId={`harness-window-7d-${entry.harness}`}
          />
        </div>
      </div>

      <div
        className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border/80 bg-muted/25 px-3 py-2 text-xs"
        data-testid={`quota-autocontinue-row-${entry.harness}`}
      >
        <div className="flex min-w-0 items-center gap-1.5 text-muted-foreground">
          <TimerResetIcon className="size-3.5 shrink-0 text-primary" aria-hidden="true" />
          <span className="truncate font-medium text-foreground">Auto-continue on quota reset</span>
        </div>

        {scheduled ? (
          <div className="flex items-center gap-2">
            <span
              data-testid={`quota-autocontinue-countdown-${entry.harness}`}
              className="inline-flex items-center gap-1 rounded-full border border-emerald-500/25 bg-emerald-500/12 px-2 py-0.5 text-[11px] font-medium tabular-nums text-emerald-700 dark:border-emerald-500/30 dark:bg-emerald-500/15 dark:text-emerald-300"
            >
              <ClockIcon className="size-3" aria-hidden="true" />
              {formatCountdown(scheduled.resumeAtMs, nowMs)}
            </span>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-6 px-2 text-[11px] text-muted-foreground hover:text-destructive"
              onClick={() => onCancelAutoContinue(entry.harness)}
              data-testid={`quota-autocontinue-cancel-${entry.harness}`}
            >
              Cancel
            </Button>
          </div>
        ) : (
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="h-6 px-2.5 text-[11px]"
            onClick={() =>
              onScheduleAutoContinue(
                entry.harness,
                computeDefaultResumeAtMs(entry.window_5h.resets_at, Date.now()),
              )
            }
            data-testid={`quota-autocontinue-schedule-${entry.harness}`}
          >
            Schedule auto-continue
          </Button>
        )}
      </div>

      <div className="flex flex-col gap-1.5 border-t border-border/70 pt-3 text-[11px] leading-relaxed text-muted-foreground">
        <p className="text-foreground/85">{entry.plan_tiers_summary}</p>
        <p>{entry.rate_limit_mechanism}</p>
        {entry.rate_limited_sessions_5h > 0 && (
          <p className="inline-flex items-center gap-1 font-medium text-destructive">
            <ShieldAlertIcon className="size-3.5 shrink-0" aria-hidden="true" />
            {entry.rate_limited_sessions_5h} rate-limited session
            {entry.rate_limited_sessions_5h === 1 ? "" : "s"} in the last 5h
          </p>
        )}
      </div>
    </article>
  );
}

function BotBudgetCard({ budget }: { budget: BotBudgetStatus }) {
  const costLimit = budget.effective_daily_cost_limit_usd;
  const tokenLimit = budget.effective_daily_token_limit;
  const costPct = Math.max(0, Math.min(100, budget.cost_utilization_pct ?? 0));
  const tokenPct = Math.max(0, Math.min(100, budget.token_utilization_pct ?? 0));
  const statusTone = budget.would_block
    ? "border-destructive/30 bg-destructive/12 text-destructive dark:border-destructive/35 dark:bg-destructive/20 dark:text-red-300"
    : "border-emerald-500/25 bg-emerald-500/12 text-emerald-700 dark:border-emerald-500/30 dark:bg-emerald-500/15 dark:text-emerald-300";
  const resetLabel = budget.resets_at ? new Date(budget.resets_at * 1000).toLocaleString() : "—";

  return (
    <article
      data-testid={`bot-budget-card-${budget.bot_id}`}
      className="flex flex-col gap-3 rounded-xl border border-border bg-card p-4 text-xs shadow-xs"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <h3 className="truncate text-sm font-semibold text-foreground">{budget.name}</h3>
          <p className="truncate text-[11px] text-muted-foreground">
            {budget.slug || budget.bot_id} · {budget.period_day} ({budget.reset_timezone})
          </p>
        </div>
        <div className="flex items-center gap-2">
          <span className="rounded-full border border-border bg-muted/40 px-2 py-0.5 text-[11px] font-medium text-muted-foreground">
            {budget.effective_mode === "enforce" ? "Enforced" : "Report only"}
          </span>
          {budget.would_block && (
            <span
              className={cn("rounded-full border px-2 py-0.5 text-[11px] font-medium", statusTone)}
            >
              At limit
            </span>
          )}
        </div>
      </div>

      <div className="grid gap-3 sm:grid-cols-2">
        <div className="flex flex-col gap-1.5">
          <div className="flex items-center justify-between gap-2">
            <span className="font-medium text-foreground">Daily spend</span>
            <span className="tabular-nums text-muted-foreground">
              {formatSessionCostUsd(budget.daily_cost_usd)}
              {costLimit !== null ? ` / ${formatSessionCostUsd(costLimit)}` : " · no cap"}
            </span>
          </div>
          {costLimit !== null && (
            <div
              role="progressbar"
              aria-label={`${budget.name} daily spend`}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={Math.round(costPct)}
              className="h-2 w-full overflow-hidden rounded-full bg-muted"
            >
              <div
                className={cn(
                  "h-full rounded-full transition-[width] duration-300",
                  budget.would_block ? "bg-destructive" : "bg-primary",
                )}
                style={{ width: `${costPct}%` }}
              />
            </div>
          )}
        </div>
        <div className="flex flex-col gap-1.5">
          <div className="flex items-center justify-between gap-2">
            <span className="font-medium text-foreground">Daily tokens</span>
            <span className="tabular-nums text-muted-foreground">
              {formatTokens(budget.daily_tokens)}
              {tokenLimit !== null ? ` / ${formatTokens(tokenLimit)}` : " · no cap"}
            </span>
          </div>
          {tokenLimit !== null && (
            <div
              role="progressbar"
              aria-label={`${budget.name} daily tokens`}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={Math.round(tokenPct)}
              className="h-2 w-full overflow-hidden rounded-full bg-muted"
            >
              <div
                className={cn(
                  "h-full rounded-full transition-[width] duration-300",
                  budget.would_block ? "bg-destructive" : "bg-primary",
                )}
                style={{ width: `${tokenPct}%` }}
              />
            </div>
          )}
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
        <span className="inline-flex items-center gap-1">
          <ClockIcon className="size-3" aria-hidden="true" />
          Resets {resetLabel}
        </span>
        <span>
          Billed {formatSessionCostUsd(budget.value_totals.billed_cost_usd)} · Estimated{" "}
          {formatSessionCostUsd(budget.value_totals.estimated_cost_usd)}
          {budget.value_totals.unknown_cost_count > 0 &&
            ` · ${budget.value_totals.unknown_cost_count} unknown-priced`}
        </span>
        {(budget.reserved_cost_usd > 0 || budget.reserved_tokens > 0) && (
          <span>
            Reserved {formatSessionCostUsd(budget.reserved_cost_usd)} /{" "}
            {formatTokens(budget.reserved_tokens)}
          </span>
        )}
      </div>

      {budget.task_breakdown.length > 0 && (
        <div className="flex flex-col gap-1 rounded-lg border border-border/80 bg-muted/25 p-2.5">
          <span className="font-medium text-foreground">Per-task breakdown</span>
          {budget.task_breakdown.map((task) => (
            <div
              key={task.task_id ?? "manual"}
              data-testid={`bot-budget-task-${budget.bot_id}-${task.task_id ?? "manual"}`}
              className="flex items-center justify-between gap-2 text-[11px] text-muted-foreground"
            >
              <span className="truncate font-mono">{task.task_id ?? "manual / unattributed"}</span>
              <span className="shrink-0 tabular-nums text-foreground">
                {formatSessionCostUsd(task.cost_usd)} · {formatTokens(task.tokens)} tokens
              </span>
            </div>
          ))}
        </div>
      )}

      {budget.warning_history.length > 0 && (
        <div className="flex flex-col gap-1">
          <span className="font-medium text-foreground">Warning history</span>
          {budget.warning_history.map((warning) => (
            <div
              key={warning.id}
              data-testid={`bot-budget-warning-${budget.bot_id}`}
              className="flex items-center justify-between gap-2 text-[11px] text-amber-700 dark:text-amber-300"
            >
              <span>
                {warning.metric === "cost"
                  ? `Spend ${formatSessionCostUsd(warning.observed_value)} crossed ${formatSessionCostUsd(warning.threshold_value)}`
                  : `Tokens ${formatTokens(warning.observed_value)} crossed ${formatTokens(warning.threshold_value)}`}
              </span>
              <span className="shrink-0 tabular-nums text-muted-foreground">
                {new Date(warning.created_at * 1000).toLocaleTimeString()}
              </span>
            </div>
          ))}
        </div>
      )}

      {budget.overrides.length > 0 && (
        <div className="flex flex-col gap-1">
          <span className="font-medium text-foreground">Overrides</span>
          {budget.overrides.map((override) => {
            const active = override.expires_at === null || override.expires_at * 1000 > Date.now();
            return (
              <div
                key={override.id}
                data-testid={`bot-budget-override-${budget.bot_id}`}
                className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted-foreground"
              >
                <span>
                  {override.task_id ? `Task ${override.task_id}` : "Bot-wide"}
                  {override.daily_cost_limit_usd !== null &&
                    ` · ${formatSessionCostUsd(override.daily_cost_limit_usd)}/day`}
                  {override.daily_token_limit !== null &&
                    ` · ${formatTokens(override.daily_token_limit)} tokens/day`}
                  {override.reason && ` · ${override.reason}`}
                </span>
                <span className={active ? "text-emerald-700 dark:text-emerald-300" : ""}>
                  {active
                    ? override.expires_at
                      ? `until ${new Date(override.expires_at * 1000).toLocaleString()}`
                      : "active"
                    : "expired"}
                </span>
              </div>
            );
          })}
        </div>
      )}
    </article>
  );
}

function BotBudgetsPanel({ budgets }: { budgets: BotBudgetStatus[] }) {
  if (budgets.length === 0) return null;
  return (
    <section data-testid="bot-budgets-panel" className="flex flex-col gap-3">
      <div className="flex flex-col gap-1">
        <h2 className="text-sm font-semibold text-foreground">Bot budgets</h2>
        <p className="text-xs text-muted-foreground">
          Daily spend and token ceilings, per-task breakdown, reset time, warnings, and temporary
          overrides. Limits default to report-only until enforced.
        </p>
      </div>
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        {budgets.map((budget) => (
          <BotBudgetCard key={budget.bot_id} budget={budget} />
        ))}
      </div>
    </section>
  );
}

function LoadingSkeleton() {
  return (
    <div
      aria-busy="true"
      aria-label="Loading harness usage and rate limits"
      data-testid="harness-usage-loading"
      className="grid grid-cols-1 gap-4 md:grid-cols-2"
    >
      {[0, 1, 2, 3].map((idx) => (
        <div
          key={idx}
          className="flex h-64 animate-pulse flex-col justify-between rounded-xl border border-border bg-card p-4"
        >
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-3">
              <div className="size-10 rounded-lg bg-muted" />
              <div className="flex flex-col gap-1.5">
                <div className="h-4 w-24 rounded bg-muted" />
                <div className="h-3 w-16 rounded bg-muted" />
              </div>
            </div>
            <div className="h-5 w-16 rounded-full bg-muted" />
          </div>
          <div className="h-10 rounded-lg bg-muted/70" />
          <div className="flex flex-col gap-2">
            <div className="h-2 w-full rounded-full bg-muted" />
            <div className="h-2 w-full rounded-full bg-muted" />
          </div>
          <div className="h-8 rounded bg-muted/60" />
        </div>
      ))}
    </div>
  );
}

export function HarnessUsageDashboard({ entry }: { entry?: SettingsEntry }) {
  const [data, setData] = useState<HarnessUsageResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [schedules, setSchedules] = useState<QuotaAutoContinueMap>(() =>
    loadAutoContinueSchedules(),
  );
  const [nowMs, setNowMs] = useState(() => Date.now());
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const hasActiveSchedules = Object.keys(schedules).length > 0;
  useEffect(() => {
    if (!hasActiveSchedules) return;
    const timer = window.setInterval(() => {
      setNowMs(Date.now());
    }, 30_000);
    return () => window.clearInterval(timer);
  }, [hasActiveSchedules]);

  const handleScheduleAutoContinue = useCallback(
    (harness: HarnessId, resumeAtMs: number, sessionId?: string) => {
      const now = Date.now();
      const trimmedSessionId = sessionId?.trim() || undefined;
      const saved = scheduleAutoContinue(
        {
          harness,
          resumeAtMs,
          prompt: DEFAULT_AUTO_CONTINUE_PROMPT,
          ...(trimmedSessionId ? { sessionId: trimmedSessionId } : {}),
        },
        now,
      );
      setSchedules((prev) => ({ ...prev, [harness]: saved }));
      setNowMs(now);

      if (trimmedSessionId) {
        void tryCreateSessionTimer(trimmedSessionId, saved.resumeAtMs, saved.prompt, now).then(
          (timer) => {
            if (!timer) return;
            const current = loadAutoContinueSchedules()[harness];
            if (
              !current ||
              current.createdAtMs !== saved.createdAtMs ||
              current.sessionId !== trimmedSessionId
            ) {
              void tryCancelSessionTimer(trimmedSessionId, timer.timerId);
              return;
            }
            const withTimer = scheduleAutoContinue(
              {
                harness,
                resumeAtMs: current.resumeAtMs,
                prompt: current.prompt,
                sessionId: current.sessionId,
                timerId: timer.timerId,
                createdAtMs: current.createdAtMs,
              },
              now,
            );
            if (mountedRef.current) {
              setSchedules((prev) => ({ ...prev, [harness]: withTimer }));
            }
          },
        );
      }
    },
    [],
  );

  const handleCancelAutoContinue = useCallback((harness: HarnessId) => {
    const existing = loadAutoContinueSchedules()[harness];
    if (existing?.sessionId && existing?.timerId) {
      void tryCancelSessionTimer(existing.sessionId, existing.timerId);
    }
    const updated = cancelAutoContinue(harness);
    setSchedules(updated);
  }, []);

  const load = useCallback(async (isManualRefresh: boolean) => {
    if (isManualRefresh) setRefreshing(true);
    else setLoading(true);
    setError(null);
    try {
      const next = await fetchHarnessUsage();
      if (!mountedRef.current) return;
      setData(next);
    } catch (err) {
      if (!mountedRef.current) return;
      setError(err instanceof Error ? err.message : "Failed to load harness usage.");
    } finally {
      if (mountedRef.current) {
        setLoading(false);
        setRefreshing(false);
      }
    }
  }, []);

  useEffect(() => {
    void load(false);
  }, [load]);

  const usageEntry = entry as
    (SettingsEntry & { parts: { refresh: string; retry: string } }) | undefined;
  const refreshProps = usageEntry ? settingsControlProps(usageEntry, "refresh") : {};
  const retryProps = usageEntry ? settingsControlProps(usageEntry, "retry") : {};

  const harnesses = data?.harnesses ?? [];
  const totalActive = harnesses.reduce((sum, h) => sum + h.active_sessions, 0);
  const total5h = harnesses.reduce((sum, h) => sum + h.sessions_5h, 0);
  const total7dCost = harnesses.reduce((sum, h) => sum + h.cost_7d_usd, 0);
  const hasAnySession = harnesses.some((h) => h.total_sessions > 0);
  const nowSec = data?.generated_at ?? Math.floor(Date.now() / 1000);

  return (
    <div className="flex flex-col gap-4" data-testid="harness-usage-dashboard">
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-border bg-card px-4 py-3">
        <div className="flex flex-wrap items-center gap-4 text-xs text-muted-foreground">
          <span className="inline-flex items-center gap-1.5 font-medium text-foreground">
            <ActivityIcon className="size-3.5 text-primary" aria-hidden="true" />
            <span data-testid="harness-usage-total-active">{totalActive} active</span>
          </span>
          <span className="tabular-nums">{total5h} sessions (5h)</span>
          <span className="tabular-nums">{formatSessionCostUsd(total7dCost)} (7d spend)</span>
        </div>

        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={loading || refreshing}
          onClick={() => void load(true)}
          data-testid="harness-usage-refresh"
          {...refreshProps}
        >
          <RefreshCwIcon
            className={cn("size-3.5", refreshing && "animate-spin")}
            aria-hidden="true"
          />
          {refreshing ? "Refreshing…" : "Refresh"}
        </Button>
      </div>

      {loading && !data && <LoadingSkeleton />}

      {error && (
        <div
          role="alert"
          data-testid="harness-usage-error"
          className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-destructive/40 bg-destructive/10 px-4 py-3 text-sm text-destructive"
        >
          <div className="flex items-start gap-2">
            <AlertTriangleIcon className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
            <div className="flex flex-col gap-0.5">
              <span>{error}</span>
              {/\b404\b/.test(error) && (
                <span className="text-xs text-destructive/85">
                  The connected Omnigent server does not expose <code>GET /v1/harness-usage</code>{" "}
                  yet. Start or reinstall the backend from your fork and restart it to see live
                  usage &amp; limits.
                </span>
              )}
            </div>
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void load(true)}
            data-testid="harness-usage-retry"
            {...retryProps}
          >
            Retry
          </Button>
        </div>
      )}

      {!loading && !error && data && harnesses.length === 0 && (
        <div
          data-testid="harness-usage-empty"
          className="rounded-xl border border-border bg-card px-4 py-8 text-center text-sm text-muted-foreground"
        >
          No harness usage telemetry available yet.
        </div>
      )}

      {data && harnesses.length > 0 && (
        <>
          {!hasAnySession && (
            <p
              data-testid="harness-usage-zero-notice"
              className="rounded-lg border border-border/80 bg-muted/30 px-3.5 py-2.5 text-xs text-muted-foreground"
            >
              No Omnigent sessions recorded yet — live concurrency, 5-hour rolling bars, and 7-day
              usage will populate as you run Codex, Claude Code, Antigravity, or Pi sessions.
            </p>
          )}
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
            {harnesses.map((item) => (
              <HarnessCard
                key={item.harness}
                entry={item}
                nowSec={nowSec}
                nowMs={nowMs}
                scheduled={schedules[item.harness]}
                onScheduleAutoContinue={handleScheduleAutoContinue}
                onCancelAutoContinue={handleCancelAutoContinue}
              />
            ))}
          </div>
        </>
      )}

      {data && <BotBudgetsPanel budgets={data.bot_budgets ?? []} />}
    </div>
  );
}
