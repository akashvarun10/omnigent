import { pluginCommands } from "@/lib/pluginCommands";
import { copyText } from "@/lib/clipboard";
import { toast } from "sonner";
import { AutomationPoliciesField } from "@/components/scheduled/AutomationPoliciesField";
import type { ScheduledTaskPolicy } from "@/lib/scheduledTasksApi";
import { useQuery } from "@tanstack/react-query";
import { authenticatedFetch } from "@/lib/identity";
import { getOmnigentServerIdentity } from "@/lib/host";
import { useState } from "react";
import { PlugIcon, RefreshCwIcon } from "lucide-react";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Tabs, TabsList, TabsTrigger, TabsContent } from "@/components/ui/tabs";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import { useUpdateBot } from "@/hooks/useBots";
import { useHosts, useHostModelOptions, refreshHarnessesOnHost, type Host } from "@/hooks/useHosts";
import { useMcpRegistryCatalog } from "@/hooks/useMcpRegistry";
import { useSkills } from "@/hooks/useSkills";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { selectableSessionAgents } from "@/lib/agentGrouping";
import type { BotSummary, BotSessionSummary } from "@/lib/botsApi";
import { nativeCodingAgentForAvailableAgent } from "@/lib/nativeCodingAgents";
import { McpRegistryLaunchPicker } from "@/shell/McpRegistryLaunchPicker";
import { BotModelPicker } from "./BotModelPicker";
import { useScheduledHarnessSettings } from "@/components/scheduled/useScheduledHarnessSettings";

const runtimes = [
  ["claude-native", "Claude Code"],
  ["codex-native", "Codex"],
  ["antigravity-native", "Antigravity"],
  ["hermes-native", "Hermes"],
  ["pi-native", "Pi"],
] as const;

interface PluginRow {
  id?: string;
  name: string;
  version?: string;
  enabled: boolean;
  marketplace: string;
}

