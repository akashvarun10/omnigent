import { apiErrorFromResponse } from "@/lib/apiError";
import { authenticatedFetch } from "@/lib/identity";

export type BotLiveStatus = "idle" | "thinking" | "working" | "waiting" | "blocked" | "done";

export type BotExecutionMode = "local" | "auto" | "cloud";

export type BotContextMode = "none" | "status" | "transcript";

export type BotHindsightRecallMode = "off" | "tools" | "prefetch" | "hybrid";

export type BotExchangeKind =
  "bot_to_bot" | "bot_to_project" | "bot_to_session" | "session_to_bot" | "runtime_switch";

export type BotExchangeStatus =
  "delivered" | "queued" | "completed" | "failed" | "refused" | "runner_unavailable";

export interface BotRecord {
  id: string;
  slug: string;
  name: string;
  title: string;
  avatar_seed: string;
  instructions: string;
  is_primary: boolean;
  default_agent_id: string | null;
  default_harness: string | null;
  default_model: string | null;
  default_reasoning_effort: string | null;
  execution_mode: BotExecutionMode;
  default_host_id: string | null;
  default_host_type: "external" | "managed";
  default_sandbox_provider: string | null;
  default_workspace: string | null;
  home_session_id: string | null;
  thread_session_ids: string[];
  session_policies?: {
    name: string;
    handler: string;
    factory_params?: Record<string, unknown> | null;
  }[];
  preferred_skills?: string[];
  mcp_registry_services?: string[];
  fallback_agent_id?: string | null;
  fallback_model?: string | null;
  linked_project_ids: string[];
  allowed_peer_bot_ids: string[] | null;
  max_hop_depth: number;
  use_shared_profile?: boolean;
  playbook_write_approval?: boolean;
  dream_enabled?: boolean;
  hindsight_recall_mode?: BotHindsightRecallMode;
  created_by_bot_id: string | null;
  created_at: number;
  updated_at: number;
}

export interface BotSummary extends BotRecord {
  status: BotLiveStatus;
  resolved_harness: string | null;
  resolved_model: string | null;
  resolved_reasoning_effort: string | null;
  active_thread_count: number;
  last_activity_at: number;
  home_session_title: string | null;
}

export interface BotSessionSummary {
  runner_id?: string | null;
  id: string;
  title: string | null;
  archived?: boolean;
  live_status?: string | null;
  status?: BotLiveStatus;
  agent_id?: string | null;
  harness?: string | null;
  model_override?: string | null;
  reported_model?: string | null;
  reasoning_effort?: string | null;
  host_id?: string | null;
  workspace?: string | null;
  project_id?: string | null;
  thread_kind?: string | null;
  no_memory?: boolean;
  updated_at?: number | null;
  created_at?: number | null;
}

export interface BotPlaybookSourceRef {
  session_id: string;
  turn_index: number;
  item_ids: string[];
  goal: string;
  observed_at: number;
  tool_sequence: string[];
}

export interface BotPlaybookRevision {
  version: number;
  content: string;
  description: string;
  inputs: string[];
  steps: string[];
  required_tools: string[];
  success_criteria: string[];
  source_refs: BotPlaybookSourceRef[];
  confidence: number;
  proposed_diff?: string | null;
  reviewer?: string | null;
  reviewed_at?: number | null;
  created_at: number;
}

export interface BotPlaybookOutcome {
  success: boolean;
  tools_used: string[];
  unexpected_tools: string[];
  session_id?: string | null;
  note: string;
  recorded_by?: string | null;
  recorded_at: number;
}

export interface BotMemoryEntry {
  path: string;
  description: string;
  content: string;
  updated_at: number;
  kind?: "topic" | "fact" | "playbook" | "working";
  status?: "active" | "staged" | "archived";
  source_kind?: "user" | "bot" | "capture" | "dream";
  source_session_id?: string | null;
  confidence?: number;
  pinned?: boolean;
  last_verified_at?: number | null;
  expires_at?: number | null;
  prev_content?: string | null;
  version?: number;
  base_version?: number | null;
  target_path?: string | null;
  goal?: string;
  goal_signature?: string;
  fingerprint?: string;
  inputs?: string[];
  steps?: string[];
  required_tools?: string[];
  success_criteria?: string[];
  source_refs?: BotPlaybookSourceRef[];
  proposed_diff?: string | null;
  reviewed_by?: string | null;
  reviewed_at?: number | null;
  revisions?: BotPlaybookRevision[];
  shared_with_bot_ids?: string[];
  shared_from_bot_id?: string | null;
  shared_from_path?: string | null;
  reuse_count?: number;
  success_count?: number;
  failure_count?: number;
  consecutive_failures?: number;
  last_used_at?: number | null;
  retirement_suggested?: boolean;
  outcomes?: BotPlaybookOutcome[];
}

