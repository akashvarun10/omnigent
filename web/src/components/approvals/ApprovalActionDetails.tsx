// Normalized details for an Approval Center action: what will run/change, the
// requester and thread, risk/approver requirements, expiry and connection state.

import { AlertTriangleIcon, ClockIcon, Link2Icon, ShieldAlertIcon, UnplugIcon } from "lucide-react";

import type { ApprovalAction, ApprovalTarget } from "@/lib/approvalsApi";

function targetSummary(target: ApprovalTarget): string {
  return target.summary ?? target.kind;
}

function TargetDetails({ target }: { target: ApprovalTarget }) {
  if (target.kind === "command" && typeof target.command === "string") {
    return (
      <div className="flex flex-col gap-1" data-testid="approval-target-command">
        <span className="text-muted-foreground text-sm">Proposed command</span>
        <pre className="max-h-64 overflow-auto rounded bg-muted px-2 py-1 font-mono text-sm whitespace-pre-wrap break-words">
          {target.command}
        </pre>
        {target.cwd ? (
          <span className="text-sm">
            cwd: <code className="rounded bg-muted px-1 py-0.5 font-mono">{target.cwd}</code>
          </span>
        ) : null}
      </div>
    );
  }
  if ((target.kind === "payment" || target.kind === "purchase") && target.amount !== undefined) {
    return (
      <div className="flex flex-col gap-1" data-testid="approval-target-payment">
        <span className="text-muted-foreground text-sm">Proposed payment</span>
        <div className="flex flex-wrap gap-x-3 gap-y-1 text-ui">
          <span>
            Amount:{" "}
            <strong>
              {String(target.currency ?? "")} {String(target.amount)}
            </strong>
          </span>
          <span>
            Recipient: <strong>{target.recipient ?? target.merchant ?? "Unknown"}</strong>
          </span>
        </div>
      </div>
    );
  }
  if (target.kind === "deletion") {
    const paths = Array.isArray(target.paths) ? target.paths : [];
    return (
      <div className="flex flex-col gap-1" data-testid="approval-target-deletion">
        <span className="text-muted-foreground text-sm">Deletion list</span>
        {paths.length > 0 ? (
          <ul className="flex flex-col gap-0.5 font-mono text-sm">
            {paths.map((path) => (
              <li key={path} className="break-all">
                {path}
              </li>
            ))}
          </ul>
        ) : (
          <span className="text-sm">{targetSummary(target)}</span>
        )}
      </div>
    );
  }
  if (target.kind === "deployment") {
    return (
      <div className="flex flex-col gap-1" data-testid="approval-target-deployment">
        <span className="text-muted-foreground text-sm">
          Deployment{target.service ? ` · ${target.service}` : ""}
          {target.environment ? ` · ${target.environment}` : ""}
        </span>
        {typeof target.diff === "string" && target.diff ? (
          <pre className="max-h-64 overflow-auto rounded bg-muted px-2 py-1 font-mono text-sm whitespace-pre-wrap break-words">
            {target.diff}
          </pre>
        ) : (
          <span className="text-sm">{targetSummary(target)}</span>
        )}
      </div>
    );
  }
  if (target.kind === "message") {
    return (
      <div className="flex flex-col gap-1" data-testid="approval-target-message">
        <span className="text-muted-foreground text-sm">Proposed message</span>
        <span className="text-sm">
          To: <strong>{target.recipient ?? target.recipients?.join(", ") ?? "recipient"}</strong>
        </span>
        {typeof target.body === "string" && target.body ? (
          <pre className="max-h-64 overflow-auto rounded bg-muted px-2 py-1 text-sm whitespace-pre-wrap break-words">
            {target.body}
          </pre>
        ) : null}
      </div>
    );
  }
  if (Array.isArray(target.paths) && target.paths.length > 0) {
    return (
      <div className="flex flex-col gap-1" data-testid="approval-target-files">
        <span className="text-muted-foreground text-sm">
          {target.kind === "file_edit" ? "Files to change" : "Affected paths"}
        </span>
        <ul className="flex flex-col gap-0.5 font-mono text-sm">
          {target.paths.map((path) => (
            <li key={path} className="break-all">
              {path}
            </li>
          ))}
        </ul>
      </div>
    );
  }
  return (
    <div className="text-sm" data-testid="approval-target-summary">
      {targetSummary(target)}
    </div>
  );
}

export function formatApprovalExpiry(expiresAt: number, nowMs = Date.now()): string {
  const remainingMs = expiresAt * 1000 - nowMs;
  if (remainingMs <= 0) return "Expired";
  const minutes = Math.ceil(remainingMs / 60_000);
  if (minutes < 60) return `Expires in ${minutes} min`;
  const hours = Math.ceil(minutes / 60);
  return `Expires in ${hours} h`;
}

export function ApprovalActionDetails({ action }: { action: ApprovalAction }) {
  const expired = action.status === "expired" || action.expires_at * 1000 <= Date.now();
  const disconnected = action.connection === "disconnected";
  const riskTone =
    action.risk === "critical" || action.risk === "high"
      ? "text-destructive"
      : "text-muted-foreground";
  return (
    <div className="flex flex-col gap-2" data-testid="approval-action-details">
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <span className={`inline-flex items-center gap-1 font-medium ${riskTone}`}>
          <ShieldAlertIcon className="size-3.5" />
          {action.risk} risk
        </span>
        <span className="text-muted-foreground">Required approver: {action.required_approver}</span>
        <span
          className={`inline-flex items-center gap-1 ${expired ? "text-destructive" : "text-muted-foreground"}`}
          data-testid="approval-action-expiry"
        >
          <ClockIcon className="size-3.5" />
          {formatApprovalExpiry(action.expires_at)}
        </span>
        {disconnected && (
          <span
            className="inline-flex items-center gap-1 text-destructive"
            data-testid="approval-action-disconnected"
          >
            <UnplugIcon className="size-3.5" />
            Agent disconnected
          </span>
        )}
      </div>
      {disconnected && (
        <div className="flex items-start gap-1.5 rounded bg-destructive/10 px-2 py-1 text-sm text-destructive">
          <AlertTriangleIcon className="mt-0.5 size-4 shrink-0" />
          <span>
            The runner is offline. You can still decide, but the paused operation may not resume
            until it reconnects.
          </span>
        </div>
      )}
      <div className="flex flex-wrap gap-x-4 gap-y-1 text-sm" data-testid="approval-action-context">
        <span>
          Bot: <strong>{action.bot.name ?? action.bot.agent_id ?? "Unknown"}</strong>
        </span>
        <span>
          Thread: <strong>{action.thread.title ?? action.thread.session_id}</strong>
        </span>
        {action.requester.user_id && (
          <span>
            Requester: <strong>{action.requester.user_id}</strong>
          </span>
        )}
        {(action.host.host_id || action.host.runner_id) && (
          <span>
            Host: <strong>{action.host.host_id ?? action.host.runner_id}</strong>
          </span>
        )}
      </div>
      <TargetDetails target={action.target} />
      {action.target.redacted && (
        <span className="text-muted-foreground text-xs">Secrets are redacted in this preview.</span>
      )}
      <a
        className="inline-flex w-fit items-center gap-1 text-sm underline"
        href={action.requester.link}
        data-testid="approval-action-source-link"
      >
        <Link2Icon className="size-3.5" />
        Open requesting turn
      </a>
    </div>
  );
}
