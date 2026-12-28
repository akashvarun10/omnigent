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

export interface HarnessUsageResponse {
  generated_at: number;
  harnesses: HarnessUsageEntry[];
}

export async function fetchHarnessUsage(): Promise<HarnessUsageResponse> {
  const res = await authenticatedFetch("/v1/harness-usage");
  if (!res.ok) throw new Error(`Harness usage fetch failed: ${res.status}`);
  return (await res.json()) as HarnessUsageResponse;
}