export interface BotCuratedMemoryState {
  entries: string[];
  char_count: number;
  char_limit: number;
  usage_percent: number;
  updated_at: number;
  bot_id?: string;
}

export interface BotSnapshotState {
  session_id: string | null;
  frozen_at: number | null;
  stale: boolean;
}

export interface PutCuratedMemoryPayload {
  entries?: string[];
  content?: string;
}

export interface RefreshBotSnapshotResult {
  session_id: string;
  frozen_at: number;
  stale: boolean;
}

export interface BotExchangeRecord {
  id: string;
  correlation_id: string;
  kind: BotExchangeKind;
  initiator_kind: "person" | "bot" | "routine";
  source_bot_id: string | null;
  source_bot_name: string | null;
  source_session_id: string | null;
  target_bot_id: string | null;
  target_bot_name: string | null;
  target_session_id: string | null;
  project_id: string | null;
  project_name: string | null;
  hop_depth: number;
  task: string;
  constraints: string;
  expected_output: string;
  context_mode: string | null;
  status: BotExchangeStatus;
  refusal_reason: string | null;
  response_summary: string | null;
  created_at: number;
  updated_at: number;
}

export interface BotProjectContextResponse {
  bot_id: string;
  project_id: string;
  project_name: string;
  digest: string;
  session_count: number;
  needs_attention_count: number;
  working_count: number;
  archived_count: number;
}

export interface BotRoutineSummary {
  id: string;
  name: string;
  rrule: string | null;
  timezone: string;
  state: string;
  agent_id: string;
  session_id: string | null;
  project_id: string | null;
  last_run_at: number | null;
  last_run_conversation_id: string | null;
}

export interface BotDetail {
  bot: BotSummary;
  home_session: BotSessionSummary | null;
  threads: BotSessionSummary[];
  memory: BotMemoryEntry[];
  core_memory?: BotCuratedMemoryState;
  shared_profile?: BotCuratedMemoryState;
  snapshot?: BotSnapshotState;
  linked_projects: BotProjectContextResponse[];
  recent_exchanges: BotExchangeRecord[];
  routines: BotRoutineSummary[];
}

export interface BotTemplate {
  id: string;
  name: string;
  title: string;
  avatar_seed: string;
  description: string;
  instructions: string;
  starter_prompts?: string[];
}

export interface CreateBotPayload {
  slug?: string | null;
  name: string;
  title?: string | null;
  template_id?: string | null;
  avatar_seed?: string | null;
  instructions?: string | null;
  default_agent_id?: string | null;
  default_harness?: string | null;
  default_model?: string | null;
  default_reasoning_effort?: string | null;
  execution_mode?: BotExecutionMode | null;
  default_host_id?: string | null;
  default_host_type?: "external" | "managed" | null;
  default_sandbox_provider?: string | null;
  default_workspace?: string | null;
  linked_project_ids?: string[];
  allowed_peer_bot_ids?: string[] | null;
  max_hop_depth?: number;
  use_shared_profile?: boolean;
}

export interface UpdateBotPayload {
  slug?: string | null;
  name?: string | null;
  title?: string | null;
  avatar_seed?: string | null;
  instructions?: string | null;
  default_agent_id?: string | null;
  default_harness?: string | null;
  default_model?: string | null;
  default_reasoning_effort?: string | null;
  execution_mode?: BotExecutionMode | null;
  default_host_id?: string | null;
  default_host_type?: "external" | "managed" | null;
  default_sandbox_provider?: string | null;
  default_workspace?: string | null;
  session_policies?: {
    name: string;
    handler: string;
    factory_params?: Record<string, unknown> | null;
  }[];
  preferred_skills?: string[];
  mcp_registry_services?: string[];
  fallback_agent_id?: string | null;
  fallback_model?: string | null;
  linked_project_ids?: string[] | null;
  allowed_peer_bot_ids?: string[] | null;
  max_hop_depth?: number | null;
  use_shared_profile?: boolean;
  playbook_write_approval?: boolean;
  dream_enabled?: boolean;
  hindsight_recall_mode?: BotHindsightRecallMode;
  sync_active_session?: boolean;
}

