import { useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { RefreshCwIcon, SearchIcon } from "lucide-react";
import { toast } from "sonner";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import type { Host } from "@/hooks/useHosts";
import { getOmnigentServerIdentity } from "@/lib/host";
import {
  fetchBotPlugins,
  installBotPlugin,
  PLUGIN_RUNTIMES,
  pluginRuntimeForHarness,
  pluginStatusLabel,
  probeBotPlugin,
  rollbackBotPlugin,
  setBotPluginEnabled,
  upgradeBotPlugin,
  type BotPluginItem,
  type PluginRuntime,
} from "@/lib/pluginHub";
import type { BotSummary } from "@/lib/botsApi";

function statusTone(status: string): string {
  if (status === "ready") return "border-emerald-500/40 text-emerald-700 dark:text-emerald-300";
  if (status === "needs_sign_in" || status === "failed" || status === "incompatible")
    return "border-amber-500/40 text-amber-700 dark:text-amber-300";
  if (status === "disabled") return "border-sky-500/40 text-sky-700 dark:text-sky-300";
  return "text-muted-foreground";
}

function StatusBadge({ item }: { item: BotPluginItem }) {
  return (
    <Badge variant="outline" className={statusTone(item.status)}>
      {pluginStatusLabel(item.status)}
    </Badge>
  );
}

function pluginMatches(item: BotPluginItem, needle: string) {
  if (!needle) return true;
  const haystack = [
    item.name,
    item.id,
    item.description,
    item.source,
    item.marketplace,
    ...item.supported_harnesses,
  ]
    .join(" ")
    .toLowerCase();
  return haystack.includes(needle);
}

export function PluginHubPanel({
  bot,
  hosts,
  initialHostId,
  initialHarness,
}: {
  bot: BotSummary;
  hosts: Host[];
  initialHostId?: string;
  initialHarness?: string | null;
}) {
  const defaultHost =
    hosts.find((host) => host.host_id === initialHostId) ??
    hosts.find((host) => host.status === "online") ??
    hosts[0];
  const [hostId, setHostId] = useState(defaultHost?.host_id ?? "");
  const [runtime, setRuntime] = useState<PluginRuntime>(() =>
    pluginRuntimeForHarness(initialHarness ?? bot.resolved_harness),
  );
  const [view, setView] = useState<"catalog" | "installed">("catalog");
  const [search, setSearch] = useState("");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [authRef, setAuthRef] = useState("");
  const [authRefTouched, setAuthRefTouched] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [refreshNonce, setRefreshNonce] = useState(0);

  useEffect(() => {
    if (!hosts.some((host) => host.host_id === hostId)) {
      setHostId(defaultHost?.host_id ?? "");
    }
  }, [defaultHost?.host_id, hostId, hosts]);

  useEffect(() => {
    setRuntime(pluginRuntimeForHarness(initialHarness ?? bot.resolved_harness));
  }, [bot.resolved_harness, initialHarness]);

  const host = hosts.find((entry) => entry.host_id === hostId);
  const online = host?.status === "online";
  const query = useQuery({
    queryKey: [
      "bot-plugin-hub",
      getOmnigentServerIdentity(),
      bot.id,
      hostId,
      runtime,
      refreshNonce,
    ],
    enabled: Boolean(hostId) && online,
    staleTime: 0,
    queryFn: ({ signal }) =>
      fetchBotPlugins(bot.id, {
        hostId,
        harness: runtime,
        refresh: refreshNonce > 0,
        signal,
      }),
  });

  const catalog = useMemo(() => query.data?.catalog ?? [], [query.data?.catalog]);
  const hostInstalled = useMemo(() => query.data?.installed ?? [], [query.data?.installed]);
  const needle = search.trim().toLowerCase();
  const filteredCatalog = useMemo(
    () => catalog.filter((item) => pluginMatches(item, needle)),
    [catalog, needle],
  );
  const installedItems = useMemo(
    () =>
      catalog.filter(
        (item) =>
          (item.installed_on_host || item.enabled_for_bot || item.connection_id !== null) &&
          pluginMatches(item, needle),
      ),
    [catalog, needle],
  );
  const extraHostPlugins = useMemo(
    () =>
      hostInstalled.filter((plugin) => {
        const known = catalog.some(
          (item) => item.name === plugin.name && item.marketplace === plugin.marketplace,
        );
        if (known) return false;
        if (!needle) return true;
        return `${plugin.name} ${plugin.version ?? ""} ${plugin.marketplace ?? ""}`
          .toLowerCase()
          .includes(needle);
      }),
    [catalog, hostInstalled, needle],
  );
  const selected = catalog.find((item) => item.id === selectedId) ?? null;

  function selectPlugin(item: BotPluginItem | null) {
    setSelectedId(item?.id ?? null);
    setAuthRef(item?.auth_ref ?? item?.auth.refs[0] ?? "");
    setAuthRefTouched(false);
    setError("");
  }

  async function runAction(label: string, action: () => Promise<unknown>) {
    setBusy(label);
    setError("");
    try {
      await action();
      setRefreshNonce((value) => value + 1);
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "Plugin action failed.";
      setError(message);
      toast.error(message);
    } finally {
      setBusy(null);
    }
  }

  async function install(item: BotPluginItem) {
    await runAction("install", async () => {
      await installBotPlugin(bot.id, item.id, {
        host_id: hostId,
        harness: runtime,
        ...(authRef.trim() ? { auth_ref: authRef.trim() } : {}),
        confirm_permissions: true,
      });
      toast.success(`${item.name} installed on ${host?.name ?? "host"}`);
    });
  }

  async function toggleEnabled(item: BotPluginItem) {
    await runAction(item.enabled_for_bot ? "disable" : "enable", async () => {
      await setBotPluginEnabled(bot.id, item.id, {
        host_id: hostId,
        harness: runtime,
        enabled: !item.enabled_for_bot,
      });
    });
  }

  async function verify(item: BotPluginItem) {
    await runAction("verify", async () => {
      await probeBotPlugin(bot.id, item.id, { host_id: hostId, harness: runtime });
    });
  }

  async function upgrade(item: BotPluginItem) {
    await runAction("upgrade", async () => {
      await upgradeBotPlugin(bot.id, item.id, {
        host_id: hostId,
        harness: runtime,
        confirm_permissions: true,
      });
      toast.success(`${item.name} upgraded`);
    });
  }

  async function rollback(item: BotPluginItem) {
    await runAction("rollback", async () => {
      await rollbackBotPlugin(bot.id, item.id, { host_id: hostId, harness: runtime });
      toast.success(`${item.name} rolled back`);
    });
  }

  const renderRow = (item: BotPluginItem, keyPrefix = "") => (
    <button
      type="button"
      key={`${keyPrefix}${item.id}`}
      onClick={() => selectPlugin(item)}
      aria-pressed={selectedId === item.id}
      className={`flex w-full flex-col gap-1 border-b border-border/50 px-2 py-2 text-left text-xs last:border-0 hover:bg-muted ${
        selectedId === item.id ? "bg-muted" : ""
      }`}
    >
      <span className="flex flex-wrap items-center justify-between gap-2">
        <span className="min-w-0 truncate font-medium">
          {item.name} <span className="text-muted-foreground">{item.version}</span>
        </span>
        <StatusBadge item={item} />
      </span>
      <span className="line-clamp-2 text-muted-foreground">{item.description}</span>
      <span className="flex flex-wrap gap-1 text-[11px] text-muted-foreground">
        <span>{item.source}</span>
        {item.installed_on_host && <span>· Installed on host</span>}
        {item.enabled_for_bot && <span>· Enabled for bot</span>}
      </span>
      {item.remedy && item.status !== "ready" && (
        <span className="text-amber-700 dark:text-amber-300">{item.remedy}</span>
      )}
    </button>
  );

  return (
    <section className="space-y-3 border-b pb-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="font-medium">Plugin hub</h3>
          <p className="text-xs text-muted-foreground">
            Install on a host and choose whether this bot can use it.
          </p>
        </div>
        <Button
          size="sm"
          variant="outline"
          disabled={!online || query.isFetching}
          onClick={() => setRefreshNonce((value) => value + 1)}
        >
          <RefreshCwIcon className={`size-3 ${query.isFetching ? "animate-spin" : ""}`} />
          Verify
        </Button>
      </div>
      <div className="flex flex-wrap gap-2">
        <select
          aria-label="Plugin host"
          className="min-w-32 flex-1 rounded-lg border bg-background px-2 py-1 text-sm"
          value={hostId}
          onChange={(event) => {
            setHostId(event.target.value);
            selectPlugin(null);
          }}
        >
          {!hosts.length && <option value="">No hosts</option>}
          {hosts.map((entry) => (
            <option key={entry.host_id} value={entry.host_id}>
              {entry.name} {entry.status === "online" ? "" : "(offline)"}
            </option>
          ))}
        </select>
        <select
          aria-label="Plugin runtime"
          className="min-w-32 flex-1 rounded-lg border bg-background px-2 py-1 text-sm"
          value={runtime}
          onChange={(event) => {
            setRuntime(event.target.value as PluginRuntime);
            selectPlugin(null);
            setRefreshNonce((value) => value + 1);
          }}
        >
          {PLUGIN_RUNTIMES.map(([id, label]) => (
            <option key={id} value={id}>
              {label}
            </option>
          ))}
        </select>
      </div>
      <div className="relative">
        <SearchIcon className="pointer-events-none absolute left-2 top-2 size-4 text-muted-foreground" />
        <Input
          aria-label="Search plugins"
          className="pl-8"
          maxLength={128}
          placeholder="Search plugins by name, source, or scope…"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
        />
      </div>
      {!hostId ? (
        <p className="text-xs text-muted-foreground">Connect a host to manage plugins.</p>
      ) : !online ? (
        <p className="text-xs text-muted-foreground">Connect this host to manage plugins.</p>
      ) : query.isPending ? (
        <p className="text-xs text-muted-foreground">Loading plugins…</p>
      ) : query.isError ? (
        <p role="alert" className="text-xs text-destructive">
          {query.error instanceof Error
            ? query.error.message
            : "Could not read plugins. Check the host version."}
        </p>
      ) : (
        <>
          <Tabs value={view} onValueChange={(value) => setView(value as "catalog" | "installed")}>
            <TabsList className="w-full">
              <TabsTrigger className="flex-1" value="catalog">
                Catalog ({filteredCatalog.length})
              </TabsTrigger>
              <TabsTrigger className="flex-1" value="installed">
                Installed ({installedItems.length + extraHostPlugins.length})
              </TabsTrigger>
            </TabsList>
            <TabsContent value="catalog">
              <div className="max-h-56 overflow-auto rounded-lg border">
                {filteredCatalog.length ? (
                  filteredCatalog.map((item) => renderRow(item))
                ) : (
                  <p className="p-3 text-xs text-muted-foreground">No matching plugins.</p>
                )}
              </div>
            </TabsContent>
            <TabsContent value="installed">
              <div className="max-h-56 overflow-auto rounded-lg border">
                {installedItems.length || extraHostPlugins.length ? (
                  <>
                    {installedItems.map((item) => renderRow(item, "installed:"))}
                    {extraHostPlugins.map((plugin) => (
                      <div
                        key={`${plugin.name}@${plugin.marketplace ?? ""}`}
                        className="flex items-center justify-between gap-2 border-b border-border/50 px-2 py-2 text-xs last:border-0"
                      >
                        <span className="min-w-0 truncate">
                          {plugin.name}{" "}
                          <span className="text-muted-foreground">
                            {plugin.version ?? plugin.marketplace}
                          </span>
                        </span>
                        <span className="text-muted-foreground">
                          {plugin.enabled ? "Enabled on host" : "Installed on host"}
                        </span>
                      </div>
                    ))}
                  </>
                ) : (
                  <p className="p-3 text-xs text-muted-foreground">
                    No plugins installed for this host and runtime.
                  </p>
                )}
              </div>
            </TabsContent>
          </Tabs>

          {selected && (
            <div className="space-y-2 rounded-lg border bg-muted/30 p-3 text-xs">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="font-medium">
                  {selected.name} v{selected.version}
                </span>
                <StatusBadge item={selected} />
              </div>
              <p className="text-muted-foreground">{selected.description}</p>
              <div className="flex flex-wrap gap-1">
                <Badge variant="outline">
                  {selected.compatible ? `${runtime} compatible` : `${runtime} incompatible`}
                </Badge>
                <Badge variant="outline">
                  {selected.installed_on_host ? "Installed on host" : "Not installed on host"}
                </Badge>
                <Badge variant="outline">
                  {selected.enabled_for_bot ? "Enabled for bot" : "Not enabled for bot"}
                </Badge>
              </div>
              <div>
                <p className="font-medium">Requested permissions</p>
                <ul className="mt-1 list-disc space-y-1 pl-4 text-muted-foreground">
                  {selected.permissions.map((permission) => (
                    <li key={permission.id}>
                      <span className="text-foreground">{permission.label}</span> —{" "}
                      {permission.description}
                    </li>
                  ))}
                </ul>
              </div>
              <div className="space-y-1">
                <p className="font-medium">Authentication</p>
                <p className="text-muted-foreground">
                  {selected.auth.method === "none"
                    ? "No credential required."
                    : `Host reference required (${selected.auth.method}). Scopes: ${
                        selected.auth.scopes.join(", ") || "none"
                      }.`}
                </p>
                {selected.auth.method !== "none" && (
                  <Input
                    aria-label="Host credential reference"
                    className="h-8 text-xs"
                    placeholder={selected.auth.refs[0] ?? "env:VAR or keychain:name"}
                    value={authRef}
                    onChange={(event) => {
                      setAuthRef(event.target.value);
                      setAuthRefTouched(true);
                    }}
                  />
                )}
                {selected.auth.method !== "none" && (
                  <p className="text-muted-foreground">
                    References stay on the host; secrets are never sent to the server.
                    {selected.auth_ref && !authRefTouched
                      ? ` Current reference: ${selected.auth_ref}.`
                      : ""}
                  </p>
                )}
              </div>
              {selected.required_binaries.length > 0 && (
                <p className="text-muted-foreground">
                  Required binaries: {selected.required_binaries.join(", ")}
                </p>
              )}
              {selected.remedy && selected.status !== "ready" && (
                <p className="text-amber-700 dark:text-amber-300">Remedy: {selected.remedy}</p>
              )}
              {error && (
                <p role="alert" className="text-destructive">
                  {error}
                </p>
              )}
              <div className="flex flex-wrap gap-2">
                {!selected.connection_id && selected.compatible && (
                  <Button
                    size="sm"
                    disabled={busy !== null || !online}
                    onClick={() => void install(selected)}
                  >
                    {busy === "install" ? "Installing…" : `Install on ${host?.name ?? "host"}`}
                  </Button>
                )}
                {selected.connection_id && (
                  <>
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={busy !== null || !online}
                      onClick={() => void toggleEnabled(selected)}
                    >
                      {selected.enabled_for_bot ? "Disable for bot" : "Enable for bot"}
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={busy !== null || !online}
                      onClick={() => void verify(selected)}
                    >
                      {busy === "verify" ? "Checking…" : "Run capability check"}
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={busy !== null || !online}
                      onClick={() => void upgrade(selected)}
                    >
                      {busy === "upgrade" ? "Upgrading…" : "Upgrade"}
                    </Button>
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={busy !== null || !online}
                      onClick={() => void rollback(selected)}
                    >
                      Rollback
                    </Button>
                  </>
                )}
                {!selected.compatible && (
                  <p className="text-muted-foreground">
                    Switch to {selected.supported_harnesses.join(" or ")} to install this plugin.
                  </p>
                )}
              </div>
            </div>
          )}
        </>
      )}
    </section>
  );
}
