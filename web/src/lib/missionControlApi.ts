import { apiErrorFromResponse } from "@/lib/apiError";
import { authenticatedFetch } from "@/lib/identity";

export type MissionControlState = "needs_attention" | "working" | "offline" | "idle";

export interface MissionControlLastEvent {
  type: string;
  at: number | null;
  summary: string | null;
}

export interface MissionControlProgress {
  completed: number;
  total: number;
  in_progress?: number;
  pending?: number;
}

export interface MissionControlRuntime {
  role: string;
  harness: string | null;
  model: string | null;
  active_model?: string | null;
  host_id: string | null;
  host_name: string | null;
  execution_mode?: string;
  runner_id?: string | null;
}

export interface MissionControlApproval {
  pending_count: number;
  elicitation_id: string | null;
  session_id: string | null;
  prompt: string | null;
  link: string | null;
}

export interface MissionControlLinks {
  thread: string | null;
  approval: string | null;
  failed_run: string | null;
  bot?: string | null;
}

export interface MissionControlThreadSummary {
  id: string;
  session_id?: string;
  title: string | null;
  task: string | null;
  task_summary?: string | null;
  parent_session_id?: string | null;
  parent_thread_id?: string | null;
  root_session_id?: string | null;
  is_nested?: boolean;
  kind?: string;
  sub_agent_name?: string | null;
  live_status?: string | null;
  status?: string;
  state?: MissionControlState;
  pending_approval_count?: number;
  blocked_reason?: string | null;
  last_event?: MissionControlLastEvent;
  last_event_at?: number | null;
  progress?: MissionControlProgress | null;
  cost_usd?: number | null;
  cost_known?: boolean;
  usage_updated_at?: number | null;
  thread_link?: string | null;
  links?: MissionControlLinks;
  runtime?: MissionControlRuntime;
  updated_at?: number;
  created_at?: number;
}

export interface MissionControlUsageSummary {
  cost_usd: number | null;
  total_cost_usd: number | null;
  tokens: number | null;
  total_tokens: number | null;
  updated_at: number | null;
  cost_known: boolean;
}

export interface MissionControlBotActivity {
  bot_id: string;
  id?: string;
  slug: string;
  name: string;
  title: string;
  role: string;
  avatar_seed: string;
  is_primary: boolean;
  state: MissionControlState;
  status: string;
  active_thread: MissionControlThreadSummary | null;
  active_thread_id: string | null;
  active_thread_title: string | null;
  thread_id?: string | null;
  task: string | null;
  task_summary?: string | null;
  nested_task?: MissionControlThreadSummary | null;
  nested_tasks?: MissionControlThreadSummary[];
  nested_task_count?: number;
  runtime: MissionControlRuntime;
  harness: string | null;
  resolved_harness?: string | null;
  active_model: string | null;
  model?: string | null;
  resolved_model?: string | null;
  host_id: string | null;
  host_name: string | null;
  host_online: boolean | null;
  last_event: MissionControlLastEvent | null;
  last_event_at: number | null;
  last_event_type?: string | null;
  blocked_reason: string | null;
  pending_approval_count: number;
  approval: MissionControlApproval | null;
  approval_link: string | null;
  failed_run: boolean;
  failed_run_link: string | null;
  thread_link: string | null;
  bot_link?: string | null;
  links: MissionControlLinks;
  progress: MissionControlProgress | null;
  progress_completed: number | null;
  progress_total: number | null;
  cost_usd: number | null;
  cost_known: boolean;
  total_cost_usd: number | null;
  bot_cost_usd?: number | null;
  tokens: number | null;
  total_tokens?: number | null;
  usage_updated_at: number | null;
  usage_timestamp?: number | null;
  usage?: MissionControlUsageSummary;
  sessions?: MissionControlThreadSummary[];
  session_count?: number;
  active_thread_count?: number;
  updated_at: number;
  last_activity_at?: number;
}

export interface MissionControlCounts {
  needs_attention: number;
  working: number;
  offline: number;
  idle: number;
}

export interface MissionControlResponse {
  items: MissionControlBotActivity[];
  data?: MissionControlBotActivity[];
  bots?: MissionControlBotActivity[];
  next_cursor: string | null;
  has_more: boolean;
  total: number;
  counts: MissionControlCounts;
  as_of: number;
  approvals_available?: boolean;
  task_spend_available?: boolean;
}

export interface MissionControlQuery {
  limit?: number;
  after?: string | null;
  state?: MissionControlState | null;
  signal?: AbortSignal;
}

export async function listMissionControlActivity({
  limit = 50,
  after = null,
  state = null,
  signal,
}: MissionControlQuery = {}): Promise<MissionControlResponse> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (after) params.set("after", after);
  if (state) params.set("state", state);
  const res = await authenticatedFetch(`/v1/mission-control/activity?${params.toString()}`, {
    signal,
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  const body = (await res.json()) as MissionControlResponse;
  const items = body.items ?? body.data ?? body.bots ?? [];
  return { ...body, items };
}
