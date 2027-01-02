import { apiErrorFromResponse } from "@/lib/apiError";
import { authenticatedFetch } from "@/lib/identity";

export type SwarmRole = "planner" | "worker" | "reviewer" | "specialist";

export type SwarmNodeStatus =
  | "pending"
  | "waiting_for_approval"
  | "running"
  | "completed"
  | "failed"
  | "timed_out"
  | "cancelled"
  | "blocked";

export type SwarmRunStatus =
  | "queued"
  | "running"
  | "waiting_for_approval"
  | "needs_resolution"
  | "completed"
  | "partially_completed"
  | "failed"
  | "cancelled";

export interface SwarmNodeSpec {
  id: string;
  role: SwarmRole;
  name: string;
  task: string;
  bot_id: string | null;
  depends_on: string[];
  inputs: string[];
  expected_artifacts: string[];
  acceptance_checks: string[];
  permissions: string[];
  writes_workspace: boolean;
  timeout_seconds: number;
  max_retries: number;
  requires_approval: boolean;
  workspace: string | null;
  host_id: string | null;
}

export interface SwarmArtifact {
  id: string;
  path: string;
  fingerprint: string;
  content: string | null;
  patch: string | null;
  uri: string | null;
  storage_key: string | null;
  branch: string | null;
  node_id: string;
  role: string;
  session_id: string | null;
  attempt: number;
  created_at: number;
}

export interface SwarmCheckResult {
  check: string;
  passed: boolean;
  evidence: string;
  uncertain: boolean;
}

export interface SwarmNodeRun {
  spec: SwarmNodeSpec;
  status: SwarmNodeStatus;
  attempt: number;
  session_id: string | null;
  exchange_id: string | null;
  workspace: string | null;
  isolated_workspace: boolean;
  started_at: number | null;
  deadline_at: number | null;
  finished_at: number | null;
  heartbeat_at: number | null;
  output: string;
  artifacts: SwarmArtifact[];
  checks: SwarmCheckResult[];
  uncertain: boolean;
  uncertainty_resolved: boolean;
  uncertainty_note: string | null;
  accepted: boolean | null;
  review_resolved: boolean;
  review_note: string | null;
  error: string | null;
  spend_usd: number;
  approved: boolean;
  approved_by: string | null;
  approved_at: number | null;
  approval_note: string | null;
  review_context: Record<string, unknown> | null;
  callback_ids: string[];
}

export interface SwarmConflict {
  id: string;
  path: string;
  node_ids: string[];
  artifact_ids: string[];
  fingerprints: Record<string, string>;
  description: string;
  status: "open" | "resolved";
  created_at: number;
  resolved_at: number | null;
  resolved_by: string | null;
  resolution: string | null;
  chosen_artifact_id: string | null;
  resolution_note: string | null;
  merged_content: string | null;
}

export interface SwarmSpend {
  total_usd: number;
  cap_usd: number;
  cap_exceeded: boolean;
  by_node: Record<string, number>;
}

export interface SwarmCheckSummary {
  node_id: string;
  role: string;
  check: string;
  passed: boolean;
  evidence: string;
  uncertain: boolean;
}

export interface SwarmIncompleteWork {
  node_id: string;
  role: string;
  status: string;
  error: string | null;
  reason: string;
}

export interface SwarmNodeSpecInput {
  id: string;
  role: SwarmRole;
  name?: string;
  task: string;
  bot_id?: string | null;
  depends_on?: string[];
  inputs?: string[];
  expected_artifacts?: string[];
  acceptance_checks?: string[];
  permissions?: string[];
  writes_workspace?: boolean;
  timeout_seconds?: number;
  max_retries?: number;
  requires_approval?: boolean;
  host_id?: string;
  workspace?: string;
}

export interface SwarmReportOutput {
  node_id: string;
  role: string;
  name: string;
  status: SwarmNodeStatus;
  attempt: number;
  output: string;
  session_id: string | null;
  workspace: string | null;
  isolated_workspace: boolean;
  uncertain: boolean;
  uncertainty_resolved: boolean;
  accepted: boolean | null;
  checks: SwarmCheckSummary[];
  spend_usd: number;
  error: string | null;
  artifact_ids: string[];
}

export interface SwarmReport {
  status: string;
  goal: string;
  summary: string;
  outputs: SwarmReportOutput[];
  artifacts: SwarmArtifact[];
  acceptance_checks: SwarmCheckSummary[];
  review: Record<string, unknown> | null;
  incomplete_work: SwarmIncompleteWork[];
  conflicts: SwarmConflict[];
  spend: SwarmSpend;
  completed_nodes: number;
  total_nodes: number;
  generated_at: number;
}

