import { authenticatedFetch } from "./identity";

export type HarnessId = "codex" | "claude" | "antigravity" | "pi";
export type RateLimitStatus = "ok" | "approaching" | "rate_limited";

export interface RollingWindowUsage {
  window_hours: number;
  label: string;
  sessions_used: number;
  session_limit: number | null;
  utilization_pct: number | null;
  tokens_used: number;
  cost_usd: number;
  resets_at: number | null;
  reset_note: string;
}

export interface HarnessUsageEntry {
  harness: HarnessId;
  display_name: string;
  native_harness: string;
  active_sessions: number;
  concurrency_limit: number | null;
  total_sessions: number;
  sessions_5h: number;
  sessions_7d: number;
  failed_sessions_5h: number;
  rate_limited_sessions_5h: number;
  tokens_5h: number;
  tokens_7d: number;
  total_tokens: number;
  cost_5h_usd: number;
  cost_7d_usd: number;
  total_cost_usd: number;
  window_5h: RollingWindowUsage;
  window_7d: RollingWindowUsage;
  rate_limit_status: RateLimitStatus;
  rate_limit_mechanism: string;
  plan_tiers_summary: string;
  source_notes: string[];
}

export interface BotBudgetConfig {
  daily_cost_limit_usd: number | null;
  daily_token_limit: number | null;
  reset_timezone: string;
  warning_thresholds_pct: number[];
  mode: "report_only" | "enforce";
  fallback: {
    action: "pause" | "suggest_cheaper";
    allowed_models: string[];
  };
}

export interface BotBudgetValueTotals {
  billed_cost_usd: number;
  estimated_cost_usd: number;
  unknown_cost_count: number;
  billed_tokens: number;
  estimated_tokens: number;
  unknown_tokens: number;
  unknown_token_count: number;
  entry_count: number;
}

export interface BotBudgetTaskBreakdown {
  task_id: string | null;
  cost_usd: number;
  tokens: number;
  billed_cost_usd: number;
  estimated_cost_usd: number;
  unknown_cost_count: number;
  entry_count: number;
}

export interface BotBudgetWarningRecord {
  id: string;
  bot_id: string;
  task_id: string | null;
  day_key: string;
  metric: "cost" | "tokens";
  threshold_value: number;
  observed_value: number;
  resets_at: number;
  created_at: number;
}

export interface BotBudgetOverrideRecord {
  id: string;
  bot_id: string;
  task_id: string | null;
  daily_cost_limit_usd: number | null;
  daily_token_limit: number | null;
  reason: string;
  created_at: number;
  expires_at: number | null;
}

export interface BotBudgetStatus {
  bot_id: string;
  name: string;
  slug: string;
  config: BotBudgetConfig;
  effective_mode: "report_only" | "enforce";
  effective_daily_cost_limit_usd: number | null;
  effective_daily_token_limit: number | null;
  active_override_id: string | null;
  period_day: string;
  reset_timezone: string;
  resets_at: number;
  daily_cost_usd: number;
  daily_tokens: number;
  reserved_cost_usd: number;
  reserved_tokens: number;
  value_totals: BotBudgetValueTotals;
  cost_utilization_pct: number | null;
  token_utilization_pct: number | null;
  would_block: boolean;
  task_breakdown: BotBudgetTaskBreakdown[];
  warning_history: BotBudgetWarningRecord[];
  overrides: BotBudgetOverrideRecord[];
}

export interface HarnessUsageResponse {
  generated_at: number;
  harnesses: HarnessUsageEntry[];
  bot_budgets?: BotBudgetStatus[];
}

export async function fetchBotBudgets(): Promise<BotBudgetStatus[]> {
  const res = await authenticatedFetch("/v1/bot-budgets");
  if (!res.ok) throw new Error(`Bot budgets fetch failed: ${res.status}`);
  const body = (await res.json()) as { generated_at: number; bots: BotBudgetStatus[] };
  return body.bots;
}

export async function fetchHarnessUsage(): Promise<HarnessUsageResponse> {
  const res = await authenticatedFetch("/v1/harness-usage");
  if (!res.ok) throw new Error(`Harness usage fetch failed: ${res.status}`);
  return (await res.json()) as HarnessUsageResponse;
}
