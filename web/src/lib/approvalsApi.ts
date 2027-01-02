// Approval Center API: one authorized pending queue and one atomic decision path.

import { apiErrorFromResponse } from "./apiError";
import { authenticatedFetch } from "./identity";

export type ApprovalRisk = "low" | "medium" | "high" | "critical";
export type ApprovalConnection = "connected" | "disconnected" | "unknown";
export type ApprovalDecision = "approve" | "deny" | "request_changes";

export interface ApprovalTarget {
  kind: string;
  summary?: string;
  command?: string;
  cwd?: string | null;
  amount?: number | string;
  currency?: string;
  recipient?: string;
  recipients?: string[];
  merchant?: string;
  body?: string;
  environment?: string;
  service?: string;
  diff?: string;
  paths?: string[];
  tool_name?: string;
  redacted?: boolean;
  [key: string]: unknown;
}

export interface ApprovalAction {
  id: string;
  elicitation_id: string;
  session_id: string;
  status: "pending" | "expired";
  connection: ApprovalConnection;
  message: string;
  phase: string;
  policy_name: string;
  requester: {
    user_id: string | null;
    session_id: string;
    root_session_id: string;
    parent_session_id: string | null;
    turn_id: string | null;
    item_id: string | null;
    link: string;
  };
  bot: {
    agent_id: string | null;
    name: string | null;
    harness: string | null;
  };
  thread: {
    session_id: string;
    root_session_id: string;
    parent_session_id: string | null;
    title: string | null;
    link: string;
  };
  host: {
    host_id: string | null;
    runner_id: string | null;
    workspace: string | null;
    online: boolean | null;
  };
  target: ApprovalTarget;
  payload_digest: string;
  risk: ApprovalRisk;
  expires_at: number;
  created_at: number;
  required_approver: "editor" | "owner";
  source?: string;
}

export interface ApprovalQueueResponse {
  data: ApprovalAction[];
  pending_count: number;
  expired_count: number;
  revision: string;
  server_time: number;
}

export interface ApprovalDecisionRecord {
  id: string;
  session_id: string;
  elicitation_id: string;
  payload_digest: string;
  decision: ApprovalDecision | "cancel";
  actor: string;
  comment: string | null;
  required_approver: string;
  risk: string;
  target: ApprovalTarget;
  execution_status: "pending" | "succeeded" | "failed" | "disconnected";
  execution_result: Record<string, unknown> | null;
  created_at: number;
  updated_at: number;
}

export interface ApprovalDecisionResponse {
  decision: ApprovalDecisionRecord | null;
  pending_count: number;
  expired_count: number;
  revision: string;
  server_time: number;
}

async function readJson<T>(res: Response): Promise<T> {
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as T;
}

export async function listApprovals(signal?: AbortSignal): Promise<ApprovalQueueResponse> {
  const res = await authenticatedFetch("/v1/approvals", { signal });
  return readJson<ApprovalQueueResponse>(res);
}

export async function getApproval(
  sessionId: string,
  elicitationId: string,
  signal?: AbortSignal,
): Promise<ApprovalAction> {
  const res = await authenticatedFetch(
    `/v1/approvals/${encodeURIComponent(sessionId)}/${encodeURIComponent(elicitationId)}`,
    { signal },
  );
  return readJson<ApprovalAction>(res);
}

export async function decideApproval(
  sessionId: string,
  elicitationId: string,
  body: { decision: ApprovalDecision; expected_digest: string; comment?: string },
): Promise<ApprovalDecisionResponse> {
  const res = await authenticatedFetch(
    `/v1/approvals/${encodeURIComponent(sessionId)}/${encodeURIComponent(elicitationId)}/decision`,
    {
      method: "POST",
      retryRateLimited: true,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
  return readJson<ApprovalDecisionResponse>(res);
}
