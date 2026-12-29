import { type FormEvent, useEffect, useMemo, useState } from "react";
import {
  ClockIcon,
  FolderKanbanIcon,
  MessageSquareIcon,
  PencilIcon,
  PlusIcon,
  SendIcon,
  Trash2Icon,
  XIcon,
} from "lucide-react";
import { toast } from "sonner";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { CLAUDE_NATIVE_EFFORTS, PI_NATIVE_EFFORTS } from "@/components/HarnessConfigControls";
import { BotActivityStrip } from "@/components/bots/BotActivityStrip";
import { BOT_AVATAR_PRESETS, BOT_STATUS_VISUALS, BotAvatar } from "@/components/bots/BotAvatar";
import { OnDemandExecutionPicker } from "@/components/composer/OnDemandExecutionPicker";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { useAvailableAgents, type AvailableAgent } from "@/hooks/useAvailableAgents";
import {
  useBots,
  useDeleteBot,
  useDeleteBotMemory,
  usePutBotMemory,
  useUpdateBot,
} from "@/hooks/useBots";
import { useProjects } from "@/hooks/useConversations";
import { useHosts } from "@/hooks/useHosts";
import { selectableSessionAgents } from "@/lib/agentGrouping";
import type { BotDetail, BotExecutionMode, BotMemoryEntry, BotSummary } from "@/lib/botsApi";
import { nativeCodingAgentForAvailableAgent } from "@/lib/nativeCodingAgents";
import {
  getOnDemandExecutionEligibility,
  type OnDemandExecutionMode,
} from "@/lib/onDemandExecution";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";

const DEFAULT_EFFORT_SENTINEL = "__default__";
const NO_HOST_SENTINEL = "__none__";

function effortOptionsForHarness(harness: string | null | undefined) {
  if (harness === "pi-native" || harness === "pi") return PI_NATIVE_EFFORTS;
  return CLAUDE_NATIVE_EFFORTS;
}

export interface BotInspectorPanelProps {
  detail: BotDetail;
  allBots?: BotSummary[];
  onClose?: () => void;
  onCreateBot?: () => void;
  onMessageBot?: (targetBotId?: string) => void;
  onDeleted?: () => void;
  className?: string;
}

type InspectorTab = "home" | "memory" | "routines" | "setup";

