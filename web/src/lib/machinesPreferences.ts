// Device-local layout and per-host workspace choices for the Machines page.
// Keyed by durable server + current user so two accounts or servers on the same
// browser never share a layout, while another window on this device does.

import { durableServerScope } from "@/lib/durableServerScope";
import { getCurrentUserId } from "@/lib/identity";

const STORAGE_KEY = "omnigent:machines-layout:v1";

export interface MachinesLayoutState {
  search: string;
  collapsedGroups: string[];
  selectedHostId: string | null;
  workspacesByHost: Record<string, string>;
}

const DEFAULT_STATE: MachinesLayoutState = {
  search: "",
  collapsedGroups: [],
  selectedHostId: null,
  workspacesByHost: {},
};

function storageKey(): string {
  const server = durableServerScope() ?? "local";
  const user = getCurrentUserId() ?? "local";
  return `${STORAGE_KEY}:${JSON.stringify([server, user])}`;
}

function sanitize(raw: unknown): MachinesLayoutState {
  if (raw === null || typeof raw !== "object") return { ...DEFAULT_STATE };
  const value = raw as Record<string, unknown>;
  const workspaces: Record<string, string> = {};
  if (value.workspacesByHost && typeof value.workspacesByHost === "object") {
    for (const [hostId, path] of Object.entries(value.workspacesByHost)) {
      if (typeof path === "string" && path.trim()) workspaces[hostId] = path;
    }
  }
  return {
    search: typeof value.search === "string" ? value.search : "",
    collapsedGroups: Array.isArray(value.collapsedGroups)
      ? value.collapsedGroups.filter((group): group is string => typeof group === "string")
      : [],
    selectedHostId: typeof value.selectedHostId === "string" ? value.selectedHostId : null,
    workspacesByHost: workspaces,
  };
}

export function readMachinesLayout(): MachinesLayoutState {
  if (typeof window === "undefined") return { ...DEFAULT_STATE };
  try {
    const raw = window.localStorage.getItem(storageKey());
    if (!raw) return { ...DEFAULT_STATE };
    return sanitize(JSON.parse(raw));
  } catch {
    return { ...DEFAULT_STATE };
  }
}

export function writeMachinesLayout(state: MachinesLayoutState): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(storageKey(), JSON.stringify(sanitize(state)));
  } catch {
    // Storage quota or access failures must not break the inventory page.
  }
}

export function hostWorkspacePreference(state: MachinesLayoutState, hostId: string): string {
  return state.workspacesByHost[hostId] ?? "";
}

export function withHostWorkspacePreference(
  state: MachinesLayoutState,
  hostId: string,
  workspace: string,
): MachinesLayoutState {
  const trimmed = workspace.trim();
  const entries = Object.entries(state.workspacesByHost).filter(([key]) => key !== hostId);
  if (trimmed) entries.push([hostId, trimmed]);
  return { ...state, workspacesByHost: Object.fromEntries(entries) };
}

export function resetMachinesPreferencesForTests(): void {
  if (typeof window === "undefined") return;
  try {
    const prefix = `${STORAGE_KEY}:`;
    const keys: string[] = [];
    for (let index = 0; index < window.localStorage.length; index++) {
      const key = window.localStorage.key(index);
      if (key?.startsWith(prefix)) keys.push(key);
    }
    for (const key of keys) window.localStorage.removeItem(key);
  } catch {
    // Ignore storage access failures in tests.
  }
}
