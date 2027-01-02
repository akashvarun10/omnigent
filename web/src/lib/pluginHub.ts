import { authenticatedFetch } from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/apiError";

export const PLUGIN_RUNTIMES = [
  ["claude", "Claude Code"],
  ["codex", "Codex"],
  ["antigravity", "Antigravity"],
  ["hermes", "Hermes"],
  ["pi", "Pi"],
] as const;

export type PluginRuntime = (typeof PLUGIN_RUNTIMES)[number][0];

export interface PluginPermission {
  id: string;
  label: string;
  description: string;
}

export interface PluginAuth {
  method: string;
  refs: string[];
  scopes: string[];
}

export interface PluginHealth {
  status: string;
  installed?: boolean;
  installed_version?: string | null;
  enabled?: boolean;
  binary_ok?: boolean;
  missing_binaries?: string[];
  auth?: { state?: string; ref?: string | null; expires_at?: number | null };
  checked_at?: number;
  diagnostics?: string[];
  error?: string;
  remedy?: string;
}

export interface BotPluginItem {
  id: string;
  name: string;
  version: string;
  source: string;
  marketplace: string;
  description: string;
  supported_harnesses: string[];
  auth: PluginAuth;
  permissions: PluginPermission[];
  required_binaries: string[];
  required_binaries_by_harness?: Record<string, string[]>;
  compatible: boolean;
  installed_on_host: boolean;
  installed_version?: string | null;
  enabled_for_bot: boolean;
  connection_id: string | null;
  auth_ref: string | null;
  host_id: string;
  harness: string;
  status: string;
  remedy?: string | null;
  health?: PluginHealth;
  operation_status?: string;
  previous_version?: string | null;
}

export interface InstalledPluginRow {
  id?: string | null;
  name: string;
  version?: string | null;
  marketplace?: string;
  harness: string;
  enabled?: boolean;
  description?: string | null;
}

export interface BotPluginsResponse {
  bot_id: string;
  host_id: string;
  harness: string;
  catalog: BotPluginItem[];
  installed: InstalledPluginRow[];
  connections: {
    connection_id: string;
    plugin_id: string;
    harness: string;
    host_id: string;
    auth_ref: string | null;
    enabled_for_bot: boolean;
  }[];
}

export interface PluginActionPayload {
  host_id: string;
  harness: string;
}

export interface PluginInstallPayload extends PluginActionPayload {
  auth_ref?: string;
  connection_id?: string;
  confirm_permissions: boolean;
}

export function pluginRuntimeForHarness(harness: string | null | undefined): PluginRuntime {
  const normalized = (harness ?? "").trim().toLowerCase();
  if (normalized.startsWith("claude")) return "claude";
  if (normalized.startsWith("codex")) return "codex";
  if (normalized.startsWith("antigravity") || normalized === "agy" || normalized === "agy-native")
    return "antigravity";
  if (normalized.startsWith("hermes")) return "hermes";
  if (normalized.startsWith("pi")) return "pi";
  return "claude";
}

export function pluginStatusLabel(status: string): string {
  switch (status) {
    case "ready":
      return "Ready";
    case "needs_sign_in":
      return "Needs sign-in";
    case "incompatible":
      return "Incompatible";
    case "failed":
      return "Failed";
    case "disabled":
      return "Disabled for bot";
    case "not_installed":
      return "Not installed";
    case "unsupported":
      return "Unsupported";
    default:
      return status || "Unknown";
  }
}

export async function fetchBotPlugins(
  botId: string,
  options: {
    hostId: string;
    harness: string;
    query?: string;
    refresh?: boolean;
    signal?: AbortSignal;
  },
): Promise<BotPluginsResponse> {
  const params = new URLSearchParams({ host_id: options.hostId, harness: options.harness });
  if (options.query) params.set("query", options.query);
  if (options.refresh) params.set("refresh", "true");
  const response = await authenticatedFetch(
    `/v1/bots/${encodeURIComponent(botId)}/plugins?${params}`,
    options.signal ? { signal: options.signal } : undefined,
  );
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as BotPluginsResponse;
}

async function postPluginAction<T>(
  path: string,
  payload: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const response = await authenticatedFetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    ...(signal ? { signal } : {}),
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as T;
}

export function installBotPlugin(
  botId: string,
  pluginId: string,
  payload: PluginInstallPayload,
  signal?: AbortSignal,
) {
  return postPluginAction<{ plugin: BotPluginItem }>(
    `/v1/bots/${encodeURIComponent(botId)}/plugins/${encodeURIComponent(pluginId)}/install`,
    payload,
    signal,
  );
}

export function setBotPluginEnabled(
  botId: string,
  pluginId: string,
  payload: PluginActionPayload & { enabled: boolean },
  signal?: AbortSignal,
) {
  const action = payload.enabled ? "enable" : "disable";
  return postPluginAction<{ plugin: BotPluginItem }>(
    `/v1/bots/${encodeURIComponent(botId)}/plugins/${encodeURIComponent(pluginId)}/${action}`,
    { host_id: payload.host_id, harness: payload.harness },
    signal,
  );
}

export function upgradeBotPlugin(
  botId: string,
  pluginId: string,
  payload: PluginActionPayload & { confirm_permissions: boolean },
  signal?: AbortSignal,
) {
  return postPluginAction<{ plugin: BotPluginItem }>(
    `/v1/bots/${encodeURIComponent(botId)}/plugins/${encodeURIComponent(pluginId)}/upgrade`,
    payload,
    signal,
  );
}

export function probeBotPlugin(
  botId: string,
  pluginId: string,
  payload: PluginActionPayload,
  signal?: AbortSignal,
) {
  return postPluginAction<{ plugin: BotPluginItem }>(
    `/v1/bots/${encodeURIComponent(botId)}/plugins/${encodeURIComponent(pluginId)}/probe`,
    payload,
    signal,
  );
}

export function rollbackBotPlugin(
  botId: string,
  pluginId: string,
  payload: PluginActionPayload,
  signal?: AbortSignal,
) {
  return postPluginAction<{ plugin: BotPluginItem }>(
    `/v1/bots/${encodeURIComponent(botId)}/plugins/${encodeURIComponent(pluginId)}/rollback`,
    payload,
    signal,
  );
}