function PluginInventory({ host }: { host?: Host }) {
  const [runtime, setRuntime] = useState("claude");
  const [query, setQuery] = useState("");
  const [browse, setBrowse] = useState(false);
  const [term, setTerm] = useState("");
  const [selected, setSelected] = useState<PluginRow | null>(null);
  const marketplace = browse && (runtime === "codex" || runtime === "claude");
  const manual = browse && !marketplace;
  const commandRows = selected
    ? pluginCommands(runtime, selected.name, selected.marketplace, !browse, selected.enabled)
    : [];
  const inventory = useQuery({
    queryKey: [
      "bot-plugin-inventory",
      getOmnigentServerIdentity(),
      host?.host_id,
      runtime,
      marketplace ? term : null,
    ],
    enabled: host?.status === "online" && !manual,
    staleTime: 30000,
    queryFn: async ({ signal }) => {
      const response = await authenticatedFetch(
        `/v1/hosts/${encodeURIComponent(host!.host_id)}/plugins?harness=${runtime}${marketplace ? "&marketplace_query=" + encodeURIComponent(term) : ""}`,
        { signal },
      );
      if (!response.ok) throw new Error("Could not read plugins. Check the CLI and host version.");
      const result = (await response.json()) as { plugins: PluginRow[] };
      return result.plugins;
    },
  });
  const matches = marketplace
    ? inventory.data
    : inventory.data?.filter((p) => p.name.toLowerCase().includes(query.toLowerCase()));
  return (
    <section className="space-y-2 border-b pb-3">
      <div className="flex items-center justify-between">
        <h3 className="font-medium">Host plugins</h3>
        <Button
          size="sm"
          variant="outline"
          onClick={() => {
            setBrowse(!browse);
            setSelected(null);
            setTerm("");
            setQuery("");
          }}
        >
          {browse ? "Show installed" : "Browse marketplace"}
        </Button>
        <Button
          variant="ghost"
          size="sm"
          disabled={manual || host?.status !== "online" || inventory.isFetching}
          onClick={() => void inventory.refetch()}
        >
          <RefreshCwIcon className="size-3" />
          Refresh
        </Button>
      </div>
      <div className="flex gap-2">
        <select
          aria-label="Plugin runtime"
          className="rounded-lg border bg-background px-2 text-sm"
          value={runtime}
          onChange={(e) => {
            setRuntime(e.target.value);
            setSelected(null);
            setTerm("");
            setQuery("");
          }}
        >
          {runtimes.slice(0, 4).map(([id, label]) => (
            <option key={id} value={id.replace("-native", "")}>
              {label}
            </option>
          ))}
        </select>
        <Input
          maxLength={128}
          placeholder={
            manual ? "Plugin ID" : marketplace ? "Search cached marketplaces…" : "Search plugins…"
          }
          onKeyDown={(e) => {
            if (e.key === "Enter" && marketplace) setTerm(query.trim());
          }}
          value={query}
          onChange={(e) => {
            setQuery(e.target.value);
            setSelected(null);
          }}
        />
        {browse && (
          <Button
            size="sm"
            onClick={() => {
              if (manual) {
                const parts = query.trim().split("@");
                if (
                  parts.length > 2 ||
                  (parts.length === 2 && (!parts[1] || runtime === "hermes"))
                ) {
                  toast.error("Check the plugin ID.");
                  return;
                }
                const [name, marketplaceName = ""] = parts;
                setSelected({ name, marketplace: marketplaceName, enabled: false });
              } else {
                setTerm(query.trim());
                setSelected(null);
              }
            }}
          >
            {manual ? "Preview" : "Search"}
          </Button>
        )}
      </div>
      {manual ? (
        <p className="text-xs text-muted-foreground">
          {runtime === "hermes"
            ? "Find a curated plugin with hermes plugins browse."
            : "Enter a trusted Antigravity plugin ID or name@marketplace."}
        </p>
      ) : (
        <div className="max-h-48 overflow-auto text-xs">
          {host?.status !== "online"
            ? "Connect a host to check plugins."
            : inventory.isError
              ? inventory.error.message
              : inventory.isPending
                ? "Loading plugins…"
                : !matches?.length
                  ? "No matching plugins."
                  : matches.map((plugin) => (
                      <button
                        type="button"
                        onClick={() => setSelected(plugin)}
                        key={plugin.id ?? plugin.name + plugin.marketplace}
                        className="flex w-full items-center justify-between gap-2 border-b border-border/50 px-1 py-2 text-left last:border-0 hover:bg-muted"
                      >
                        <span className="min-w-0 truncate">
                          {plugin.name}{" "}
                          <span className="text-muted-foreground">
                            {plugin.version ?? plugin.marketplace}
                          </span>
                        </span>
                        <span
                          className={plugin.enabled ? "text-foreground" : "text-muted-foreground"}
                        >
                          {marketplace
                            ? "Preview install"
                            : plugin.enabled
                              ? "Enabled"
                              : "Disabled"}
                        </span>
                      </button>
                    ))}
        </div>
      )}
      {marketplace && matches?.length === 128 && (
        <p className="text-xs">Showing the first 128 results. Search to narrow this list.</p>
      )}
      {selected && (
        <div className="space-y-1 rounded-lg bg-muted/50 p-3 text-xs">
          <p className="font-medium">Review host commands</p>
          <p className="text-muted-foreground">
            Run only trusted commands on the host. Changes affect other sessions using this CLI.
            Refresh after running.
          </p>
          {!commandRows.length && <p>No compatible command for this plugin ID.</p>}
          {commandRows.map((row) => (
            <div key={row.action} className="flex items-center justify-between gap-2">
              <code className="break-all">{row.command}</code>
              <Button
                size="sm"
                variant="outline"
                onClick={() =>
                  void copyText(row.command).then(
                    () => toast.success("Command copied"),
                    () => toast.error("Copy failed"),
                  )
                }
              >
                Copy
              </Button>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}

function RuntimeRow({ host, harness, label }: { host?: Host; harness: string; label: string }) {
  const ready = host?.configured_harnesses?.[harness];
  const account = host?.harness_accounts?.[harness];
  const online = host?.status === "online";
  const models = useHostModelOptions(host?.host_id ?? null, harness, online && ready === true, {
    poll: false,
  });
  const status = !online
    ? "Offline"
    : ready === false
      ? "Not configured"
      : ready === "needs-auth" || account?.expired || account?.kind === "none"
        ? "Sign in required"
        : ready === true
          ? "Configured"
          : "Unknown";
  return (
    <div className="flex items-center gap-3 border-b border-border/60 py-3 last:border-0">
      <ComposerAgentIcon agent={{ name: harness, harness }} className="size-4" />
      <span className="flex-1 text-sm font-medium">{label}</span>
      <span className="text-xs text-muted-foreground">{status}</span>
      <Button
        variant="outline"
        size="sm"
        className="w-28 tabular-nums"
        disabled={!online || models.isFetching || ready === false}
        onClick={() => void models.refetch()}
        title={models.error?.message ?? "Refresh model catalog"}
      >
        {models.isFetching
          ? "Checking…"
          : models.isError
            ? "Retry catalog"
            : models.data?.length
              ? models.data.length + " models"
              : "Test catalog"}
      </Button>
    </div>
  );
}

function toggle(items: string[], id: string, checked: boolean) {
  return checked ? [...new Set([...items, id])] : items.filter((x) => x !== id);
}

export function BotConnections({
  bot,
  home,
  close,
}: {
  bot: BotSummary;
  home?: BotSessionSummary | null;
  close: () => void;
}) {
  const hosts = useHosts();
  const hostId = home?.host_id ?? bot.default_host_id;
  const host = hostId
    ? hosts.data?.find((h) => h.host_id === hostId)
    : hosts.data?.find((h) => h.status === "online");
  const update = useUpdateBot();
  const info = useServerInfo();
  const enabled = info !== "loading" && !!info.enabled_connections?.includes("mcp");
  const catalog = useMcpRegistryCatalog(enabled);
  const [services, setServices] = useState(bot.mcp_registry_services ?? []);
  const [policies, setPolicies] = useState<ScheduledTaskPolicy[]>(() =>
    (bot.session_policies ?? []).map((p) => ({
      name: p.name,
      handler: p.handler,
      factoryParams: p.factory_params ?? undefined,
    })),
  );
  const [policyChanged, setPolicyChanged] = useState(false);
  const [preferred, setPreferred] = useState(bot.preferred_skills ?? []);
  const [fallback, setFallback] = useState(bot.fallback_agent_id ?? "");
  const [model, setModel] = useState(bot.fallback_model ?? "");
  const [search, setSearch] = useState("");
  const [busy, setBusy] = useState(false);
  const [authorizing, setAuthorizing] = useState(false);
  const [error, setError] = useState("");
  const { data } = useAvailableAgents();
  const agents = selectableSessionAgents(data ?? []);
  const agent = agents.find((a) => a.id === fallback);
  const settings = useScheduledHarnessSettings(agent, host, false, model, !!agent);
  const current = agents.find((a) => a.id === bot.default_agent_id);
  const harness = nativeCodingAgentForAvailableAgent(current)?.harness ?? bot.resolved_harness;
  const skills = useSkills({
    target: home
      ? { sessionId: home.id }
      : host && harness && bot.default_workspace
        ? { hostId: host.host_id, harness, path: bot.default_workspace, agentId: current?.id }
        : null,
  });
  const available = skills.skillsStatus === "ready" ? skills.skills : (current?.skills ?? []);
  const filtered = [...new Set([...preferred, ...available.map((s) => s.name)])].filter((name) =>
    name.toLowerCase().includes(search.trim().toLowerCase()),
  );
  async function refresh() {
    if (!host) return;
    setBusy(true);
    setError("");
    try {
      await refreshHarnessesOnHost(host.host_id);
      await hosts.refetch();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Unable to check the host.");
    } finally {
      setBusy(false);
    }
  }
  async function save() {
    setError("");
    try {
      await update.mutateAsync({
        botId: bot.id,
        payload: {
          ...(JSON.stringify(services) !== JSON.stringify(bot.mcp_registry_services ?? [])
            ? { mcp_registry_services: services }
            : {}),
          ...(policyChanged
            ? {
                session_policies: policies.map((p) => ({
                  name: p.name,
                  handler: p.handler,
                  factory_params: p.factoryParams,
                })),
              }
            : {}),
          preferred_skills: preferred,
          fallback_agent_id: fallback || null,
          fallback_model: model || null,
        },
      });
      close();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not save connections.");
    }
  }
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) close();
      }}
    >
      <DialogContent className="max-h-[90dvh] overflow-y-auto sm:max-w-xl">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <PlugIcon className="size-4" />
            {bot.name} connections
          </DialogTitle>
          <DialogDescription>
            Check runtime access and choose what new threads can use.
          </DialogDescription>
        </DialogHeader>
        <Tabs defaultValue="health">
          <TabsList className="w-full">
            {["Health", "Plugins", "Skills", "Policies", "Fallback"].map((t) => (
              <TabsTrigger className="flex-1" key={t} value={t.toLowerCase()}>
                {t}
              </TabsTrigger>
            ))}
          </TabsList>
          <TabsContent value="health">
            <div className="flex items-center justify-between gap-3 rounded-lg bg-muted/60 p-3 text-xs">
              <span>
                {host?.status === "online" ? "Host online" : "Host offline"} ·{" "}
                {home?.runner_id ? "Runner bound" : "No runner bound"}
              </span>
              <Button
                size="sm"
                variant="ghost"
                disabled={busy || !host || host.status !== "online"}
                onClick={() => void refresh()}
              >
                <RefreshCwIcon className="size-3" /> {busy ? "Checking…" : "Check host"}
              </Button>
            </div>
            {runtimes.map(([id, label]) => (
              <RuntimeRow key={id} harness={id} label={label} host={host} />
            ))}
            <p className="text-xs text-muted-foreground">
              Catalog checks read model choices without sending a prompt. A configured runtime may
              still require sign-in.
            </p>
          </TabsContent>
          <TabsContent value="plugins" className="space-y-3 text-sm">
            <PluginInventory host={host} />
            <h3 className="font-medium">MCP services</h3>
            {enabled ? (
              <McpRegistryLaunchPicker
                catalog={catalog}
                selected={services}
                disabled={update.isPending}
                onAuthorizingChange={setAuthorizing}
                onToggle={(id, on) => setServices(toggle(services, id, on))}
              />
            ) : (
              <p className="text-muted-foreground">
                This server has no MCP registry enabled. Enable the registry on the server to
                connect services.
              </p>
            )}
            {services.map((id) => (
              <div className="flex items-center justify-between" key={id}>
                {id}
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => setServices(toggle(services, id, false))}
                >
                  Remove
                </Button>
              </div>
            ))}
            <p className="text-xs text-muted-foreground">
              Only selected registry services are requested for new sessions. Native CLI plugins
              remain managed by their runtime.
            </p>
          </TabsContent>
          <TabsContent value="policies" className="space-y-3">
            <AutomationPoliciesField
              target="bot"
              policies={policies}
              onPoliciesChange={(next) => {
                setPolicyChanged(true);
                setPolicies(next);
              }}
              hint="Policies apply before the first input in new threads. Existing threads keep their current policies."
            />
            <p className="text-xs text-muted-foreground">
              Use Allowed Tools to restrict tool names, Block Specific Skills to exclude skills, or
              require approval for file and shell operations. Enforcement depends on the runtime's
              policy hooks.
            </p>
          </TabsContent>
          <TabsContent value="skills" className="space-y-3">
            <Input
              placeholder="Search skills…"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
            <p className="text-xs text-muted-foreground">
              Preferred skills guide the bot when available. They do not grant tool access.
            </p>
            {skills.skillsWarnings.map((w) => (
              <p key={w} className="text-xs">
                {w}
              </p>
            ))}
            <div className="max-h-64 overflow-auto">
              {filtered.map((name) => {
                const entry = available.find((s) => s.name === name);
                return (
                  <label
                    className="flex cursor-pointer items-start gap-3 border-b py-2 text-sm"
                    key={name}
                  >
                    <input
                      type="checkbox"
                      className="mt-1"
                      checked={preferred.includes(name)}
                      onChange={(e) => setPreferred(toggle(preferred, name, e.target.checked))}
                    />
                    <span className="min-w-0 break-words">
                      {name}
                      <span className="block text-xs text-muted-foreground">
                        {entry ? entry.description : "Unavailable on this runtime"}
                      </span>
                    </span>
                  </label>
                );
              })}
              {!filtered.length && (
                <p className="text-sm">
                  {skills.skillsStatus === "loading"
                    ? "Checking skills…"
                    : skills.skillsStatus === "error"
                      ? "Skill discovery failed."
                      : "No matching skills."}
                </p>
              )}
            </div>
            {skills.skillsStatus !== "unavailable" && (
              <Button size="sm" variant="outline" onClick={() => void skills.refetch()}>
                Refresh skills
              </Button>
            )}
          </TabsContent>
          <TabsContent value="fallback" className="space-y-3 text-sm">
            <p>
              Choose an alternate runtime to offer in Switch runtime. You review each switch before
              any context is sent.
            </p>
            <select
              aria-label="Fallback runtime"
              className="w-full rounded-lg border bg-background p-2"
              value={fallback}
              onChange={(e) => {
                setFallback(e.target.value);
                setModel("");
              }}
            >
              <option value="">No fallback</option>
              {agents.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.display_name}
                </option>
              ))}
            </select>
            {fallback && (
              <BotModelPicker
                models={settings.models}
                value={model}
                onChange={setModel}
                message={settings.catalogMessage}
              />
            )}
          </TabsContent>
        </Tabs>
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        <DialogFooter>
          <Button variant="outline" onClick={close}>
            Cancel
          </Button>
          <Button disabled={authorizing || update.isPending} onClick={() => void save()}>
            Save changes
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
