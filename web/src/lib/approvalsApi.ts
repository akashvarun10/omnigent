// Approval Center API: one authorized pending queue and one atomic decision path.

import { apiErrorFromResponse } from "./apiError";
import { authenticatedFetch } from "./identity";

export type ApprovalRisk = "low" | "medium" | "high" | "critical";
export type ApprovalConnection = "connected" | "disconnected" | "unknown";
export type ApprovalDecision = "approve" | "deny" | "request_changes" | "cancel";
export type ApprovalDecisionChoice = Exclude<ApprovalDecision, "cancel"> | "cancel";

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

export interface ApprovalDecisionBody {
  decision: ApprovalDecision;
  expected_digest: string;
  comment?: string;
  content?: Record<string, unknown>;
  _meta?: Record<string, unknown>;
}

export async function decideApproval(
  sessionId: string,
  elicitationId: string,
  body: ApprovalDecisionBody,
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

/** Raised when a decision has no server-stamped digest to bind it to. */
export class ApprovalBindingError extends Error {
  constructor() {
    super("This approval changed or is missing its binding. Refresh before deciding.");
    this.name = "ApprovalBindingError";
  }
}

export function decisionBodyFor(
  action: "accept" | "decline" | "cancel",
  expectedDigest: string,
  content?: Record<string, unknown>,
  meta?: Record<string, unknown>,
): ApprovalDecisionBody {
  if (!expectedDigest) throw new ApprovalBindingError();
  const requestChanges = action === "decline" && content?.request_changes === true;
  const decision: ApprovalDecision =
    action === "accept"
      ? "approve"
      : action === "cancel"
        ? "cancel"
        : requestChanges
          ? "request_changes"
          : "deny";
  const feedback = typeof content?.feedback === "string" ? content.feedback.trim() : "";
  const comment =
    requestChanges || (decision === "deny" && feedback) ? feedback || undefined : undefined;
  let payloadContent: Record<string, unknown> | undefined = content;
  if (requestChanges && content) {
    const { request_changes: _requestChanges, feedback: _feedback, ...rest } = content;
    payloadContent = Object.keys(rest).length > 0 ? rest : undefined;
  }
  return {
    decision,
    expected_digest: expectedDigest,
    ...(comment ? { comment } : {}),
    ...(payloadContent !== undefined ? { content: payloadContent } : {}),
    ...(meta !== undefined ? { _meta: meta } : {}),
  };
}

export async function submitApprovalDecision(input: {
  sessionId: string;
  elicitationId: string;
  expectedDigest?: string | null;
  action: "accept" | "decline" | "cancel";
  content?: Record<string, unknown>;
  meta?: Record<string, unknown>;
}): Promise<ApprovalDecisionResponse> {
  const body = decisionBodyFor(input.action, input.expectedDigest ?? "", input.content, input.meta);
  return decideApproval(input.sessionId, input.elicitationId, body);
}