export interface EnsureBotSessionPayload {
  agent_id?: string | null;
  model_override?: string | null;
  reasoning_effort?: string | null;
  host_type?: "external" | "managed" | null;
  sandbox_provider?: string | null;
  host_id?: string | null;
  workspace?: string | null;
  project_id?: string | null;
  title?: string | null;
  create_topic_thread?: boolean;
}

export interface EnsureBotSessionResult {
  bot: BotSummary;
  session: BotSessionSummary;
  session_id: string;
  created: boolean;
}

export interface SwitchBotRuntimePayload {
  agent_id?: string | null;
  model_override?: string | null;
  reasoning_effort?: string | null;
  context_mode?: "status" | "transcript";
  host_type?: "external" | "managed" | null;
  sandbox_provider?: string | null;
  host_id?: string | null;
  workspace?: string | null;
  execution_mode?: BotExecutionMode | null;
  send_immediately?: boolean;
}

export type BotHandoffTransferStatus =
  | "pending"
  | "delivered"
  | "verified"
  | "mismatch"
  | "timeout"
  | "stale_source"
  | "promoted"
  | "returned"
  | "failed";

export type BotHandoffDeliveryStatus =
  "pending" | "accepted" | "duplicate" | "failed" | "unavailable";

export type BotHandoffVerificationStatus = "pending" | "matched" | "mismatch" | "timeout";

export interface BotHandoffStructuredTransfer {
  goal: string;
  constraints: string;
  artifacts: string[];
  next_step: string;
  required_facts: string[];
  no_memory: boolean;
}

export interface BotHandoffTransfer {
  id: string;
  bot_id: string;
  kind: "runtime_switch" | "session_to_bot" | "bot_to_session" | "session_handoff";
  status: BotHandoffTransferStatus;
  delivery_status: BotHandoffDeliveryStatus;
  delivery_receipt_id: string | null;
  verification_status: BotHandoffVerificationStatus;
  source_session_id: string | null;
  target_session_id: string | null;
  source_revision: string;
  context_mode: "status" | "transcript";
  structured_transfer: BotHandoffStructuredTransfer;
  required_facts: string[];
  transfer_prompt: string;
  receiver_summary: string | null;
  missing_facts: string[];
  confirmed_incomplete: boolean;
  error: string | null;
  created_at: number;
  updated_at: number;
}

export interface BotHandoffTransferResult {
  bot: BotSummary;
  session?: BotSessionSummary | null;
  session_id: string | null;
  handoff_prompt: string | null;
  transfer: BotHandoffTransfer;
  transfer_id: string;
  transfer_status: BotHandoffTransferStatus;
  home_session_id: string | null;
  verified?: boolean;
  missing_facts?: string[];
  exchange?: BotExchangeRecord;
  delivered?: boolean;
  status?: "queued" | "delivered" | "runner_unavailable";
  message?: string;
}

export interface BotHandoffTransferActionPayload {
  idempotency_key?: string | null;
  confirm_incomplete?: boolean;
}

export interface SwitchBotRuntimeResult {
  bot: BotSummary;
  session: BotSessionSummary;
  session_id: string;
  handoff_prompt: string | null;
  switched_in_place: boolean;
  exchange: BotExchangeRecord;
  transfer?: BotHandoffTransfer;
  transfer_id?: string;
  transfer_status?: BotHandoffTransferStatus;
  delivered?: boolean;
  home_session_id?: string | null;
  message?: string;
}

export interface MessageBotPayload {
  isolated_worktree?: boolean;
  task: string;
  constraints?: string | string[] | null;
  expected_output?: string | null;
  project_id?: string | null;
  context_mode?: BotContextMode | null;
  create_topic_thread?: boolean;
}

export interface MessageBotResult {
  exchange: BotExchangeRecord;
  delivered: boolean;
  status: "delivered" | "runner_unavailable";
  target_session_id: string;
  handoff_prompt: string;
  message?: string;
}

