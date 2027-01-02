// Hand-written client for the `/v1/monitors` endpoints.

import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";

export type MonitorSourceType = "price" | "website" | "github" | "email" | "generic";
export type MonitorComparison =
  "below" | "above" | "at_or_below" | "at_or_above" | "equals" | "changed" | "exists";
export type MonitorState = "active" | "paused";

export interface Monitor {
  id: string;
  name: string;
  source_type: MonitorSourceType;
  source_config: Record<string, unknown>;
  extraction: Record<string, unknown>;
  comparison: MonitorComparison;
  threshold: number | null;
  quiet_hours: { start: string; end: string; timezone?: string } | null;
  timezone: string;
  cooldown_seconds: number;
  delivery: { destination: string; [key: string]: unknown };
  schedule_rrule: string | null;
  next_check_at: number | null;
  state: MonitorState;
  created_at: number;
  updated_at: number | null;
  last_check_at: number | null;
  last_status: "ok" | "unavailable" | "error" | "blocked" | null;
  last_error: string | null;
  last_value: number | null;
  last_value_text: string | null;
  last_successful_at: number | null;
  condition_active: boolean;
  armed: boolean;
  last_alerted_at: number | null;
  webhook_configured: boolean;
  webhook_path: string;
}

export interface MonitorObservation {
  id: string;
  monitor_id: string;
  observed_at: number;
  status: "ok" | "unavailable" | "error" | "blocked";
  value: number | null;
  value_text: string | null;
  source_url: string | null;
  evidence: Record<string, unknown> | null;
  error: string | null;
  created_at: number;
}

export interface MonitorEvent {
  id: string;
  monitor_id: string;
  event_key: string;
  kind: string;
  observed_at: number;
  previous_value: number | null;
  new_value: number | null;
  threshold: number | null;
  summary: string | null;
  source_url: string | null;
  observation_id: string | null;
  delivery_status: string;
  delivered_at: number | null;
  deliver_after: number | null;
  inbox_item_id: string | null;
  delivery_error: string | null;
  created_at: number;
}

export interface MonitorHistory {
  monitor: Monitor;
  observations: MonitorObservation[];
  events: MonitorEvent[];
}

export interface CreateMonitorInput {
  name: string;
  source_type: MonitorSourceType;
  source_config: Record<string, unknown>;
  extraction?: Record<string, unknown>;
  comparison: MonitorComparison;
  threshold?: number | null;
  quiet_hours?: { start: string; end: string } | null;
  timezone?: string;
  cooldown_seconds?: number;
  delivery: { destination: "inbox" | "dry_run" };
  schedule_rrule?: string | null;
  webhook_secret?: string | null;
}

async function jsonOrThrow<T>(res: Response): Promise<T> {
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as T;
}

export async function listMonitors(signal?: AbortSignal): Promise<Monitor[]> {
  const res = await authenticatedFetch("/v1/monitors", { signal });
  const body = await jsonOrThrow<{ monitors: Monitor[] }>(res);
  return body.monitors;
}

export async function createMonitor(input: CreateMonitorInput): Promise<Monitor> {
  const res = await authenticatedFetch("/v1/monitors", {
    method: "POST",
    retryRateLimited: true,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  return (await jsonOrThrow<{ monitor: Monitor }>(res)).monitor;
}

export async function updateMonitor(
  id: string,
  changes: Partial<{
    name: string;
    state: MonitorState;
    threshold: number | null;
    cooldown_seconds: number;
    delivery: { destination: string };
  }>,
): Promise<Monitor> {
  const res = await authenticatedFetch(`/v1/monitors/${encodeURIComponent(id)}`, {
    method: "PATCH",
    retryRateLimited: true,
    replaces: `monitor:${id}:settings`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(changes),
  });
  return (await jsonOrThrow<{ monitor: Monitor }>(res)).monitor;
}

export async function pauseMonitor(id: string): Promise<Monitor> {
  const res = await authenticatedFetch(`/v1/monitors/${encodeURIComponent(id)}/pause`, {
    method: "POST",
    retryRateLimited: true,
    replaces: `monitor:${id}:state`,
  });
  return (await jsonOrThrow<{ monitor: Monitor }>(res)).monitor;
}

export async function resumeMonitor(id: string): Promise<Monitor> {
  const res = await authenticatedFetch(`/v1/monitors/${encodeURIComponent(id)}/resume`, {
    method: "POST",
    retryRateLimited: true,
    replaces: `monitor:${id}:state`,
  });
  return (await jsonOrThrow<{ monitor: Monitor }>(res)).monitor;
}

export interface MonitorTestResult {
  status: string;
  value: number | null;
  value_text: string | null;
  would_alert: boolean;
  summary: string | null;
  quiet_hours: boolean;
  events: { kind: string; delivery_status: string; summary: string }[];
}

export async function testMonitor(
  id: string,
  input: { status?: string; value?: number | null; value_text?: string | null },
): Promise<MonitorTestResult> {
  const res = await authenticatedFetch(`/v1/monitors/${encodeURIComponent(id)}/test`, {
    method: "POST",
    retryRateLimited: true,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  return (await jsonOrThrow<{ result: MonitorTestResult }>(res)).result;
}

export async function getMonitorHistory(id: string): Promise<MonitorHistory> {
  const res = await authenticatedFetch(`/v1/monitors/${encodeURIComponent(id)}/history`);
  return jsonOrThrow<MonitorHistory>(res);
}
