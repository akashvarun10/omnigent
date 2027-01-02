// One inventory for local and remote machines: grouping, health, sessions,
// per-device workspaces, reconnect, disconnect/revoke and destination checks.

import { useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import {
  ActivityIcon,
  AlertTriangleIcon,
  CheckCircle2Icon,
  ChevronDownIcon,
  ChevronRightIcon,
  FolderOpenIcon,
  Loader2Icon,
  MonitorCloudIcon,
  MonitorIcon,
  PowerOffIcon,
  RefreshCwIcon,
  SearchIcon,
  ServerIcon,
  ShieldOffIcon,
  XCircleIcon,
} from "lucide-react";

import { PageScroll } from "@/components/PageScroll";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { useConversations, type Conversation } from "@/hooks/useConversations";
import {
  disconnectHost,
  fetchHostDiagnostics,
  preflightHostHandoff,
  reconnectHostSession,
  revokeHost,
  useHosts,
  type HandoffPreflightResult,
  type Host,
  type HostDiagnosticCheck,
  type HostDiagnostics,
  type HostKind,
} from "@/hooks/useHosts";
import { useRecentWorkspaces } from "@/hooks/useRecentWorkspaces";
import { fetchTerminals, findAgentTerminal, terminalTabKey } from "@/hooks/useTerminals";
import { useOmnigentPageView } from "@/lib/analytics";
import { Link, useNavigate } from "@/lib/routing";
import { writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import {
  readMachinesLayout,
  withHostWorkspacePreference,
  writeMachinesLayout,
  type MachinesLayoutState,
} from "@/lib/machinesPreferences";
import { WorkspacePathField } from "@/shell/WorkspacePathField";
import { WorkspacePickerDialog } from "@/shell/WorkspacePickerDialog";

const GROUP_META: Record<HostKind, { label: string; description: string }> = {
  mac: { label: "Mac", description: "Local macOS machines" },
  vps: { label: "VPS", description: "Linux and remote servers" },
  cloud: { label: "Cloud", description: "Server-managed sandboxes" },
  host: { label: "Other hosts", description: "Unclassified or older hosts" },
};

const GROUP_ORDER: HostKind[] = ["mac", "vps", "cloud", "host"];

function hostKind(host: Host): HostKind {
  return host.host_kind ?? (host.sandbox_provider ? "cloud" : "host");
}

function heartbeatLabel(host: Host): string {
  const seconds = host.last_heartbeat_age_s;
  if (seconds === undefined) return "heartbeat unknown";
  if (seconds < 5) return "heartbeat just now";
  if (seconds < 60) return `heartbeat ${seconds}s ago`;
  const minutes = Math.floor(seconds / 60);
  return `heartbeat ${minutes}m ago`;
}

function hostMatches(host: Host, query: string): boolean {
  if (!query) return true;
  const needle = query.toLowerCase();
  const haystack = [
    host.name,
    host.machine_label,
    host.host_kind,
    host.platform,
    host.owner,
    ...(host.capabilities ?? []),
    ...(host.available_runtimes ?? []),
  ]
    .filter(Boolean)
    .join(" ")
    .toLowerCase();
  return haystack.includes(needle);
}

function HostIcon({ kind }: { kind: HostKind }) {
  if (kind === "cloud") return <MonitorCloudIcon className="size-4 text-muted-foreground" />;
  if (kind === "mac" || kind === "vps")
    return <MonitorIcon className="size-4 text-muted-foreground" />;
  return <ServerIcon className="size-4 text-muted-foreground" />;
}

function StatusDot({ online }: { online: boolean }) {
  return (
    <span
      aria-hidden="true"
      className={`inline-block size-2 rounded-full ${online ? "bg-green-500" : "bg-muted-foreground/50"}`}
    />
  );
}

function CheckBadge({ check }: { check: HostDiagnosticCheck }) {
  const pass = check.status === "pass" || check.status === "ok" || check.status === "connected";
  const unverified = check.status === "unverified";
  return (
    <li
      className="flex items-start gap-2 rounded-md border p-2 text-xs"
      data-testid={`handoff-check-${check.name}`}
    >
      {pass ? (
        <CheckCircle2Icon className="mt-0.5 size-3.5 shrink-0 text-green-600" />
      ) : unverified ? (
        <AlertTriangleIcon className="mt-0.5 size-3.5 shrink-0 text-amber-600" />
      ) : (
        <XCircleIcon className="mt-0.5 size-3.5 shrink-0 text-destructive" />
      )}
      <span>
        <span className="font-medium">{check.name.replaceAll("_", " ")}</span>
        <span className="text-muted-foreground"> · {check.status}</span>
        <span className="block text-muted-foreground">{check.detail}</span>
      </span>
    </li>
  );
}

function HostWorkspaceEditor({
  host,
  workspace,
  onSave,
}: {
  host: Host;
  workspace: string;
  onSave: (path: string) => void;
}) {
  const { recent, addRecent } = useRecentWorkspaces(host.host_id);
  const [value, setValue] = useState(workspace);
  const [browsing, setBrowsing] = useState(false);
  const [saved, setSaved] = useState(false);
  const save = () => {
    const trimmed = value.trim();
    addRecent(trimmed);
    onSave(trimmed);
    setSaved(true);
  };
  return (
    <div className="flex flex-col gap-2 rounded-md border bg-muted/20 p-3">
      <div className="flex items-center justify-between gap-2">
        <span className="flex items-center gap-1.5 text-xs font-medium">
          <FolderOpenIcon className="size-3.5 text-muted-foreground" />
          Workspace on this host
        </span>
        {saved && <span className="text-[11px] text-muted-foreground">Saved on this device</span>}
      </div>
      <WorkspacePathField
        hostId={host.host_id}
        value={value}
        onChange={(path) => {
          setValue(path);
          setSaved(false);
        }}
        onBrowse={() => setBrowsing(true)}
        onCommit={(path) => {
          setValue(path);
          setBrowsing(true);
        }}
        recent={recent}
        placeholder="/path/on/this/host"
      />
      <div className="flex items-center gap-2">
        <Button size="xs" variant="outline" onClick={save} disabled={!value.trim()}>
          Save workspace
        </Button>
        {workspace && (
          <span className="truncate text-[11px] text-muted-foreground" title={workspace}>
            Preferred: {workspace}
          </span>
        )}
      </div>
      <WorkspacePickerDialog
        open={browsing}
        onOpenChange={setBrowsing}
        hostId={host.host_id}
        initialPath={value.trim()}
        onConfirm={(path) => {
          setValue(path);
          setSaved(false);
        }}
      />
    </div>
  );
}

export function MachinesPage() {
  useOmnigentPageView("machines");
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const { data: hosts = [], isLoading } = useHosts({ includeSandbox: true });
  const conversationsQuery = useConversations("", false, { enabled: true });
  const [layout, setLayout] = useState<MachinesLayoutState>(() => readMachinesLayout());
  const updateLayout = (next: MachinesLayoutState) => {
    setLayout(next);
    writeMachinesLayout(next);
  };
  const [diagnostics, setDiagnostics] = useState<Record<string, HostDiagnostics>>({});
  const [diagnosticsLoading, setDiagnosticsLoading] = useState<Record<string, boolean>>({});
  const [controlTarget, setControlTarget] = useState<{
    host: Host;
    action: "disconnect" | "revoke";
  } | null>(null);
  const [controlBusy, setControlBusy] = useState(false);
  const [controlError, setControlError] = useState<string | null>(null);
  const [reconnectingSession, setReconnectingSession] = useState<string | null>(null);
  const [handoffSessionId, setHandoffSessionId] = useState("");
  const [handoffHostId, setHandoffHostId] = useState("");
  const [handoffWorkspace, setHandoffWorkspace] = useState("");
  const [handoffResult, setHandoffResult] = useState<HandoffPreflightResult | null>(null);
  const [handoffError, setHandoffError] = useState<string | null>(null);
  const [handoffLoading, setHandoffLoading] = useState(false);

  const conversations = useMemo<Conversation[]>(
    () => conversationsQuery.data?.pages.flatMap((page) => page.data) ?? [],
    [conversationsQuery.data],
  );
  const sessionsByHost = useMemo(() => {
    const map = new Map<string, Conversation[]>();
    for (const conversation of conversations) {
      if (!conversation.host_id) continue;
      const list = map.get(conversation.host_id) ?? [];
      list.push(conversation);
      map.set(conversation.host_id, list);
    }
    return map;
  }, [conversations]);

  const filteredHosts = hosts.filter((host) => hostMatches(host, layout.search.trim()));
  const grouped = GROUP_ORDER.map((kind) => ({
    kind,
    hosts: filteredHosts.filter((host) => hostKind(host) === kind),
  })).filter((group) => group.hosts.length > 0);

  const moveCandidates = conversations.filter(
    (conversation) => Boolean(conversation.host_id) && !conversation.archived,
  );
  const selectedHandoffSession = moveCandidates.find(
    (conversation) => conversation.id === handoffSessionId,
  );
  const handoffDestinations = hosts.filter(
    (host) => host.status === "online" && host.host_id !== selectedHandoffSession?.host_id,
  );

  const toggleGroup = (kind: HostKind) => {
    const collapsed = layout.collapsedGroups.includes(kind)
      ? layout.collapsedGroups.filter((group) => group !== kind)
      : [...layout.collapsedGroups, kind];
    updateLayout({ ...layout, collapsedGroups: collapsed });
  };

  const checkHealth = async (host: Host) => {
    setDiagnosticsLoading((current) => ({ ...current, [host.host_id]: true }));
    try {
      const result = await fetchHostDiagnostics(host.host_id);
      setDiagnostics((current) => ({ ...current, [host.host_id]: result }));
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "Couldn't load host health.");
    } finally {
      setDiagnosticsLoading((current) => ({ ...current, [host.host_id]: false }));
    }
  };

  const confirmControl = async () => {
    if (!controlTarget) return;
    setControlBusy(true);
    setControlError(null);
    try {
      const { host, action } = controlTarget;
      const result =
        action === "revoke" ? await revokeHost(host.host_id) : await disconnectHost(host.host_id);
      toast.success(
        action === "revoke"
          ? `Revoked ${host.name}`
          : result.disconnected
            ? `Disconnected ${host.name}`
            : `${host.name} was already offline`,
      );
      setControlTarget(null);
      void queryClient.invalidateQueries({ queryKey: ["hosts"] });
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
    } catch (error) {
      setControlError(error instanceof Error ? error.message : "Couldn't update host access.");
    } finally {
      setControlBusy(false);
    }
  };

  const reconnectSession = async (host: Host, session: Conversation) => {
    setReconnectingSession(session.id);
    try {
      const result = await reconnectHostSession(host.host_id, session.id);
      if (!result.reconnected) {
        throw new Error(
          `Existing runner is unavailable (${result.runner_status}); no new runner was created.`,
        );
      }
      const terminals = await fetchTerminals(session.id);
      const terminal = findAgentTerminal(terminals) ?? terminals[0];
      if (!terminal) {
        throw new Error(
          "The existing runner is alive, but no existing terminal is available to attach. No new runner was created.",
        );
      }
      const key = terminalTabKey(terminal);
      if (session.labels?.["omnigent.ui"] === "terminal") {
        try {
          window.sessionStorage.setItem(`omnigent.web.panel-key:${session.id}`, key);
        } catch {
          // Session storage is optional; the URL still opens the terminal view.
        }
        navigate(`/c/${encodeURIComponent(session.id)}?view=terminal`);
      } else {
        writeSessionWorkspaceState(session.id, {
          open: true,
          selectedFilePath: null,
          selectedTerminalKey: key,
        });
        navigate(`/c/${encodeURIComponent(session.id)}`);
      }
      toast.success("Opening the existing terminal — no new runner was created.");
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "Couldn't reconnect the session.");
    } finally {
      setReconnectingSession(null);
    }
  };

  const runHandoffPreflight = async () => {
    if (!handoffSessionId || !handoffHostId || !handoffWorkspace.trim()) return;
    setHandoffLoading(true);
    setHandoffError(null);
    setHandoffResult(null);
    try {
      const result = await preflightHostHandoff(handoffHostId, {
        session_id: handoffSessionId,
        workspace: handoffWorkspace.trim(),
      });
      setHandoffResult(result);
    } catch (error) {
      setHandoffError(error instanceof Error ? error.message : "Couldn't check destination.");
    } finally {
      setHandoffLoading(false);
    }
  };

  return (
    <PageScroll
      maxWidthClassName="max-w-5xl"
      contentClassName="px-4 md:px-8"
      data-testid="machines-page"
    >
      <div className="flex flex-col gap-1">
        <h1 className="text-2xl font-medium">Machines</h1>
        <p className="text-sm text-muted-foreground">
          Local and remote hosts in one place. Reconnect keeps work on its current machine; moving
          work requires destination checks first.
        </p>
      </div>

      <div className="relative mt-5 max-w-md">
        <SearchIcon
          aria-hidden="true"
          className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-muted-foreground"
        />
        <Input
          aria-label="Search machines and sessions"
          placeholder="Search by machine, platform, capability or runtime"
          className="pl-8"
          value={layout.search}
          onChange={(event) => updateLayout({ ...layout, search: event.target.value })}
        />
      </div>

      {isLoading && (
        <div className="mt-6 flex items-center gap-2 text-sm text-muted-foreground">
          <Loader2Icon className="size-4 animate-spin" />
          Loading machines…
        </div>
      )}
      {!isLoading && hosts.length === 0 && (
        <div className="mt-6 rounded-lg border border-dashed p-6 text-sm text-muted-foreground">
          No machines connected yet. Run <code>omnigent host</code> on a machine to add it here.
        </div>
      )}

      <div className="mt-6 flex flex-col gap-6">
        {grouped.map(({ kind, hosts: groupHosts }) => {
          const collapsed = layout.collapsedGroups.includes(kind);
          const meta = GROUP_META[kind];
          return (
            <section key={kind} data-testid={`machines-group-${kind}`}>
              <button
                type="button"
                className="flex w-full items-center gap-2 rounded-md py-1 text-left"
                aria-expanded={!collapsed}
                onClick={() => toggleGroup(kind)}
              >
                {collapsed ? (
                  <ChevronRightIcon className="size-4 text-muted-foreground" />
                ) : (
                  <ChevronDownIcon className="size-4 text-muted-foreground" />
                )}
                <h2 className="text-sm font-medium">{meta.label}</h2>
                <span className="text-xs text-muted-foreground">
                  {groupHosts.length} · {meta.description}
                </span>
              </button>
              {!collapsed && (
                <div className="mt-2 grid gap-4 md:grid-cols-2">
                  {groupHosts.map((host) => {
                    const online = host.status === "online";
                    const kindOfHost = hostKind(host);
                    const hostSessions = sessionsByHost.get(host.host_id) ?? [];
                    const counts = host.session_counts;
                    const totalSessions = Math.max(counts?.total ?? 0, hostSessions.length);
                    const runtimes =
                      host.available_runtimes !== undefined && host.available_runtimes !== null
                        ? host.available_runtimes
                        : host.configured_harnesses
                          ? Object.entries(host.configured_harnesses)
                              .filter(([, value]) => value === true)
                              .map(([name]) => name)
                          : null;
                    const health = diagnostics[host.host_id];
                    const healthBusy = diagnosticsLoading[host.host_id];
                    const workspace = layout.workspacesByHost[host.host_id] ?? "";
                    const selected = layout.selectedHostId === host.host_id;
                    return (
                      <article
                        key={host.host_id}
                        data-testid={`machine-card-${host.host_id}`}
                        className={`flex flex-col gap-3 rounded-lg border p-4 ${
                          selected ? "border-primary/60 ring-1 ring-primary/20" : ""
                        }`}
                        onClick={() => updateLayout({ ...layout, selectedHostId: host.host_id })}
                      >
                        <div className="flex items-start justify-between gap-2">
                          <div className="flex min-w-0 items-start gap-2">
                            <HostIcon kind={kindOfHost} />
                            <div className="min-w-0">
                              <div className="flex items-center gap-2">
                                <h3 className="truncate text-sm font-medium">
                                  {host.machine_label ?? host.name}
                                </h3>
                                <StatusDot online={online} />
                                <span className="text-[11px] text-muted-foreground">
                                  {online ? "online" : "offline"}
                                </span>
                              </div>
                              <p className="truncate text-xs text-muted-foreground">
                                {host.name} · {host.platform ?? "platform unknown"} ·{" "}
                                {heartbeatLabel(host)}
                              </p>
                            </div>
                          </div>
                          <span className="rounded-full border px-2 py-0.5 text-[10px] uppercase tracking-wide text-muted-foreground">
                            {GROUP_META[kindOfHost].label}
                          </span>
                        </div>

                        <div className="grid grid-cols-2 gap-2 text-xs">
                          <div className="rounded-md bg-muted/30 p-2">
                            <span className="block text-muted-foreground">Sessions</span>
                            <span className="font-medium">
                              {counts?.active ?? 0} active · {totalSessions} total
                            </span>
                          </div>
                          <div className="rounded-md bg-muted/30 p-2">
                            <span className="block text-muted-foreground">Runtimes</span>
                            <span className="font-medium">
                              {runtimes === null
                                ? "unknown"
                                : runtimes.length > 0
                                  ? runtimes.join(", ")
                                  : "none ready"}
                            </span>
                          </div>
                        </div>

                        {host.capabilities && host.capabilities.length > 0 && (
                          <div className="flex flex-wrap gap-1">
                            {host.capabilities.slice(0, 6).map((capability) => (
                              <span
                                key={capability}
                                className="rounded bg-muted px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground"
                              >
                                {capability}
                              </span>
                            ))}
                            {host.capabilities.length > 6 && (
                              <span className="text-[10px] text-muted-foreground">
                                +{host.capabilities.length - 6} more
                              </span>
                            )}
                          </div>
                        )}

                        <div className="flex flex-wrap items-center gap-2">
                          <Button
                            size="xs"
                            variant="outline"
                            onClick={(event) => {
                              event.stopPropagation();
                              void checkHealth(host);
                            }}
                            disabled={healthBusy}
                          >
                            {healthBusy ? (
                              <Loader2Icon className="size-3.5 animate-spin" />
                            ) : (
                              <ActivityIcon className="size-3.5" />
                            )}
                            Health
                          </Button>
                          {online && (
                            <Button
                              size="xs"
                              variant="outline"
                              onClick={(event) => {
                                event.stopPropagation();
                                setControlError(null);
                                setControlTarget({ host, action: "disconnect" });
                              }}
                            >
                              <PowerOffIcon className="size-3.5" />
                              Disconnect
                            </Button>
                          )}
                          <Button
                            size="xs"
                            variant="destructive"
                            onClick={(event) => {
                              event.stopPropagation();
                              setControlError(null);
                              setControlTarget({ host, action: "revoke" });
                            }}
                          >
                            <ShieldOffIcon className="size-3.5" />
                            Revoke
                          </Button>
                        </div>

                        {health && (
                          <div
                            className="rounded-md border bg-background p-2 text-xs"
                            data-testid={`machine-diagnostics-${host.host_id}`}
                          >
                            <div className="flex items-center justify-between gap-2">
                              <span className="font-medium">
                                Health · {health.status}
                                {health.version ? ` · v${health.version}` : ""}
                              </span>
                              <Button
                                size="icon-xs"
                                variant="ghost"
                                aria-label="Refresh health"
                                onClick={(event) => {
                                  event.stopPropagation();
                                  void checkHealth(host);
                                }}
                              >
                                <RefreshCwIcon className="size-3" />
                              </Button>
                            </div>
                            <ul className="mt-1.5 flex flex-col gap-1">
                              {health.checks.map((check) => (
                                <CheckBadge key={check.name} check={check} />
                              ))}
                            </ul>
                          </div>
                        )}

                        <HostWorkspaceEditor
                          key={host.host_id}
                          host={host}
                          workspace={workspace}
                          onSave={(path) =>
                            updateLayout(withHostWorkspacePreference(layout, host.host_id, path))
                          }
                        />

                        <div className="flex flex-col gap-1.5">
                          <span className="text-xs font-medium">
                            Sessions on this host ({hostSessions.length})
                          </span>
                          {hostSessions.length === 0 ? (
                            <p className="text-xs text-muted-foreground">No bound sessions.</p>
                          ) : (
                            <ul className="flex flex-col gap-1">
                              {hostSessions.slice(0, 5).map((session) => (
                                <li
                                  key={session.id}
                                  className="flex items-center gap-2 rounded-md border px-2 py-1.5 text-xs"
                                >
                                  <div className="min-w-0 flex-1">
                                    <Link
                                      to={`/c/${encodeURIComponent(session.id)}`}
                                      className="block truncate font-medium hover:underline"
                                      onClick={(event) => event.stopPropagation()}
                                    >
                                      {session.title || "Untitled session"}
                                    </Link>
                                    <span className="block truncate text-[11px] text-muted-foreground">
                                      {session.workspace ?? "no workspace"}
                                      {session.git_branch ? ` · ${session.git_branch}` : ""}
                                    </span>
                                  </div>
                                  <span className="shrink-0 text-[11px] text-muted-foreground">
                                    {session.status ?? "idle"}
                                  </span>
                                  {online && session.runner_id && (
                                    <Button
                                      size="xs"
                                      variant="ghost"
                                      disabled={reconnectingSession === session.id}
                                      onClick={(event) => {
                                        event.stopPropagation();
                                        void reconnectSession(host, session);
                                      }}
                                    >
                                      {reconnectingSession === session.id ? (
                                        <Loader2Icon className="size-3 animate-spin" />
                                      ) : (
                                        <RefreshCwIcon className="size-3" />
                                      )}
                                      Reconnect
                                    </Button>
                                  )}
                                </li>
                              ))}
                              {hostSessions.length > 5 && (
                                <li className="text-[11px] text-muted-foreground">
                                  +{hostSessions.length - 5} more sessions
                                </li>
                              )}
                            </ul>
                          )}
                        </div>
                      </article>
                    );
                  })}
                </div>
              )}
            </section>
          );
        })}
      </div>

      <section className="mt-8 rounded-lg border p-4" data-testid="handoff-preflight">
        <div className="flex flex-col gap-1">
          <h2 className="text-sm font-medium">Check before moving work</h2>
          <p className="text-xs text-muted-foreground">
            Reconnect stays on the same machine. Moving to another machine checks the selected
            destination workspace, repository branch, required runtime credentials and artifact
            conflicts before handoff. Unverified checks block moving.
          </p>
        </div>
        <div className="mt-3 grid gap-3 md:grid-cols-3">
          <label className="flex flex-col gap-1 text-xs">
            <span className="font-medium text-muted-foreground">Session</span>
            <select
              aria-label="Session to check"
              className="h-8 rounded-md border bg-background px-2 text-xs"
              value={handoffSessionId}
              onChange={(event) => {
                const sessionId = event.target.value;
                setHandoffSessionId(sessionId);
                setHandoffResult(null);
                setHandoffError(null);
                const session = moveCandidates.find((item) => item.id === sessionId);
                if (!session?.host_id) return;
                const destination = hosts.find(
                  (host) => host.status === "online" && host.host_id !== session.host_id,
                );
                if (destination) {
                  setHandoffHostId(destination.host_id);
                  setHandoffWorkspace(
                    layout.workspacesByHost[destination.host_id] ?? session.workspace ?? "",
                  );
                }
              }}
            >
              <option value="">Select a session</option>
              {moveCandidates.map((session) => (
                <option key={session.id} value={session.id}>
                  {session.title || "Untitled session"} ({session.host_id})
                </option>
              ))}
            </select>
          </label>
          <label className="flex flex-col gap-1 text-xs">
            <span className="font-medium text-muted-foreground">Destination host</span>
            <select
              aria-label="Destination host"
              className="h-8 rounded-md border bg-background px-2 text-xs"
              value={handoffHostId}
              onChange={(event) => {
                const nextHostId = event.target.value;
                setHandoffHostId(nextHostId);
                setHandoffResult(null);
                setHandoffError(null);
                const session = moveCandidates.find((item) => item.id === handoffSessionId);
                const preferred = nextHostId
                  ? layout.workspacesByHost[nextHostId] || session?.workspace || ""
                  : "";
                setHandoffWorkspace(preferred);
              }}
            >
              <option value="">Select a destination host</option>
              {handoffDestinations.map((host) => (
                <option key={host.host_id} value={host.host_id}>
                  {host.machine_label ?? host.name} ({GROUP_META[hostKind(host)].label})
                </option>
              ))}
            </select>
          </label>
          <label className="flex flex-col gap-1 text-xs">
            <span className="font-medium text-muted-foreground">Destination workspace</span>
            <Input
              aria-label="Destination workspace"
              className="h-8 text-xs"
              value={handoffWorkspace}
              onChange={(event) => {
                setHandoffWorkspace(event.target.value);
                setHandoffResult(null);
                setHandoffError(null);
              }}
              placeholder="/path/on/destination"
            />
          </label>
        </div>
        <div className="mt-3 flex items-center gap-2">
          <Button
            size="sm"
            variant="outline"
            onClick={() => void runHandoffPreflight()}
            disabled={
              handoffLoading || !handoffSessionId || !handoffHostId || !handoffWorkspace.trim()
            }
          >
            {handoffLoading ? (
              <Loader2Icon className="size-3.5 animate-spin" />
            ) : (
              <CheckCircle2Icon className="size-3.5" />
            )}
            Check destination
          </Button>
        </div>
        {handoffError && (
          <p className="mt-2 text-xs text-destructive" role="alert">
            <AlertTriangleIcon className="mr-1 inline size-3.5" />
            {handoffError}
          </p>
        )}
        {handoffResult && (
          <div className="mt-3 flex flex-col gap-2" data-testid="handoff-result">
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <span className="rounded-full border px-2 py-0.5 font-medium">
                {handoffResult.mode === "reconnect" ? "Reconnect" : "Move work"}
              </span>
              <span
                className={`font-medium ${
                  handoffResult.allowed
                    ? "text-green-600"
                    : handoffResult.checks.some((check) => check.status === "fail")
                      ? "text-destructive"
                      : "text-amber-600"
                }`}
              >
                {handoffResult.allowed
                  ? "Ready"
                  : handoffResult.checks.some((check) => check.status === "fail")
                    ? "Blocked"
                    : "Unverified"}
              </span>
              <span className="text-muted-foreground">{handoffResult.note}</span>
            </div>
            {handoffResult.checks.length > 0 && (
              <ul className="grid gap-2 md:grid-cols-2">
                {handoffResult.checks.map((check) => (
                  <CheckBadge key={check.name} check={check} />
                ))}
              </ul>
            )}
          </div>
        )}
      </section>

      <Dialog
        open={controlTarget !== null}
        onOpenChange={(open) => {
          if (!open && !controlBusy) setControlTarget(null);
        }}
      >
        <DialogContent data-testid="host-control-dialog">
          <DialogHeader>
            <DialogTitle>
              {controlTarget?.action === "revoke" ? "Revoke host access" : "Disconnect host"}
            </DialogTitle>
            <DialogDescription>
              {controlTarget?.action === "revoke"
                ? `Revoke ${controlTarget.host.name}? It will no longer be able to reconnect or accept new launches.`
                : `Disconnect ${controlTarget?.host.name ?? "this host"}? The host daemon may reconnect automatically.`}
            </DialogDescription>
          </DialogHeader>
          {controlTarget && (
            <p className="text-xs text-muted-foreground">
              {controlTarget.action === "revoke"
                ? "Existing runners and their running work keep going. Stop those sessions separately if they should end."
                : "Existing runners keep running. New launches, file browsing and terminal attachment fail until the host is online again."}
            </p>
          )}
          {controlError && (
            <p className="text-xs text-destructive" role="alert">
              {controlError}
            </p>
          )}
          <DialogFooter>
            <Button variant="ghost" onClick={() => setControlTarget(null)} disabled={controlBusy}>
              Cancel
            </Button>
            <Button
              variant={controlTarget?.action === "revoke" ? "destructive" : "default"}
              onClick={() => void confirmControl()}
              loading={controlBusy}
            >
              {controlTarget?.action === "revoke" ? "Revoke access" : "Disconnect now"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </PageScroll>
  );
}

export default MachinesPage;