export interface HandoffBotSessionPayload {
  direction: "session_to_bot" | "bot_to_session";
  source_session_id?: string | null;
  agent_id?: string | null;
  task?: string | null;
  title?: string | null;
  context_mode?: "status" | "transcript";
  create_topic_thread?: boolean;
  project_id?: string | null;
  model_override?: string | null;
  reasoning_effort?: string | null;
  host_type?: "external" | "managed" | null;
  sandbox_provider?: string | null;
  host_id?: string | null;
  workspace?: string | null;
  send_immediately?: boolean;
}

export interface HandoffBotSessionResult {
  bot: BotSummary;
  session?: BotSessionSummary;
  session_id: string;
  delivered?: boolean;
  status?: "queued" | "delivered" | "runner_unavailable";
  handoff_prompt: string;
  exchange: BotExchangeRecord;
  message?: string;
  transfer?: BotHandoffTransfer;
  transfer_id?: string;
  transfer_status?: BotHandoffTransferStatus;
  home_session_id?: string | null;
}

export interface PutBotMemoryPayload {
  path: string;
  content: string;
  description?: string | null;
  kind?: "topic" | "fact" | "playbook" | "working";
  status?: "active" | "staged" | "archived";
  pinned?: boolean;
}

export interface BotsListResponse {
  bots: BotSummary[];
  primary_bot_id: string;
}

async function readJsonOrThrow<T>(res: Response): Promise<T> {
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as T;
}

export async function listBots(signal?: AbortSignal): Promise<BotSummary[]> {
  const res = await authenticatedFetch("/v1/bots", signal ? { signal } : undefined);
  const body = await readJsonOrThrow<BotsListResponse>(res);
  return body.bots;
}

export async function listBotTemplates(signal?: AbortSignal): Promise<BotTemplate[]> {
  const res = await authenticatedFetch("/v1/bots/templates", signal ? { signal } : undefined);
  const body = await readJsonOrThrow<{ templates: BotTemplate[] }>(res);
  return body.templates;
}

export async function createBot(payload: CreateBotPayload): Promise<BotSummary> {
  const res = await authenticatedFetch("/v1/bots", {
    method: "POST",
    retryRateLimited: true,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJsonOrThrow<BotSummary>(res);
}

export async function getBot(botId: string, signal?: AbortSignal): Promise<BotDetail> {
  const res = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}`,
    signal ? { signal } : undefined,
  );
  return readJsonOrThrow<BotDetail>(res);
}

export async function recommendBotRuntime(botId: string, hostId: string, task: string) {
  const res = await authenticatedFetch(`/v1/bots/${encodeURIComponent(botId)}/recommend-runtime`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    retryRateLimited: true,
    replaces: `bot:${botId}:recommend-runtime`,
    body: JSON.stringify({ host_id: hostId, task }),
  });
  return readJsonOrThrow<{ harness: string; model: string; rationale: string }>(res);
}

export async function updateBot(botId: string, payload: UpdateBotPayload): Promise<BotSummary> {
  const res = await authenticatedFetch(`/v1/bots/${encodeURIComponent(botId)}`, {
    method: "PATCH",
    retryRateLimited: true,
    replaces: `bot:${botId}`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJsonOrThrow<BotSummary>(res);
}

export async function deleteBot(botId: string): Promise<{ deleted: boolean; id: string }> {
  const res = await authenticatedFetch(`/v1/bots/${encodeURIComponent(botId)}`, {
    method: "DELETE",
    retryRateLimited: true,
    replaces: `bot:${botId}`,
  });
  return readJsonOrThrow<{ deleted: boolean; id: string }>(res);
}

export async function ensureBotSession(
  botId: string,
  payload: EnsureBotSessionPayload = {},
): Promise<EnsureBotSessionResult> {
  const res = await authenticatedFetch(`/v1/bots/${encodeURIComponent(botId)}/ensure-session`, {
    method: "POST",
    retryRateLimited: true,
    replaces: `bot:${botId}:session`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJsonOrThrow<EnsureBotSessionResult>(res);
}

export async function switchBotRuntime(
  botId: string,
  payload: SwitchBotRuntimePayload,
): Promise<SwitchBotRuntimeResult> {
  const res = await authenticatedFetch(`/v1/bots/${encodeURIComponent(botId)}/switch-runtime`, {
    method: "POST",
    retryRateLimited: true,
    replaces: `bot:${botId}:runtime`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJsonOrThrow<SwitchBotRuntimeResult>(res);
}

export async function messageBot(
  targetBotId: string,
  payload: MessageBotPayload,
): Promise<MessageBotResult> {
  const res = await authenticatedFetch(`/v1/bots/${encodeURIComponent(targetBotId)}/message`, {
    method: "POST",
    retryRateLimited: true,
    replaces: `bot:${targetBotId}:message`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJsonOrThrow<MessageBotResult>(res);
}

export async function handoffBotSession(
  botId: string,
  payload: HandoffBotSessionPayload,
): Promise<HandoffBotSessionResult> {
  const res = await authenticatedFetch(`/v1/bots/${encodeURIComponent(botId)}/handoff-session`, {
    method: "POST",
    retryRateLimited: true,
    replaces: `bot:${botId}:handoff`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJsonOrThrow<HandoffBotSessionResult>(res);
}

export async function getBotProjectContext(
  botId: string,
  projectId: string,
  signal?: AbortSignal,
): Promise<BotProjectContextResponse> {
  const res = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}/projects/${encodeURIComponent(projectId)}/context`,
    signal ? { signal } : undefined,
  );
  return readJsonOrThrow<BotProjectContextResponse>(res);
}