export function BotInspectorPanel({
  detail,
  allBots,
  onClose,
  onCreateBot,
  onMessageBot,
  onDeleted,
  className,
}: BotInspectorPanelProps) {
  const {
    bot,
    memory,
    recent_exchanges: recentExchanges,
    linked_projects: linkedProjects,
    routines,
  } = detail;
  const [tab, setTab] = useState<InspectorTab>("home");

  const botsQuery = useBots({ enabled: !allBots });
  const rosterBots = useMemo(
    () => (allBots ?? botsQuery.data ?? []).filter((candidate) => candidate.id !== bot.id),
    [allBots, botsQuery.data, bot.id],
  );

  const projectsQuery = useProjects({ enabled: tab === "setup" });
  const agentsQuery = useAvailableAgents({ enabled: tab === "setup" });
  const hostsQuery = useHosts({ enabled: tab === "setup" });

  const updateBotMutation = useUpdateBot();
  const deleteBotMutation = useDeleteBot();
  const putMemoryMutation = usePutBotMemory();
  const deleteMemoryMutation = useDeleteBotMemory();

  // Memory inline editor state
  const [editingMemoryPath, setEditingMemoryPath] = useState<string | null>(null);
  const [memoryPathInput, setMemoryPathInput] = useState("");
  const [memoryDescriptionInput, setMemoryDescriptionInput] = useState("");
  const [memoryContentInput, setMemoryContentInput] = useState("");
  const [memoryError, setMemoryError] = useState<string | null>(null);

  // Setup form state
  const selectableAgents = useMemo(
    () => selectableSessionAgents(agentsQuery.data ?? []),
    [agentsQuery.data],
  );
  const [setupName, setSetupName] = useState(bot.name);
  const [setupTitle, setSetupTitle] = useState(bot.title);
  const [setupAvatarSeed, setSetupAvatarSeed] = useState(bot.avatar_seed);
  const [setupAgentId, setSetupAgentId] = useState(bot.default_agent_id ?? "");
  const [setupModel, setSetupModel] = useState(bot.default_model ?? "");
  const [setupEffort, setSetupEffort] = useState(
    bot.default_reasoning_effort ?? DEFAULT_EFFORT_SENTINEL,
  );
  const [setupExecutionMode, setSetupExecutionMode] = useState<OnDemandExecutionMode>(
    bot.execution_mode,
  );
  const [setupHostId, setSetupHostId] = useState(bot.default_host_id ?? NO_HOST_SENTINEL);
  const [setupWorkspace, setSetupWorkspace] = useState(bot.default_workspace ?? "");
  const [setupProjectIds, setSetupProjectIds] = useState<string[]>(bot.linked_project_ids);
  const [setupInstructions, setSetupInstructions] = useState(bot.instructions);
  const [setupMaxHopDepth, setSetupMaxHopDepth] = useState<number>(bot.max_hop_depth);
  const [setupError, setSetupError] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);

  useEffect(() => {
    setSetupName(bot.name);
    setSetupTitle(bot.title);
    setSetupAvatarSeed(bot.avatar_seed);
    setSetupAgentId(bot.default_agent_id ?? "");
    setSetupModel(bot.default_model ?? "");
    setSetupEffort(bot.default_reasoning_effort ?? DEFAULT_EFFORT_SENTINEL);
    setSetupExecutionMode(bot.execution_mode);
    setSetupHostId(bot.default_host_id ?? NO_HOST_SENTINEL);
    setSetupWorkspace(bot.default_workspace ?? "");
    setSetupProjectIds(bot.linked_project_ids);
    setSetupInstructions(bot.instructions);
    setSetupMaxHopDepth(bot.max_hop_depth);
    setSetupError(null);
    setConfirmDelete(false);
  }, [bot]);

  const resolvedSetupAgent = useMemo<AvailableAgent | null>(() => {
    if (setupAgentId) {
      const exact = selectableAgents.find((agent) => agent.id === setupAgentId);
      if (exact) return exact;
    }
    if (bot.default_harness) {
      return (
        selectableAgents.find(
          (agent) =>
            agent.harness === bot.default_harness ||
            nativeCodingAgentForAvailableAgent(agent)?.harness === bot.default_harness,
        ) ?? null
      );
    }
    return selectableAgents[0] ?? null;
  }, [selectableAgents, setupAgentId, bot.default_harness]);

  const resolvedSetupHarness = useMemo(
    () =>
      nativeCodingAgentForAvailableAgent(resolvedSetupAgent)?.harness ??
      resolvedSetupAgent?.harness ??
      bot.default_harness,
    [resolvedSetupAgent, bot.default_harness],
  );
  const setupEligibility = useMemo(
    () =>
      getOnDemandExecutionEligibility({
        harness: resolvedSetupHarness,
        agentName: resolvedSetupAgent?.name,
      }),
    [resolvedSetupHarness, resolvedSetupAgent?.name],
  );
  const effectiveSetupExecutionMode: BotExecutionMode = setupEligibility.eligible
    ? setupExecutionMode
    : "local";
  const effortOptions = useMemo(
    () => effortOptionsForHarness(resolvedSetupHarness),
    [resolvedSetupHarness],
  );

  function startEditMemory(entry: BotMemoryEntry): void {
    setEditingMemoryPath(entry.path);
    setMemoryPathInput(entry.path);
    setMemoryDescriptionInput(entry.description);
    setMemoryContentInput(entry.content);
    setMemoryError(null);
  }

  function resetMemoryForm(): void {
    setEditingMemoryPath(null);
    setMemoryPathInput("");
    setMemoryDescriptionInput("");
    setMemoryContentInput("");
    setMemoryError(null);
  }

  async function handleSaveMemory(event: FormEvent): Promise<void> {
    event.preventDefault();
    const path = memoryPathInput.trim();
    const content = memoryContentInput.trim();
    if (!path || !content) {
      setMemoryError("Both path and content are required.");
      return;
    }
    setMemoryError(null);
    try {
      await putMemoryMutation.mutateAsync({
        botId: bot.id,
        payload: {
          path,
          content,
          description: memoryDescriptionInput.trim(),
        },
      });
      toast.success(editingMemoryPath ? "Memory updated" : "Memory saved");
      resetMemoryForm();
    } catch (err) {
      setMemoryError(err instanceof Error ? err.message : "Could not save memory entry.");
    }
  }

  async function handleDeleteMemory(entry: BotMemoryEntry): Promise<void> {
    try {
      await deleteMemoryMutation.mutateAsync({ botId: bot.id, path: entry.path });
      if (editingMemoryPath === entry.path) resetMemoryForm();
      toast.success("Memory removed");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Could not delete memory entry.");
    }
  }

  async function handleSaveSetup(event: FormEvent): Promise<void> {
    event.preventDefault();
    const trimmedName = setupName.trim();
    if (!trimmedName) {
      setSetupError("Name cannot be empty.");
      return;
    }
    setSetupError(null);
    try {
      await updateBotMutation.mutateAsync({
        botId: bot.id,
        payload: {
          name: trimmedName,
          title: setupTitle.trim(),
          avatar_seed: setupAvatarSeed,
          default_agent_id: resolvedSetupAgent?.id ?? null,
          default_harness: resolvedSetupHarness,
          default_model: setupModel.trim() || null,
          default_reasoning_effort: setupEffort !== DEFAULT_EFFORT_SENTINEL ? setupEffort : null,
          execution_mode: effectiveSetupExecutionMode,
          default_host_id: setupHostId !== NO_HOST_SENTINEL ? setupHostId : null,
          default_workspace: setupWorkspace.trim() || null,
          linked_project_ids: setupProjectIds,
          instructions: setupInstructions.trim(),
          max_hop_depth: Math.max(0, Math.min(3, setupMaxHopDepth)),
        },
      });
      toast.success(`Saved ${trimmedName}`);
    } catch (err) {
      setSetupError(err instanceof Error ? err.message : "Could not save bot settings.");
    }
  }

  async function handleDeleteBot(): Promise<void> {
    if (bot.is_primary) return;
    try {
      await deleteBotMutation.mutateAsync(bot.id);
      toast.success(`Deleted ${bot.name}`);
      onDeleted?.();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Could not delete bot.");
    }
  }

  function toggleSetupProject(projectId: string, checked: boolean): void {
    setSetupProjectIds((prev) => {
      if (checked) return prev.includes(projectId) ? prev : [...prev, projectId];
      return prev.filter((id) => id !== projectId);
    });
  }

  const statusMeta = BOT_STATUS_VISUALS[bot.status];
  const botHarness = bot.resolved_harness ?? bot.default_harness;

  return (
    <aside
      aria-label={`${bot.name} inspector`}
      data-testid="bot-inspector-panel"
      className={cn(
        "flex h-full w-full max-w-sm shrink-0 flex-col border-l border-border bg-sidebar text-foreground",
        className,
      )}
    >
      {/* Header */}
      <div className="flex items-center justify-between gap-2 border-b border-border px-4 py-3">
        <div className="flex min-w-0 items-center gap-2.5">
          <BotAvatar
            seed={bot.avatar_seed}
            name={bot.name}
            status={bot.status}
            harness={botHarness}
            size={32}
          />
          <div className="min-w-0">
            <div className="flex items-center gap-1.5">
              <span className="truncate text-sm font-medium text-foreground">{bot.name}</span>
              {bot.is_primary && (
                <Badge variant="outline" className="h-4 px-1.5 text-[10px]">
                  Primary
                </Badge>
              )}
            </div>
            <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
              <span className={cn("size-1.5 rounded-full", statusMeta.dotClass)} />
              <span>{statusMeta.label}</span>
            </div>
          </div>
        </div>
        {onClose && (
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            onClick={onClose}
            aria-label="Close inspector"
            data-testid="bot-inspector-close"
          >
            <XIcon aria-hidden="true" className="size-4" />
          </Button>
        )}
      </div>

      {/* Tabs */}
      <Tabs
        value={tab}
        onValueChange={(value) => setTab(value as InspectorTab)}
        className="flex min-h-0 flex-1 flex-col gap-0"
      >
        <div className="border-b border-border px-3 py-1.5">
          <TabsList variant="line" className="w-full justify-between">
            <TabsTrigger value="home" data-testid="bot-inspector-tab-home">
              Home
            </TabsTrigger>
            <TabsTrigger value="memory" data-testid="bot-inspector-tab-memory">
              Memory
            </TabsTrigger>
            <TabsTrigger value="routines" data-testid="bot-inspector-tab-routines">
              Routines
            </TabsTrigger>
            <TabsTrigger value="setup" data-testid="bot-inspector-tab-setup">
              Setup
            </TabsTrigger>
          </TabsList>
        </div>

        {/* HOME */}
        <TabsContent value="home" className="flex min-h-0 flex-col gap-4 overflow-y-auto p-4">
          {/* Linked Projects */}
          <section className="flex flex-col gap-2">
            <div className="flex items-center justify-between gap-2">
              <h3 className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
                <FolderKanbanIcon aria-hidden="true" className="size-3.5" />
                Linked projects
              </h3>
              <Badge variant="secondary" className="h-4 px-1.5 text-[10px]">
                {linkedProjects.length}
              </Badge>
            </div>
            {linkedProjects.length === 0 ? (
              <p className="rounded-lg border border-border bg-card/40 px-3 py-2 text-xs text-muted-foreground">
                No linked projects yet. Attach projects in Setup to share sanitized context.
              </p>
            ) : (
              <ul className="flex flex-col gap-1.5">
                {linkedProjects.map((project) => (
                  <li
                    key={project.project_id}
                    className="rounded-lg border border-border bg-card/60 px-3 py-2 text-xs"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <Link
                        to={`/projects/${project.project_id}`}
                        className="truncate font-medium text-foreground hover:text-brand-accent hover:underline"
                      >
                        {project.project_name}
                      </Link>
                      <span className="shrink-0 text-[11px] text-muted-foreground">
                        {project.working_count} active
                        {project.needs_attention_count > 0
                          ? ` · ${project.needs_attention_count} attention`
                          : ""}
                      </span>
                    </div>
                    {project.digest && (
                      <p className="mt-1 line-clamp-3 whitespace-pre-wrap text-[11px] leading-snug text-muted-foreground">
                        {project.digest}
                      </p>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </section>

          {/* Specialist Roster */}
          {(bot.is_primary || rosterBots.length > 0 || onCreateBot) && (
            <section className="flex flex-col gap-2">
              <div className="flex items-center justify-between gap-2">
                <h3 className="text-xs font-medium text-muted-foreground">Specialist roster</h3>
                {onCreateBot && (
                  <Button
                    type="button"
                    variant="outline"
                    size="xs"
                    onClick={onCreateBot}
                    data-testid="bot-inspector-new-bot"
                  >
                    <PlusIcon aria-hidden="true" className="size-3" />
                    New bot
                  </Button>
                )}
              </div>
              {rosterBots.length === 0 ? (
                <p className="rounded-lg border border-border bg-card/40 px-3 py-2 text-xs text-muted-foreground">
                  No specialist bots yet. Add one to delegate focused work.
                </p>
              ) : (
                <ul className="flex flex-col gap-1.5">
                  {rosterBots.map((peer) => (
                    <li
                      key={peer.id}
                      className="flex items-center justify-between gap-2 rounded-lg border border-border bg-card/60 px-2.5 py-2"
                    >
                      <Link
                        to={`/bots/${peer.id}`}
                        className="flex min-w-0 flex-1 items-center gap-2 hover:opacity-90"
                      >
                        <BotAvatar
                          seed={peer.avatar_seed}
                          name={peer.name}
                          status={peer.status}
                          harness={peer.resolved_harness ?? peer.default_harness}
                          size={24}
                        />
                        <span className="min-w-0">
                          <span className="block truncate text-xs font-medium text-foreground">
                            {peer.name}
                          </span>
                          <span className="block truncate text-[11px] text-muted-foreground">
                            {peer.title || BOT_STATUS_VISUALS[peer.status].label}
                          </span>
                        </span>
                      </Link>
                      {onMessageBot && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="xs"
                          onClick={() => onMessageBot(peer.id)}
                          aria-label={`Message ${peer.name}`}
                          data-testid={`bot-inspector-message-${peer.id}`}
                        >
                          <SendIcon aria-hidden="true" className="size-3" />
                          Message
                        </Button>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </section>
          )}

          {/* Recent Exchanges */}
          <section className="flex flex-col gap-2">
            <h3 className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
              <MessageSquareIcon aria-hidden="true" className="size-3.5" />
              Recent exchanges
            </h3>
            {recentExchanges.length === 0 ? (
              <p className="rounded-lg border border-border bg-card/40 px-3 py-2 text-xs text-muted-foreground">
                No recent messages or handoffs yet.
              </p>
            ) : (
              <BotActivityStrip
                exchanges={recentExchanges}
                defaultExpanded
                className="rounded-lg border border-border px-2.5 py-2"
                testId="bot-inspector-activity"
              />
            )}
          </section>
        </TabsContent>

        {/* MEMORY */}
        <TabsContent value="memory" className="flex min-h-0 flex-col gap-3 overflow-y-auto p-4">
          <form
            onSubmit={(e) => void handleSaveMemory(e)}
            className="flex flex-col gap-2 rounded-lg border border-border bg-card/60 p-3"
          >
            <div className="flex items-center justify-between gap-2">
              <span className="text-xs font-medium text-foreground">
                {editingMemoryPath ? `Edit “${editingMemoryPath}”` : "Add memory entry"}
              </span>
              {editingMemoryPath && (
                <Button type="button" variant="ghost" size="xs" onClick={resetMemoryForm}>
                  Cancel
                </Button>
              )}
            </div>
            <div className="grid gap-2 sm:grid-cols-2">
              <Input
                value={memoryPathInput}
                onChange={(e) => setMemoryPathInput(e.target.value)}
                placeholder="Path (e.g. style_guide.md)"
                disabled={editingMemoryPath !== null}
                data-testid="bot-memory-path-input"
              />
              <Input
                value={memoryDescriptionInput}
                onChange={(e) => setMemoryDescriptionInput(e.target.value)}
                placeholder="Description (optional)"
                data-testid="bot-memory-description-input"
              />
            </div>
            <Textarea
              value={memoryContentInput}
              onChange={(e) => setMemoryContentInput(e.target.value)}
              placeholder="Durable fact, preference, or convention for this bot…"
              rows={2}
              data-testid="bot-memory-content-input"
            />
            {memoryError && (
              <p role="alert" className="text-xs text-destructive">
                {memoryError}
              </p>
            )}
            <div className="flex justify-end">
              <Button
                type="submit"
                size="sm"
                loading={putMemoryMutation.isPending}
                data-testid="bot-memory-save"
              >
                {editingMemoryPath ? "Update" : "Add entry"}
              </Button>
            </div>
          </form>

          {memory.length === 0 ? (
            <p className="rounded-lg border border-border bg-card/40 px-3 py-2 text-xs text-muted-foreground">
              No saved memories for {bot.name} yet.
            </p>
          ) : (
            <ul className="flex flex-col gap-2">
              {memory.map((entry) => (
                <li
                  key={entry.path}
                  className="flex flex-col gap-1 rounded-lg border border-border bg-card/60 px-3 py-2 text-xs"
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="flex min-w-0 flex-col gap-0.5">
                      <span className="truncate font-mono text-[11px] font-medium text-foreground">
                        {entry.path}
                      </span>
                      {entry.description && (
                        <span className="truncate text-[11px] text-muted-foreground">
                          {entry.description}
                        </span>
                      )}
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-xs"
                        aria-label={`Edit memory ${entry.path}`}
                        onClick={() => startEditMemory(entry)}
                      >
                        <PencilIcon aria-hidden="true" className="size-3" />
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-xs"
                        aria-label={`Delete memory ${entry.path}`}
                        onClick={() => void handleDeleteMemory(entry)}
                      >
                        <Trash2Icon aria-hidden="true" className="size-3 text-destructive" />
                      </Button>
                    </div>
                  </div>
                  <p className="whitespace-pre-wrap text-[11px] leading-snug text-muted-foreground">
                    {entry.content}
                  </p>
                </li>
              ))}
            </ul>
          )}
        </TabsContent>

        {/* ROUTINES */}
        <TabsContent value="routines" className="flex min-h-0 flex-col gap-3 overflow-y-auto p-4">
          <div className="flex items-center justify-between gap-2">
            <h3 className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
              <ClockIcon aria-hidden="true" className="size-3.5" />
              Matching scheduled tasks
            </h3>
            <Link to="/tasks" className="text-xs font-medium text-brand-accent hover:underline">
              Manage all
            </Link>
          </div>
          {routines.length === 0 ? (
            <div className="rounded-lg border border-border bg-card/40 px-3 py-3 text-xs text-muted-foreground">
              No scheduled tasks currently target this bot or its linked projects.{" "}
              <Link to="/tasks" className="font-medium text-brand-accent hover:underline">
                Open Tasks
              </Link>{" "}
              to schedule one.
            </div>
          ) : (
            <ul className="flex flex-col gap-2">
              {routines.map((task) => (
                <li
                  key={task.id}
                  className="flex flex-col gap-1 rounded-lg border border-border bg-card/60 px-3 py-2 text-xs"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate font-medium text-foreground">{task.name}</span>
                    <Badge
                      variant={task.state === "active" ? "secondary" : "outline"}
                      className="h-4 px-1.5 text-[10px]"
                    >
                      {task.state}
                    </Badge>
                  </div>
                  {task.rrule && (
                    <span className="truncate font-mono text-[10px] text-muted-foreground">
                      {task.rrule} ({task.timezone})
                    </span>
                  )}
                  {task.last_run_at && (
                    <span className="text-[11px] text-muted-foreground">
                      Last run: {new Date(task.last_run_at * 1000).toLocaleString()}
                    </span>
                  )}
                </li>
              ))}
            </ul>
          )}
        </TabsContent>

        {/* SETUP */}
        <TabsContent value="setup" className="flex min-h-0 flex-col gap-4 overflow-y-auto p-4">
          <form onSubmit={(e) => void handleSaveSetup(e)} className="flex flex-col gap-3">
            <label className="flex flex-col gap-1">
              <span className="text-xs font-medium text-muted-foreground">Name</span>
              <Input
                value={setupName}
                onChange={(e) => setSetupName(e.target.value)}
                data-testid="bot-setup-name-input"
              />
            </label>

            <label className="flex flex-col gap-1">
              <span className="text-xs font-medium text-muted-foreground">Title / Role</span>
              <Input
                value={setupTitle}
                onChange={(e) => setSetupTitle(e.target.value)}
                placeholder="e.g. Architecture & reviews"
                data-testid="bot-setup-title-input"
              />
            </label>

            <div className="flex flex-col gap-1.5">
              <span className="text-xs font-medium text-muted-foreground">Avatar</span>
              <div className="grid grid-cols-6 gap-1 rounded-lg border border-border bg-card/40 p-1.5">
                {BOT_AVATAR_PRESETS.map((preset) => {
                  const selected = preset.id === setupAvatarSeed;
                  return (
                    <button
                      key={preset.id}
                      type="button"
                      aria-label={`Select ${preset.label} avatar`}
                      aria-pressed={selected}
                      onClick={() => setSetupAvatarSeed(preset.id)}
                      className={cn(
                        "flex size-8 cursor-pointer items-center justify-center rounded-md border p-0.5 transition-colors outline-none focus-visible:ring-2 focus-visible:ring-ring",
                        selected
                          ? "border-brand-accent bg-brand-accent/10"
                          : "border-transparent hover:border-border hover:bg-muted/60",
                      )}
                    >
                      <BotAvatar
                        seed={preset.id}
                        name={preset.label}
                        size={22}
                        showHarnessBadge={false}
                        showStatusDot={false}
                      />
                    </button>
                  );
                })}
              </div>
            </div>

            <div className="flex flex-col gap-2 rounded-lg border border-border bg-card/40 p-2.5">
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs font-medium text-foreground">Default runtime</span>
                <OnDemandExecutionPicker
                  value={effectiveSetupExecutionMode}
                  onChange={setSetupExecutionMode}
                  eligibility={setupEligibility}
                  testIdPrefix="bot-inspector-setup"
                />
              </div>

              <Select
                value={resolvedSetupAgent?.id ?? undefined}
                onValueChange={(value) => {
                  setSetupAgentId(value);
                  setSetupEffort(DEFAULT_EFFORT_SENTINEL);
                }}
              >
                <SelectTrigger className="w-full" data-testid="bot-setup-harness-select">
                  <SelectValue placeholder="Default harness" />
                </SelectTrigger>
                <SelectContent>
                  {selectableAgents.map((agent) => (
                    <SelectItem key={agent.id} value={agent.id}>
                      <span className="inline-flex items-center gap-2">
                        <ComposerAgentIcon agent={agent} className="size-3.5" />
                        <span>{agent.display_name}</span>
                      </span>
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>

              <div className="grid gap-2 sm:grid-cols-2">
                <Input
                  value={setupModel}
                  onChange={(e) => setSetupModel(e.target.value)}
                  placeholder="Model override"
                  data-testid="bot-setup-model-input"
                />
                <Select value={setupEffort} onValueChange={setSetupEffort}>
                  <SelectTrigger className="w-full" data-testid="bot-setup-effort-select">
                    <SelectValue placeholder="Effort" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value={DEFAULT_EFFORT_SENTINEL}>Default effort</SelectItem>
                    {effortOptions.map((option) => (
                      <SelectItem key={option.value} value={option.value}>
                        {option.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            </div>

            <div className="grid gap-2 sm:grid-cols-2">
              <div className="flex flex-col gap-1">
                <span className="text-xs font-medium text-muted-foreground">Default host</span>
                <Select value={setupHostId} onValueChange={setSetupHostId}>
                  <SelectTrigger className="w-full" data-testid="bot-setup-host-select">
                    <SelectValue placeholder="Auto" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value={NO_HOST_SENTINEL}>Auto / default</SelectItem>
                    {(hostsQuery.data ?? []).map((host) => (
                      <SelectItem key={host.host_id} value={host.host_id}>
                        {host.name}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <label className="flex flex-col gap-1">
                <span className="text-xs font-medium text-muted-foreground">Max hop depth</span>
                <Select
                  value={String(setupMaxHopDepth)}
                  onValueChange={(value) => setSetupMaxHopDepth(Number(value))}
                >
                  <SelectTrigger className="w-full" data-testid="bot-setup-hop-depth-select">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="0">0 (no peer relays)</SelectItem>
                    <SelectItem value="1">1 hop</SelectItem>
                    <SelectItem value="2">2 hops</SelectItem>
                    <SelectItem value="3">3 hops</SelectItem>
                  </SelectContent>
                </Select>
              </label>
            </div>

            <label className="flex flex-col gap-1">
              <span className="text-xs font-medium text-muted-foreground">Default workspace</span>
              <Input
                value={setupWorkspace}
                onChange={(e) => setSetupWorkspace(e.target.value)}
                placeholder="/path/to/repo"
                data-testid="bot-setup-workspace-input"
              />
            </label>

            {(projectsQuery.data ?? []).length > 0 && (
              <div className="flex flex-col gap-1.5">
                <span className="text-xs font-medium text-muted-foreground">Linked projects</span>
                <div className="flex max-h-32 flex-col gap-1 overflow-y-auto rounded-lg border border-border bg-card/40 p-2">
                  {(projectsQuery.data ?? []).map((project) => (
                    <label
                      key={project.id}
                      className="flex cursor-pointer items-center gap-2 rounded px-1.5 py-1 text-xs hover:bg-muted/60"
                    >
                      <Checkbox
                        checked={setupProjectIds.includes(project.id)}
                        onCheckedChange={(value) => toggleSetupProject(project.id, value === true)}
                      />
                      <span className="truncate text-foreground">
                        {project.icon ? `${project.icon} ` : ""}
                        {project.name}
                      </span>
                    </label>
                  ))}
                </div>
              </div>
            )}

            <label className="flex flex-col gap-1">
              <span className="text-xs font-medium text-muted-foreground">
                Standing instructions
              </span>
              <Textarea
                value={setupInstructions}
                onChange={(e) => setSetupInstructions(e.target.value)}
                rows={4}
                data-testid="bot-setup-instructions-input"
              />
            </label>

            {setupError && (
              <p role="alert" className="text-xs text-destructive">
                {setupError}
              </p>
            )}

            <Button
              type="submit"
              loading={updateBotMutation.isPending}
              data-testid="bot-setup-save"
            >
              Save changes
            </Button>
          </form>

          {/* Danger Zone */}
          <div className="border-t border-border pt-3">
            {bot.is_primary ? (
              <div className="flex flex-col gap-1.5">
                <Button
                  type="button"
                  variant="destructive"
                  disabled
                  data-testid="bot-setup-delete-disabled"
                >
                  <Trash2Icon aria-hidden="true" className="size-3.5" />
                  Delete bot
                </Button>
                <p className="text-[11px] text-muted-foreground">
                  The primary orchestrator ({bot.name}) cannot be deleted.
                </p>
              </div>
            ) : confirmDelete ? (
              <div className="flex flex-col gap-2 rounded-lg border border-destructive/40 bg-destructive/10 p-2.5">
                <p className="text-xs text-foreground">
                  Delete <strong>{bot.name}</strong> and its bot memory?
                </p>
                <div className="flex items-center justify-end gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    size="xs"
                    onClick={() => setConfirmDelete(false)}
                    disabled={deleteBotMutation.isPending}
                  >
                    Cancel
                  </Button>
                  <Button
                    type="button"
                    variant="destructive"
                    size="xs"
                    loading={deleteBotMutation.isPending}
                    onClick={() => void handleDeleteBot()}
                    data-testid="bot-setup-delete-confirm"
                  >
                    Confirm delete
                  </Button>
                </div>
              </div>
            ) : (
              <Button
                type="button"
                variant="destructive"
                className="w-full"
                onClick={() => setConfirmDelete(true)}
                data-testid="bot-setup-delete"
              >
                <Trash2Icon aria-hidden="true" className="size-3.5" />
                Delete bot
              </Button>
            )}
          </div>
        </TabsContent>
      </Tabs>
    </aside>
  );
}