export interface SwarmRun {
  id: string;
  user_id: string;
  workflow_id: string | null;
  project_id?: string | null;
  name: string;
  goal: string;
  status: SwarmRunStatus;
  created_at: number;
  updated_at: number;
  heartbeat_at: number | null;
  max_parallelism: number;
  max_delegation_depth: number;
  max_spend_usd: number;
  allowed_permissions: string[];
  delegation_depth: number;
  parent_run_id: string | null;
  parent_session_id: string | null;
  nodes: Record<string, SwarmNodeRun>;
  node_order: string[];
  depths: Record<string, number>;
  conflicts: SwarmConflict[];
  report: SwarmReport | null;
  cancelled_at: number | null;
  cancel_reason: string | null;
  last_error: string | null;
  version: number;
}

export interface CreateSwarmRunPayload {
  name?: string;
  goal: string;
  workflow_id?: string | null;
  project_id?: string | null;
  max_parallelism?: number;
  max_delegation_depth?: number;
  max_spend_usd?: number;
  allowed_permissions?: string[];
  nodes: SwarmNodeSpecInput[];
}

export interface SwarmCallbackResult {
  duplicate: boolean;
  ignored: boolean;
  reason: string | null;
  run: SwarmRun;
}

async function readJsonOrThrow<T>(res: Response): Promise<T> {
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as T;
}

export async function listSwarmRuns(signal?: AbortSignal): Promise<SwarmRun[]> {
  const res = await authenticatedFetch("/v1/swarm-runs", signal ? { signal } : undefined);
  const body = await readJsonOrThrow<{ runs: SwarmRun[] }>(res);
  return body.runs;
}

export async function getSwarmRun(runId: string, signal?: AbortSignal): Promise<SwarmRun> {
  const res = await authenticatedFetch(
    `/v1/swarm-runs/${encodeURIComponent(runId)}`,
    signal ? { signal } : undefined,
  );
  return readJsonOrThrow<SwarmRun>(res);
}

export async function createSwarmRun(payload: CreateSwarmRunPayload): Promise<SwarmRun> {
  const res = await authenticatedFetch("/v1/swarm-runs", {
    method: "POST",
    retryRateLimited: true,
    replaces: "swarm-runs:create",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return readJsonOrThrow<SwarmRun>(res);
}

export async function tickSwarmRun(runId: string): Promise<SwarmRun> {
  const res = await authenticatedFetch(`/v1/swarm-runs/${encodeURIComponent(runId)}/tick`, {
    method: "POST",
    retryRateLimited: true,
    replaces: `swarm-run:${runId}:tick`,
  });
  return readJsonOrThrow<SwarmRun>(res);
}

export async function cancelSwarmRun(runId: string, reason?: string): Promise<SwarmRun> {
  const res = await authenticatedFetch(`/v1/swarm-runs/${encodeURIComponent(runId)}/cancel`, {
    method: "POST",
    retryRateLimited: true,
    replaces: `swarm-run:${runId}:cancel`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ reason: reason ?? "" }),
  });
  return readJsonOrThrow<SwarmRun>(res);
}

export async function retrySwarmNode(runId: string, nodeId: string): Promise<SwarmRun> {
  const res = await authenticatedFetch(
    `/v1/swarm-runs/${encodeURIComponent(runId)}/nodes/${encodeURIComponent(nodeId)}/retry`,
    {
      method: "POST",
      retryRateLimited: true,
      replaces: `swarm-run:${runId}:retry:${nodeId}`,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    },
  );
  return readJsonOrThrow<SwarmRun>(res);
}

export async function approveSwarmNode(
  runId: string,
  nodeId: string,
  note?: string,
): Promise<SwarmRun> {
  const res = await authenticatedFetch(
    `/v1/swarm-runs/${encodeURIComponent(runId)}/nodes/${encodeURIComponent(nodeId)}/approve`,
    {
      method: "POST",
      retryRateLimited: true,
      replaces: `swarm-run:${runId}:approve:${nodeId}`,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ note: note ?? "" }),
    },
  );
  return readJsonOrThrow<SwarmRun>(res);
}

export async function resolveSwarmNode(
  runId: string,
  nodeId: string,
  accepted: boolean,
  note?: string,
): Promise<SwarmRun> {
  const res = await authenticatedFetch(
    `/v1/swarm-runs/${encodeURIComponent(runId)}/nodes/${encodeURIComponent(nodeId)}/resolve`,
    {
      method: "POST",
      retryRateLimited: true,
      replaces: `swarm-run:${runId}:resolve:${nodeId}`,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ accepted, note: note ?? "" }),
    },
  );
  return readJsonOrThrow<SwarmRun>(res);
}

export async function resolveSwarmConflict(
  runId: string,
  conflictId: string,
  artifactId: string,
  note?: string,
): Promise<SwarmRun> {
  const res = await authenticatedFetch(
    `/v1/swarm-runs/${encodeURIComponent(runId)}/conflicts/${encodeURIComponent(conflictId)}/resolve`,
    {
      method: "POST",
      retryRateLimited: true,
      replaces: `swarm-run:${runId}:conflict:${conflictId}`,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        resolution: "choose",
        artifact_id: artifactId,
        note: note ?? "",
      }),
    },
  );
  return readJsonOrThrow<SwarmRun>(res);
}