export async function listBotMemory(
  botId: string,
  signal?: AbortSignal,
): Promise<BotMemoryEntry[]> {
  const res = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}/memory`,
    signal ? { signal } : undefined,
  );
  const body = await readJsonOrThrow<{ entries: BotMemoryEntry[] }>(res);
  return body.entries;
}

export async function putBotMemory(
  botId: string,
  payload: PutBotMemoryPayload,
): Promise<BotMemoryEntry> {
  const res = await authenticatedFetch(`/v1/bots/${encodeURIComponent(botId)}/memory`, {
    method: "PUT",
    retryRateLimited: true,
    replaces: `bot:${botId}:memory`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJsonOrThrow<BotMemoryEntry>(res);
}

export async function deleteBotMemory(botId: string, path: string): Promise<{ deleted: boolean }> {
  const params = new URLSearchParams({ path });
  const res = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}/memory?${params.toString()}`,
    { method: "DELETE", retryRateLimited: true, replaces: `bot:${botId}:memory` },
  );
  return readJsonOrThrow<{ deleted: boolean }>(res);
}

export async function listBotExchanges(
  botId: string,
  scope?: string,
  limit?: number,
  signal?: AbortSignal,
): Promise<BotExchangeRecord[]> {
  const params = new URLSearchParams();
  if (scope) params.set("scope", scope);
  if (typeof limit === "number") params.set("limit", String(limit));
  const query = params.size > 0 ? `?${params.toString()}` : "";
  const res = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}/exchanges${query}`,
    signal ? { signal } : undefined,
  );
  const body = await readJsonOrThrow<{ exchanges: BotExchangeRecord[] }>(res);
  return body.exchanges;
}

export async function getSharedBotProfile(signal?: AbortSignal): Promise<BotCuratedMemoryState> {
  const res = await authenticatedFetch("/v1/bots/shared-profile", signal ? { signal } : undefined);
  return readJsonOrThrow<BotCuratedMemoryState>(res);
}

export async function putSharedBotProfile(
  payload: PutCuratedMemoryPayload,
): Promise<BotCuratedMemoryState> {
  const res = await authenticatedFetch("/v1/bots/shared-profile", {
    method: "PUT",
    retryRateLimited: true,
    replaces: "bot:shared-profile",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJsonOrThrow<BotCuratedMemoryState>(res);
}

export async function getBotCoreMemory(
  botId: string,
  signal?: AbortSignal,
): Promise<BotCuratedMemoryState> {
  const res = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}/core`,
    signal ? { signal } : undefined,
  );
  return readJsonOrThrow<BotCuratedMemoryState>(res);
}

export async function putBotCoreMemory(
  botId: string,
  payload: PutCuratedMemoryPayload,
): Promise<BotCuratedMemoryState> {
  const res = await authenticatedFetch(`/v1/bots/${encodeURIComponent(botId)}/core`, {
    method: "PUT",
    retryRateLimited: true,
    replaces: `bot:${botId}:core`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJsonOrThrow<BotCuratedMemoryState>(res);
}

export async function refreshBotSnapshot(
  botId: string,
  sessionId?: string | null,
): Promise<RefreshBotSnapshotResult> {
  const res = await authenticatedFetch(`/v1/bots/${encodeURIComponent(botId)}/snapshot/refresh`, {
    method: "POST",
    retryRateLimited: true,
    replaces: `bot:${botId}:snapshot`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(sessionId ? { session_id: sessionId } : {}),
  });
  return readJsonOrThrow<RefreshBotSnapshotResult>(res);
}

export interface PatchBotMemoryPayload {
  target: "core" | "user_profile" | "topic" | "playbook";
  action: "add" | "replace" | "remove";
  content?: string | null;
  old_text?: string | null;
  path?: string | null;
  description?: string | null;
}

export interface BotRecallMatch {
  session_id: string;
  session_title: string | null;
  item_id: string;
  role: string;
  snippet: string;
  created_at: number | null;
  scope: "bot" | "project";
}

export interface BotRecallResponse {
  query: string;
  matches: BotRecallMatch[];
  searched_session_count: number;
}

export async function patchBotMemory(
  botId: string,
  payload: PatchBotMemoryPayload,
): Promise<Record<string, unknown>> {
  const res = await authenticatedFetch(`/v1/bots/${encodeURIComponent(botId)}/memory/patch`, {
    method: "POST",
    retryRateLimited: true,
    replaces: `bot:${botId}:memory`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJsonOrThrow<Record<string, unknown>>(res);
}

export async function recallBotMemory(
  botId: string,
  payload: { query: string; include_projects?: boolean; limit?: number },
): Promise<BotRecallResponse> {
  const params = new URLSearchParams({ query: payload.query });
  if (payload.include_projects) params.set("include_projects", "true");
  if (typeof payload.limit === "number") params.set("limit", String(payload.limit));
  const res = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}/recall?${params.toString()}`,
  );
  return readJsonOrThrow<BotRecallResponse>(res);
}

export async function setBotSessionNoMemory(
  botId: string,
  sessionId: string,
  enabled: boolean,
): Promise<{ session_id: string; no_memory: boolean }> {
  const res = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}/sessions/${encodeURIComponent(sessionId)}/no-memory`,
    {
      method: "PUT",
      retryRateLimited: true,
      replaces: `bot:${botId}:memory`,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled }),
    },
  );
  return readJsonOrThrow<{ session_id: string; no_memory: boolean }>(res);
}

export type BotPlaybookReviewDecision =
  "approve" | "reject" | "dismiss" | "restore" | "edit" | "rollback" | "share";

export interface ReviewBotPlaybookPayload {
  path: string;
  decision: BotPlaybookReviewDecision;
  content?: string;
  description?: string;
  version?: number;
  shared_with_bot_ids?: string[];
}

export async function reviewBotPlaybook(
  botId: string,
  payload: ReviewBotPlaybookPayload,
): Promise<BotMemoryEntry> {
  const res = await authenticatedFetch(`/v1/bots/${encodeURIComponent(botId)}/playbooks/review`, {
    method: "POST",
    retryRateLimited: true,
    replaces: `bot:${botId}:memory`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJsonOrThrow<BotMemoryEntry>(res);
}

export interface SuggestBotPlaybooksResponse {
  bot_id: string;
  scanned_runs: number;
  eligible_groups: number;
  created: number;
  updated: number;
  drafts: BotMemoryEntry[];
}

export async function suggestBotPlaybooks(
  botId: string,
  payload: { session_ids?: string[]; min_runs?: number } = {},
): Promise<SuggestBotPlaybooksResponse> {
  const res = await authenticatedFetch(`/v1/bots/${encodeURIComponent(botId)}/playbooks/generate`, {
    method: "POST",
    retryRateLimited: true,
    replaces: `bot:${botId}:memory`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJsonOrThrow<SuggestBotPlaybooksResponse>(res);
}

export async function recordBotPlaybookOutcome(
  botId: string,
  payload: {
    path: string;
    success: boolean;
    tools_used?: string[];
    session_id?: string | null;
    note?: string;
  },
): Promise<BotMemoryEntry> {
  const res = await authenticatedFetch(`/v1/bots/${encodeURIComponent(botId)}/playbooks/outcomes`, {
    method: "POST",
    retryRateLimited: true,
    replaces: `bot:${botId}:memory`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJsonOrThrow<BotMemoryEntry>(res);
}

export async function pinBotMemory(
  botId: string,
  payload: { path: string; pinned: boolean },
): Promise<BotMemoryEntry> {
  const res = await authenticatedFetch(`/v1/bots/${encodeURIComponent(botId)}/memory/pin`, {
    method: "POST",
    retryRateLimited: true,
    replaces: `bot:${botId}:memory`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJsonOrThrow<BotMemoryEntry>(res);
}

export async function undoBotMemory(botId: string, path: string): Promise<BotMemoryEntry> {
  const res = await authenticatedFetch(`/v1/bots/${encodeURIComponent(botId)}/memory/undo`, {
    method: "POST",
    retryRateLimited: true,
    replaces: `bot:${botId}:memory`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path }),
  });
  return readJsonOrThrow<BotMemoryEntry>(res);
}

export interface BotDreamMutation {
  path: string;
  action: "folded" | "promoted" | "demoted" | "pruned" | "corrected";
  summary: string;
  before_content: string | null;
  after_content: string | null;
  before_status: string | null;
  after_status: string | null;
}

export interface BotDreamRunRecord {
  id: string;
  bot_id: string;
  trigger: "manual" | "scheduled" | "hook";
  started_at: number;
  finished_at: number;
  entries_checked: number;
  entries_changed: number;
  mutations: BotDreamMutation[];
  undone_at: number | null;
}

export async function triggerBotDream(
  botId: string,
  trigger: "manual" | "scheduled" = "manual",
): Promise<BotDreamRunRecord> {
  const res = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}/dream?trigger=${encodeURIComponent(trigger)}`,
    { method: "POST", retryRateLimited: true, replaces: `bot:${botId}:dream` },
  );
  const body = await readJsonOrThrow<{ run: BotDreamRunRecord }>(res);
  return body.run;
}

export async function listBotDreamRuns(
  botId: string,
  limit = 20,
  signal?: AbortSignal,
): Promise<BotDreamRunRecord[]> {
  const res = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}/dream-runs?limit=${encodeURIComponent(String(limit))}`,
    signal ? { signal } : undefined,
  );
  const body = await readJsonOrThrow<{ runs: BotDreamRunRecord[] }>(res);
  return body.runs;
}

export async function undoBotDreamRun(botId: string, runId: string): Promise<BotDreamRunRecord> {
  const res = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}/dream-runs/${encodeURIComponent(runId)}/undo`,
    { method: "POST", retryRateLimited: true, replaces: `bot:${botId}:dream` },
  );
  const body = await readJsonOrThrow<{ run: BotDreamRunRecord }>(res);
  return body.run;
}

export interface BotMemoryMetrics {
  bot_id: string;
  core_memory: {
    count: number;
    char_count: number;
    char_limit: number;
    usage_percent: number;
  };
  shared_profile: {
    enabled: boolean;
    count: number;
    char_count: number;
    char_limit: number;
    usage_percent: number;
  };
  entries: {
    total: number;
    active: number;
    staged: number;
    archived: number;
    pinned: number;
    playbooks: number;
    working: number;
  };
  snapshot: {
    session_id: string | null;
    frozen_at: number | null;
    stale: boolean;
    prefix_cached: boolean;
  };
  dream: {
    enabled: boolean;
    total_runs: number;
    total_mutations: number;
    total_undos: number;
    last_run_at: number | null;
  };
  provider: {
    provider: "local" | "hindsight";
    hindsight_available: boolean;
    recall_mode: BotHindsightRecallMode;
    bank_id: string;
  };
}

export interface BotMemoryExportResponse {
  format: "json" | "markdown";
  filename: string;
  bundle?: Record<string, unknown>;
  markdown?: string;
}

export interface BotMemoryImportResult {
  imported_core: number;
  imported_profile: number;
  imported_entries: number;
  skipped: { target: string; reason: string }[];
}

export async function getBotMemoryMetrics(
  botId: string,
  signal?: AbortSignal,
): Promise<BotMemoryMetrics> {
  const res = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}/memory/metrics`,
    signal ? { signal } : undefined,
  );
  return readJsonOrThrow<BotMemoryMetrics>(res);
}

export async function exportBotMemory(
  botId: string,
  format: "json" | "markdown" = "json",
): Promise<BotMemoryExportResponse> {
  const res = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}/memory/export?format=${encodeURIComponent(format)}`,
  );
  return readJsonOrThrow<BotMemoryExportResponse>(res);
}

export async function importBotMemory(
  botId: string,
  payload: { bundle: Record<string, unknown>; replace_existing?: boolean },
): Promise<BotMemoryImportResult> {
  const res = await authenticatedFetch(`/v1/bots/${encodeURIComponent(botId)}/memory/import`, {
    method: "POST",
    retryRateLimited: true,
    replaces: `bot:${botId}:memory`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJsonOrThrow<BotMemoryImportResult>(res);
}

export async function verifyBotHandoffTransfer(
  botId: string,
  transferId: string,
): Promise<BotHandoffTransferResult> {
  const res = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}/handoffs/${encodeURIComponent(transferId)}/verify`,
    { method: "POST", retryRateLimited: true },
  );
  return readJsonOrThrow<BotHandoffTransferResult>(res);
}

export async function retryBotHandoffTransfer(
  botId: string,
  transferId: string,
  payload: BotHandoffTransferActionPayload = {},
): Promise<BotHandoffTransferResult> {
  const res = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}/handoffs/${encodeURIComponent(transferId)}/retry`,
    {
      method: "POST",
      retryRateLimited: true,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
  return readJsonOrThrow<BotHandoffTransferResult>(res);
}

export async function returnBotHandoffTransferToSource(
  botId: string,
  transferId: string,
  payload: BotHandoffTransferActionPayload = {},
): Promise<BotHandoffTransferResult> {
  const res = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}/handoffs/${encodeURIComponent(transferId)}/return-to-source`,
    {
      method: "POST",
      retryRateLimited: true,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
  return readJsonOrThrow<BotHandoffTransferResult>(res);
}

export async function confirmBotHandoffTransfer(
  botId: string,
  transferId: string,
  payload: BotHandoffTransferActionPayload = {},
): Promise<BotHandoffTransferResult> {
  const res = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}/handoffs/${encodeURIComponent(transferId)}/confirm`,
    {
      method: "POST",
      retryRateLimited: true,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...payload, confirm_incomplete: true }),
    },
  );
  return readJsonOrThrow<BotHandoffTransferResult>(res);
}

export interface SessionHandoffTransferResult {
  transfer: BotHandoffTransfer;
  transfer_id: string;
  transfer_status: BotHandoffTransferStatus;
  session_id: string | null;
  source_session_id: string;
  handoff_prompt: string;
  missing_facts: string[];
  verified: boolean;
}

export async function verifySessionHandoffTransfer(
  sourceId: string,
  transferId: string,
): Promise<SessionHandoffTransferResult> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sourceId)}/handoffs/${encodeURIComponent(transferId)}/verify`,
    { method: "POST", retryRateLimited: true },
  );
  return readJsonOrThrow<SessionHandoffTransferResult>(res);
}

export async function retrySessionHandoffTransfer(
  sourceId: string,
  transferId: string,
  payload: BotHandoffTransferActionPayload = {},
): Promise<SessionHandoffTransferResult> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sourceId)}/handoffs/${encodeURIComponent(transferId)}/retry`,
    {
      method: "POST",
      retryRateLimited: true,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
  return readJsonOrThrow<SessionHandoffTransferResult>(res);
}

export async function returnSessionHandoffTransferToSource(
  sourceId: string,
  transferId: string,
  payload: BotHandoffTransferActionPayload = {},
): Promise<SessionHandoffTransferResult> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sourceId)}/handoffs/${encodeURIComponent(transferId)}/return-to-source`,
    {
      method: "POST",
      retryRateLimited: true,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
  return readJsonOrThrow<SessionHandoffTransferResult>(res);
}

export async function confirmSessionHandoffTransfer(
  sourceId: string,
  transferId: string,
  payload: BotHandoffTransferActionPayload = {},
): Promise<SessionHandoffTransferResult> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sourceId)}/handoffs/${encodeURIComponent(transferId)}/confirm`,
    {
      method: "POST",
      retryRateLimited: true,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...payload, confirm_incomplete: true }),
    },
  );
  return readJsonOrThrow<SessionHandoffTransferResult>(res);
}
