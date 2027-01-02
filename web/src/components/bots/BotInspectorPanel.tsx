import { type FormEvent, useEffect, useMemo, useState } from "react";
import {
  ClockIcon,
  FolderKanbanIcon,
  MessageSquareIcon,
  PencilIcon,
  PlusIcon,
  RefreshCwIcon,
  SearchIcon,
  SendIcon,
  SparklesIcon,
  Trash2Icon,
  XIcon,
} from "lucide-react";
import { toast } from "sonner";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { CLAUDE_NATIVE_EFFORTS, PI_NATIVE_EFFORTS } from "@/components/HarnessConfigControls";
import { BotActivityStrip } from "@/components/bots/BotActivityStrip";
import { BOT_AVATAR_PRESETS, BOT_STATUS_VISUALS, BotAvatar } from "@/components/bots/BotAvatar";
import { BotMemoryDreamLog } from "@/components/bots/BotMemoryDreamLog";
import { BotMemoryObservabilityCard } from "@/components/bots/BotMemoryObservabilityCard";
import { BotPlaybookReviewCard } from "@/components/bots/BotPlaybookReviewCard";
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
  useBotDreamRuns,
  useBotMemoryMetrics,
  useBots,
  useDeleteBot,
  useDeleteBotMemory,
  useExportBotMemory,
  useImportBotMemory,
  usePinBotMemory,
  usePutBotCoreMemory,
  usePutBotMemory,
  usePutSharedBotProfile,
  useRecallBotMemory,
  useRefreshBotSnapshot,
  useReviewBotPlaybook,
  useSuggestBotPlaybooks,
  useTriggerBotDream,
  useUndoBotDreamRun,
  useUndoBotMemory,
  useUpdateBot,
} from "@/hooks/useBots";
import { useProjects } from "@/hooks/useConversations";
import { useHosts } from "@/hooks/useHosts";
import { selectableSessionAgents } from "@/lib/agentGrouping";
import type {
  BotCuratedMemoryState,
  BotDetail,
  BotExecutionMode,
  BotHindsightRecallMode,
  BotMemoryEntry,
  BotRecallResponse,
  BotSummary,
} from "@/lib/botsApi";
import { nativeCodingAgentForAvailableAgent } from "@/lib/nativeCodingAgents";
import {
  getOnDemandExecutionEligibility,
  type OnDemandExecutionMode,
} from "@/lib/onDemandExecution";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";

const DEFAULT_EFFORT_SENTINEL = "__default__";
const NO_HOST_SENTINEL = "__none__";
const DEFAULT_CORE_CHAR_LIMIT = 2_200;
const DEFAULT_PROFILE_CHAR_LIMIT = 1_400;

function effortOptionsForHarness(harness: string | null | undefined) {
  if (harness === "pi-native" || harness === "pi") return PI_NATIVE_EFFORTS;
  return CLAUDE_NATIVE_EFFORTS;
}

function emptyCuratedState(charLimit: number): BotCuratedMemoryState {
  return {
    entries: [],
    char_count: 0,
    char_limit: charLimit,
    usage_percent: 0,
    updated_at: 0,
  };
}

function meterBarClass(percent: number): string {
  if (percent >= 95) return "bg-destructive";
  if (percent >= 80) return "bg-amber-500";
  return "bg-brand-accent";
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
type MemorySubTab = "core" | "profile" | "topics" | "playbooks" | "dream";

const PLAYBOOK_STARTER_TEMPLATE =
  "## When to Use\nDescribe when to invoke this workflow.\n\n" +
  "## Procedure\n1. Step one.\n2. Step two.\n\n" +
  "## Pitfalls\n- Known edge cases to avoid.\n\n" +
  "## Verification\nHow to confirm success.";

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
    core_memory: coreMemoryRaw,
    shared_profile: sharedProfileRaw,
    snapshot,
    recent_exchanges: recentExchanges,
    linked_projects: linkedProjects,
    routines,
  } = detail;
  const coreMemory = coreMemoryRaw ?? emptyCuratedState(DEFAULT_CORE_CHAR_LIMIT);
  const sharedProfile = sharedProfileRaw ?? emptyCuratedState(DEFAULT_PROFILE_CHAR_LIMIT);
  const useSharedProfile = bot.use_shared_profile ?? true;
  const playbookWriteApproval = bot.playbook_write_approval ?? true;
  const dreamEnabled = bot.dream_enabled ?? true;
  const hindsightRecallMode: BotHindsightRecallMode = bot.hindsight_recall_mode ?? "off";

  const topicEntries = useMemo(() => memory.filter((entry) => entry.kind !== "playbook"), [memory]);
  const playbookEntries = useMemo(
    () =>
      memory
        .filter((entry) => entry.kind === "playbook")
        .sort((a, b) => {
          const rank = (s?: string) => (s === "staged" ? 0 : s === "active" ? 1 : 2);
          return rank(a.status) - rank(b.status) || a.path.localeCompare(b.path);
        }),
    [memory],
  );
  const stagedPlaybookCount = useMemo(
    () => playbookEntries.filter((entry) => entry.status === "staged").length,
    [playbookEntries],
  );

  const [tab, setTab] = useState<InspectorTab>("home");
  const [memorySubTab, setMemorySubTab] = useState<MemorySubTab>("core");

  const botsQuery = useBots({ enabled: !allBots });
  const rosterBots = useMemo(
    () => (allBots ?? botsQuery.data ?? []).filter((candidate) => candidate.id !== bot.id),
    [allBots, botsQuery.data, bot.id],
  );

  const projectsQuery = useProjects({ enabled: tab === "setup" });
  const agentsQuery = useAvailableAgents({ enabled: tab === "setup" });
  const hostsQuery = useHosts({ enabled: tab === "setup" });
  const dreamRunsQuery = useBotDreamRuns(bot.id, tab === "memory");
  const memoryMetricsQuery = useBotMemoryMetrics(bot.id, tab === "memory");

  const updateBotMutation = useUpdateBot();
  const deleteBotMutation = useDeleteBot();
  const putMemoryMutation = usePutBotMemory();
  const deleteMemoryMutation = useDeleteBotMemory();
  const putCoreMemoryMutation = usePutBotCoreMemory();
  const putSharedProfileMutation = usePutSharedBotProfile();
  const refreshSnapshotMutation = useRefreshBotSnapshot();
  const triggerDreamMutation = useTriggerBotDream();
  const undoDreamRunMutation = useUndoBotDreamRun();
  const exportMemoryMutation = useExportBotMemory();
  const importMemoryMutation = useImportBotMemory();
  const [undoingDreamRunId, setUndoingDreamRunId] = useState<string | null>(null);
  const recallMutation = useRecallBotMemory();
  const reviewPlaybookMutation = useReviewBotPlaybook();
  const suggestPlaybookMutation = useSuggestBotPlaybooks();
  const pinMemoryMutation = usePinBotMemory();
  const undoMemoryMutation = useUndoBotMemory();

  // Playbook inline composer state
  const [playbookPathInput, setPlaybookPathInput] = useState("playbooks/");
  const [playbookDescInput, setPlaybookDescInput] = useState("");
  const [playbookContentInput, setPlaybookContentInput] = useState(PLAYBOOK_STARTER_TEMPLATE);
  const [playbookError, setPlaybookError] = useState<string | null>(null);

  // Core memory inline editor state
  const [coreInput, setCoreInput] = useState("");
  const [editingCoreIdx, setEditingCoreIdx] = useState<number | null>(null);
  const [coreError, setCoreError] = useState<string | null>(null);

  // Shared profile inline editor state
  const [profileInput, setProfileInput] = useState("");
  const [editingProfileIdx, setEditingProfileIdx] = useState<number | null>(null);
  const [profileError, setProfileError] = useState<string | null>(null);

  // Topic memory inline editor state
  const [editingMemoryPath, setEditingMemoryPath] = useState<string | null>(null);
  const [memoryPathInput, setMemoryPathInput] = useState("");
  const [memoryDescriptionInput, setMemoryDescriptionInput] = useState("");
  const [memoryContentInput, setMemoryContentInput] = useState("");
  const [memoryError, setMemoryError] = useState<string | null>(null);

  // Episodic FTS5 recall state
  const [recallQuery, setRecallQuery] = useState("");
  const [recallIncludeProjects, setRecallIncludeProjects] = useState(false);
  const [recallResult, setRecallResult] = useState<BotRecallResponse | null>(null);
  const [recallError, setRecallError] = useState<string | null>(null);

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

  async function handleRefreshSnapshot(): Promise<void> {
    if (!snapshot?.session_id) return;
    try {
      await refreshSnapshotMutation.mutateAsync({
        botId: bot.id,
        sessionId: snapshot.session_id,
      });
      toast.success("Session snapshot refreshed");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Could not refresh snapshot.");
    }
  }

  async function handleSaveCore(event: FormEvent): Promise<void> {
    event.preventDefault();
    const trimmed = coreInput.trim();
    if (!trimmed) {
      setCoreError("Enter a core fact before saving.");
      return;
    }
    const nextEntries =
      editingCoreIdx !== null
        ? coreMemory.entries.map((item, idx) => (idx === editingCoreIdx ? trimmed : item))
        : [...coreMemory.entries, trimmed];
    setCoreError(null);
    try {
      await putCoreMemoryMutation.mutateAsync({
        botId: bot.id,
        payload: { entries: nextEntries },
      });
      toast.success(editingCoreIdx !== null ? "Core fact updated" : "Core fact saved");
      setEditingCoreIdx(null);
      setCoreInput("");
    } catch (err) {
      setCoreError(err instanceof Error ? err.message : "Could not save core fact.");
    }
  }

  async function handleDeleteCore(index: number): Promise<void> {
    const nextEntries = coreMemory.entries.filter((_, idx) => idx !== index);
    setCoreError(null);
    try {
      await putCoreMemoryMutation.mutateAsync({
        botId: bot.id,
        payload: { entries: nextEntries },
      });
      if (editingCoreIdx === index) {
        setEditingCoreIdx(null);
        setCoreInput("");
      }
      toast.success("Core fact removed");
    } catch (err) {
      setCoreError(err instanceof Error ? err.message : "Could not remove core fact.");
    }
  }

  async function handleSaveProfile(event: FormEvent): Promise<void> {
    event.preventDefault();
    const trimmed = profileInput.trim();
    if (!trimmed) {
      setProfileError("Enter a shared fact before saving.");
      return;
    }
    const nextEntries =
      editingProfileIdx !== null
        ? sharedProfile.entries.map((item, idx) => (idx === editingProfileIdx ? trimmed : item))
        : [...sharedProfile.entries, trimmed];
    setProfileError(null);
    try {
      await putSharedProfileMutation.mutateAsync({ entries: nextEntries });
      toast.success(editingProfileIdx !== null ? "Shared fact updated" : "Shared fact saved");
      setEditingProfileIdx(null);
      setProfileInput("");
    } catch (err) {
      setProfileError(err instanceof Error ? err.message : "Could not save shared fact.");
    }
  }

  async function handleDeleteProfile(index: number): Promise<void> {
    const nextEntries = sharedProfile.entries.filter((_, idx) => idx !== index);
    setProfileError(null);
    try {
      await putSharedProfileMutation.mutateAsync({ entries: nextEntries });
      if (editingProfileIdx === index) {
        setEditingProfileIdx(null);
        setProfileInput("");
      }
      toast.success("Shared fact removed");
    } catch (err) {
      setProfileError(err instanceof Error ? err.message : "Could not remove shared fact.");
    }
  }

  async function handleToggleSharedProfile(checked: boolean): Promise<void> {
    setProfileError(null);
    try {
      await updateBotMutation.mutateAsync({
        botId: bot.id,
        payload: { use_shared_profile: checked },
      });
      toast.success(
        checked ? "Shared profile enabled for this bot" : "Shared profile disabled for this bot",
      );
    } catch (err) {
      setProfileError(
        err instanceof Error ? err.message : "Could not update shared profile setting.",
      );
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
          {snapshot?.session_id && (
            <div
              data-testid="bot-snapshot-status"
              className={cn(
                "flex items-center justify-between gap-2 rounded-lg border px-3 py-2 text-[11px]",
                snapshot.stale
                  ? "border-amber-500/40 bg-amber-500/10 text-foreground"
                  : "border-border bg-card/40 text-muted-foreground",
              )}
            >
              <span className="min-w-0 leading-snug">
                {snapshot.stale
                  ? "Memory updated since session start"
                  : snapshot.frozen_at
                    ? "Frozen snapshot active (prefix-cache safe)"
                    : "Snapshot freezes on next session turn"}
              </span>
              <Button
                type="button"
                variant={snapshot.stale ? "secondary" : "ghost"}
                size="xs"
                loading={refreshSnapshotMutation.isPending}
                onClick={() => void handleRefreshSnapshot()}
                data-testid="bot-snapshot-refresh"
                className="shrink-0 gap-1"
              >
                <RefreshCwIcon aria-hidden="true" className="size-3" />
                {snapshot.stale ? "Refresh snapshot" : "Refresh"}
              </Button>
            </div>
          )}

          <div
            role="tablist"
            aria-label="Bot memory sections"
            className="grid grid-cols-5 gap-1 rounded-lg border border-border bg-card/40 p-1"
          >
            <button
              type="button"
              role="tab"
              aria-selected={memorySubTab === "core"}
              data-testid="bot-memory-subtab-core"
              onClick={() => setMemorySubTab("core")}
              className={cn(
                "rounded-md px-1 py-1 text-[11px] font-medium transition-colors",
                memorySubTab === "core"
                  ? "bg-background text-foreground shadow-xs"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              Core ({coreMemory.entries.length})
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={memorySubTab === "profile"}
              data-testid="bot-memory-subtab-profile"
              onClick={() => setMemorySubTab("profile")}
              className={cn(
                "rounded-md px-1 py-1 text-[11px] font-medium transition-colors",
                memorySubTab === "profile"
                  ? "bg-background text-foreground shadow-xs"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              Profile
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={memorySubTab === "topics"}
              data-testid="bot-memory-subtab-topics"
              onClick={() => setMemorySubTab("topics")}
              className={cn(
                "rounded-md px-1 py-1 text-[11px] font-medium transition-colors",
                memorySubTab === "topics"
                  ? "bg-background text-foreground shadow-xs"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              Topics ({topicEntries.length})
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={memorySubTab === "playbooks"}
              data-testid="bot-memory-subtab-playbooks"
              onClick={() => setMemorySubTab("playbooks")}
              className={cn(
                "relative rounded-md px-1 py-1 text-[11px] font-medium transition-colors",
                memorySubTab === "playbooks"
                  ? "bg-background text-foreground shadow-xs"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              Playbooks
              {stagedPlaybookCount > 0 && (
                <span className="ml-0.5 inline-flex rounded-full bg-amber-500/20 px-1 text-[9px] font-semibold text-amber-700 dark:text-amber-300">
                  {stagedPlaybookCount}
                </span>
              )}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={memorySubTab === "dream"}
              data-testid="bot-memory-subtab-dream"
              onClick={() => setMemorySubTab("dream")}
              className={cn(
                "rounded-md px-1 py-1 text-[11px] font-medium transition-colors",
                memorySubTab === "dream"
                  ? "bg-background text-foreground shadow-xs"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              Dream
            </button>
          </div>

          {memorySubTab === "core" && (
            <div className="flex flex-col gap-3">
              <div
                data-testid="bot-core-budget-meter"
                className="flex flex-col gap-1.5 rounded-lg border border-border bg-card/40 px-3 py-2"
              >
                <div className="flex items-center justify-between gap-2 text-[11px]">
                  <span className="font-medium text-foreground">Core memory budget</span>
                  <span className="font-mono text-muted-foreground">
                    {coreMemory.usage_percent}% — {coreMemory.char_count.toLocaleString()} /{" "}
                    {coreMemory.char_limit.toLocaleString()} chars
                  </span>
                </div>
                <div className="h-1.5 w-full overflow-hidden rounded-full bg-muted">
                  <div
                    className={cn(
                      "h-full rounded-full transition-all",
                      meterBarClass(coreMemory.usage_percent),
                    )}
                    style={{ width: `${Math.min(100, coreMemory.usage_percent)}%` }}
                  />
                </div>
                <p className="text-[11px] leading-snug text-muted-foreground">
                  Dense facts &amp; rules frozen into {bot.name}&apos;s system prompt at session
                  start for fast prefix caching.
                </p>
              </div>

              <form
                onSubmit={(e) => void handleSaveCore(e)}
                className="flex flex-col gap-2 rounded-lg border border-border bg-card/60 p-3"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-medium text-foreground">
                    {editingCoreIdx !== null ? "Edit core fact" : "Add core fact"}
                  </span>
                  {editingCoreIdx !== null && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="xs"
                      onClick={() => {
                        setEditingCoreIdx(null);
                        setCoreInput("");
                        setCoreError(null);
                      }}
                    >
                      Cancel
                    </Button>
                  )}
                </div>
                <Textarea
                  value={coreInput}
                  onChange={(e) => setCoreInput(e.target.value)}
                  placeholder="Concise standing rule or environment fact…"
                  rows={2}
                  data-testid="bot-core-input"
                />
                {coreError && (
                  <p role="alert" className="text-xs text-destructive">
                    {coreError}
                  </p>
                )}
                <div className="flex justify-end">
                  <Button
                    type="submit"
                    size="sm"
                    loading={putCoreMemoryMutation.isPending}
                    data-testid="bot-core-save"
                  >
                    {editingCoreIdx !== null ? "Update" : "Add core fact"}
                  </Button>
                </div>
              </form>

              {coreMemory.entries.length === 0 ? (
                <p className="rounded-lg border border-border bg-card/40 px-3 py-2 text-xs text-muted-foreground">
                  No core facts saved for {bot.name} yet.
                </p>
              ) : (
                <ul className="flex flex-col gap-2">
                  {coreMemory.entries.map((item, idx) => (
                    <li
                      key={item}
                      data-testid={`bot-core-entry-${idx}`}
                      className="flex items-start justify-between gap-2 rounded-lg border border-border bg-card/60 px-3 py-2 text-xs"
                    >
                      <span className="min-w-0 whitespace-pre-wrap text-[11px] leading-snug text-foreground">
                        {item}
                      </span>
                      <div className="flex shrink-0 items-center gap-1">
                        <Button
                          type="button"
                          variant="ghost"
                          size="icon-xs"
                          aria-label={`Edit core fact ${idx + 1}`}
                          onClick={() => {
                            setEditingCoreIdx(idx);
                            setCoreInput(item);
                            setCoreError(null);
                          }}
                        >
                          <PencilIcon aria-hidden="true" className="size-3" />
                        </Button>
                        <Button
                          type="button"
                          variant="ghost"
                          size="icon-xs"
                          aria-label={`Delete core fact ${idx + 1}`}
                          onClick={() => void handleDeleteCore(idx)}
                        >
                          <Trash2Icon aria-hidden="true" className="size-3 text-destructive" />
                        </Button>
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}

          {memorySubTab === "profile" && (
            <div className="flex flex-col gap-3">
              <div className="flex flex-col gap-2 rounded-lg border border-border bg-card/40 px-3 py-2.5">
                <label className="flex cursor-pointer items-center gap-2 text-xs font-medium text-foreground">
                  <Checkbox
                    checked={useSharedProfile}
                    disabled={updateBotMutation.isPending}
                    onCheckedChange={(checked) => void handleToggleSharedProfile(checked === true)}
                    data-testid="bot-shared-profile-toggle"
                  />
                  <span>Inherit shared profile</span>
                </label>
                <p className="text-[11px] leading-snug text-muted-foreground">
                  {useSharedProfile
                    ? "These durable facts are shared across all opted-in bots to prevent drift."
                    : `Disabled for ${bot.name}. Re-enable to include shared profile facts in its frozen snapshot.`}
                </p>
              </div>

              <div
                data-testid="bot-profile-budget-meter"
                className="flex flex-col gap-1.5 rounded-lg border border-border bg-card/40 px-3 py-2"
              >
                <div className="flex items-center justify-between gap-2 text-[11px]">
                  <span className="font-medium text-foreground">Shared profile budget</span>
                  <span className="font-mono text-muted-foreground">
                    {sharedProfile.usage_percent}% — {sharedProfile.char_count.toLocaleString()} /{" "}
                    {sharedProfile.char_limit.toLocaleString()} chars
                  </span>
                </div>
                <div className="h-1.5 w-full overflow-hidden rounded-full bg-muted">
                  <div
                    className={cn(
                      "h-full rounded-full transition-all",
                      meterBarClass(sharedProfile.usage_percent),
                    )}
                    style={{ width: `${Math.min(100, sharedProfile.usage_percent)}%` }}
                  />
                </div>
              </div>

              <form
                onSubmit={(e) => void handleSaveProfile(e)}
                className="flex flex-col gap-2 rounded-lg border border-border bg-card/60 p-3"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-medium text-foreground">
                    {editingProfileIdx !== null ? "Edit shared fact" : "Add shared fact"}
                  </span>
                  {editingProfileIdx !== null && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="xs"
                      onClick={() => {
                        setEditingProfileIdx(null);
                        setProfileInput("");
                        setProfileError(null);
                      }}
                    >
                      Cancel
                    </Button>
                  )}
                </div>
                <Textarea
                  value={profileInput}
                  onChange={(e) => setProfileInput(e.target.value)}
                  placeholder="User preference, tool stack, or org rule shared across bots…"
                  rows={2}
                  data-testid="bot-profile-input"
                />
                {profileError && (
                  <p role="alert" className="text-xs text-destructive">
                    {profileError}
                  </p>
                )}
                <div className="flex justify-end">
                  <Button
                    type="submit"
                    size="sm"
                    loading={putSharedProfileMutation.isPending}
                    data-testid="bot-profile-save"
                  >
                    {editingProfileIdx !== null ? "Update" : "Add shared fact"}
                  </Button>
                </div>
              </form>

              {sharedProfile.entries.length === 0 ? (
                <p className="rounded-lg border border-border bg-card/40 px-3 py-2 text-xs text-muted-foreground">
                  No shared profile facts saved yet.
                </p>
              ) : (
                <ul className="flex flex-col gap-2">
                  {sharedProfile.entries.map((item, idx) => (
                    <li
                      key={item}
                      data-testid={`bot-profile-entry-${idx}`}
                      className="flex items-start justify-between gap-2 rounded-lg border border-border bg-card/60 px-3 py-2 text-xs"
                    >
                      <span className="min-w-0 whitespace-pre-wrap text-[11px] leading-snug text-foreground">
                        {item}
                      </span>
                      <div className="flex shrink-0 items-center gap-1">
                        <Button
                          type="button"
                          variant="ghost"
                          size="icon-xs"
                          aria-label={`Edit shared fact ${idx + 1}`}
                          onClick={() => {
                            setEditingProfileIdx(idx);
                            setProfileInput(item);
                            setProfileError(null);
                          }}
                        >
                          <PencilIcon aria-hidden="true" className="size-3" />
                        </Button>
                        <Button
                          type="button"
                          variant="ghost"
                          size="icon-xs"
                          aria-label={`Delete shared fact ${idx + 1}`}
                          onClick={() => void handleDeleteProfile(idx)}
                        >
                          <Trash2Icon aria-hidden="true" className="size-3 text-destructive" />
                        </Button>
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}

          {memorySubTab === "topics" && (
            <div className="flex flex-col gap-3">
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

              {topicEntries.length === 0 ? (
                <p className="rounded-lg border border-border bg-card/40 px-3 py-2 text-xs text-muted-foreground">
                  No saved topic memories for {bot.name} yet.
                </p>
              ) : (
                <ul className="flex flex-col gap-2">
                  {topicEntries.map((entry) => (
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
            </div>
          )}

          {memorySubTab === "playbooks" && (
            <div className="flex flex-col gap-3">
              <div className="flex flex-col gap-2 rounded-lg border border-border bg-card/40 px-3 py-2.5">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5 text-xs font-medium text-foreground">
                      <SparklesIcon aria-hidden="true" className="size-3.5 text-brand-accent" />
                      <span>Draft skills from repeated runs</span>
                    </div>
                    <p className="mt-0.5 text-[11px] leading-snug text-muted-foreground">
                      Groups successful runs by goal and tool sequence, redacts secrets, and stages
                      a draft for your review.
                    </p>
                  </div>
                  <Button
                    type="button"
                    size="sm"
                    variant="secondary"
                    loading={suggestPlaybookMutation.isPending}
                    onClick={() => {
                      void suggestPlaybookMutation
                        .mutateAsync({ botId: bot.id })
                        .then((result) =>
                          toast.success(
                            result.drafts.length > 0
                              ? `Staged ${result.drafts.length} draft skill${
                                  result.drafts.length === 1 ? "" : "s"
                                }.`
                              : "No repeated successful runs found yet.",
                          ),
                        )
                        .catch((err: unknown) =>
                          toast.error(
                            err instanceof Error ? err.message : "Could not suggest playbooks.",
                          ),
                        );
                    }}
                    data-testid="bot-playbook-suggest"
                    className="shrink-0"
                  >
                    Suggest from runs
                  </Button>
                </div>
              </div>
              <label className="flex cursor-pointer items-start gap-2 rounded-lg border border-border bg-card/40 px-3 py-2 text-xs">
                <Checkbox
                  checked={playbookWriteApproval}
                  onCheckedChange={(checked) => {
                    const next = Boolean(checked);
                    void updateBotMutation
                      .mutateAsync({ botId: bot.id, payload: { playbook_write_approval: next } })
                      .then(() =>
                        toast.success(
                          next
                            ? "Bot-authored playbooks will stage for your approval."
                            : "Bot-authored playbooks will activate immediately.",
                        ),
                      )
                      .catch((err: unknown) =>
                        toast.error(
                          err instanceof Error ? err.message : "Failed to update setting.",
                        ),
                      );
                  }}
                  data-testid="bot-playbook-approval-toggle"
                  className="mt-0.5"
                />
                <span className="flex flex-col gap-0.5">
                  <span className="font-medium text-foreground">
                    Require approval for bot playbooks
                  </span>
                  <span className="text-[11px] text-muted-foreground">
                    Staged playbooks stay out of {bot.name}&apos;s prompt until approved.
                  </span>
                </span>
              </label>

              {playbookEntries.length === 0 ? (
                <p className="rounded-lg border border-border bg-card/40 px-3 py-2 text-xs text-muted-foreground">
                  No procedural playbooks yet. Add one below or let {bot.name} stage a workflow.
                </p>
              ) : (
                <ul className="flex flex-col gap-2">
                  {playbookEntries.map((entry) => (
                    <BotPlaybookReviewCard
                      key={entry.path}
                      entry={entry}
                      allBots={rosterBots}
                      busy={
                        reviewPlaybookMutation.isPending ||
                        pinMemoryMutation.isPending ||
                        undoMemoryMutation.isPending ||
                        deleteMemoryMutation.isPending
                      }
                      onApprove={(item) => {
                        void reviewPlaybookMutation
                          .mutateAsync({ botId: bot.id, path: item.path, decision: "approve" })
                          .then(() => toast.success(`Approved ${item.path}`))
                          .catch((err: unknown) =>
                            toast.error(err instanceof Error ? err.message : "Approve failed."),
                          );
                      }}
                      onReject={(item) => {
                        void reviewPlaybookMutation
                          .mutateAsync({ botId: bot.id, path: item.path, decision: "dismiss" })
                          .then(() => toast.success(`Dismissed ${item.path}`))
                          .catch((err: unknown) =>
                            toast.error(err instanceof Error ? err.message : "Dismiss failed."),
                          );
                      }}
                      onEdit={(item, content, description) => {
                        void reviewPlaybookMutation
                          .mutateAsync({
                            botId: bot.id,
                            path: item.path,
                            decision: "edit",
                            content,
                            description,
                          })
                          .then(() => toast.success(`Updated ${item.path}`))
                          .catch((err: unknown) =>
                            toast.error(err instanceof Error ? err.message : "Edit failed."),
                          );
                      }}
                      onRollback={(item) => {
                        void reviewPlaybookMutation
                          .mutateAsync({ botId: bot.id, path: item.path, decision: "rollback" })
                          .then(() => toast.success(`Rolled back ${item.path}`))
                          .catch((err: unknown) =>
                            toast.error(err instanceof Error ? err.message : "Rollback failed."),
                          );
                      }}
                      onShare={(item, targetBotIds) => {
                        void reviewPlaybookMutation
                          .mutateAsync({
                            botId: bot.id,
                            path: item.path,
                            decision: "share",
                            shared_with_bot_ids: targetBotIds,
                          })
                          .then(() => toast.success(`Updated sharing for ${item.path}`))
                          .catch((err: unknown) =>
                            toast.error(err instanceof Error ? err.message : "Sharing failed."),
                          );
                      }}
                      onRestore={(item) => {
                        void reviewPlaybookMutation
                          .mutateAsync({ botId: bot.id, path: item.path, decision: "restore" })
                          .then(() => toast.success(`Restored ${item.path}`))
                          .catch((err: unknown) =>
                            toast.error(err instanceof Error ? err.message : "Restore failed."),
                          );
                      }}
                      onTogglePin={(item) => {
                        void pinMemoryMutation
                          .mutateAsync({
                            botId: bot.id,
                            path: item.path,
                            pinned: !item.pinned,
                          })
                          .catch((err: unknown) =>
                            toast.error(err instanceof Error ? err.message : "Pin update failed."),
                          );
                      }}
                      onUndo={(item) => {
                        void undoMemoryMutation
                          .mutateAsync({ botId: bot.id, path: item.path })
                          .then(() => toast.success(`Restored previous version of ${item.path}`))
                          .catch((err: unknown) =>
                            toast.error(err instanceof Error ? err.message : "Undo failed."),
                          );
                      }}
                      onDelete={(item) => void handleDeleteMemory(item)}
                    />
                  ))}
                </ul>
              )}

              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  const path = playbookPathInput.trim();
                  if (!path || path === "playbooks/") {
                    setPlaybookError("Provide a playbook path (e.g. playbooks/release.md).");
                    return;
                  }
                  setPlaybookError(null);
                  void putMemoryMutation
                    .mutateAsync({
                      botId: bot.id,
                      payload: {
                        path,
                        description: playbookDescInput.trim(),
                        content: playbookContentInput,
                        kind: "playbook",
                      },
                    })
                    .then(() => {
                      setPlaybookPathInput("playbooks/");
                      setPlaybookDescInput("");
                      setPlaybookContentInput(PLAYBOOK_STARTER_TEMPLATE);
                      toast.success("Playbook saved.");
                    })
                    .catch((err: unknown) =>
                      setPlaybookError(
                        err instanceof Error ? err.message : "Failed to save playbook.",
                      ),
                    );
                }}
                className="flex flex-col gap-2 rounded-lg border border-border bg-card/60 p-3"
              >
                <span className="text-xs font-medium text-foreground">New 4-section playbook</span>
                <div className="grid gap-2 sm:grid-cols-2">
                  <Input
                    value={playbookPathInput}
                    onChange={(e) => setPlaybookPathInput(e.target.value)}
                    placeholder="playbooks/release.md"
                    data-testid="bot-playbook-path-input"
                  />
                  <Input
                    value={playbookDescInput}
                    onChange={(e) => setPlaybookDescInput(e.target.value)}
                    placeholder="One-line summary"
                    data-testid="bot-playbook-desc-input"
                  />
                </div>
                <Textarea
                  value={playbookContentInput}
                  onChange={(e) => setPlaybookContentInput(e.target.value)}
                  rows={5}
                  data-testid="bot-playbook-content-input"
                />
                {playbookError && (
                  <p role="alert" className="text-xs text-destructive">
                    {playbookError}
                  </p>
                )}
                <div className="flex justify-end">
                  <Button
                    type="submit"
                    size="sm"
                    loading={putMemoryMutation.isPending}
                    data-testid="bot-playbook-save"
                  >
                    Save playbook
                  </Button>
                </div>
              </form>
            </div>
          )}

          {memorySubTab === "dream" && (
            <BotMemoryDreamLog
              botName={bot.name}
              dreamEnabled={dreamEnabled}
              runs={dreamRunsQuery.data ?? []}
              isLoading={dreamRunsQuery.isLoading}
              isDreaming={triggerDreamMutation.isPending}
              isUpdatingToggle={updateBotMutation.isPending}
              isUndoingRunId={undoingDreamRunId}
              onToggleDreamEnabled={(enabled) => {
                void updateBotMutation
                  .mutateAsync({ botId: bot.id, payload: { dream_enabled: enabled } })
                  .then(() =>
                    toast.success(
                      enabled ? "Automatic /dream enabled." : "Automatic /dream paused.",
                    ),
                  )
                  .catch((err: unknown) =>
                    toast.error(err instanceof Error ? err.message : "Could not update /dream."),
                  );
              }}
              onDreamNow={() => {
                void triggerDreamMutation
                  .mutateAsync({ botId: bot.id, trigger: "manual" })
                  .then((run) =>
                    toast.success(
                      `Dream finished: ${run.entries_changed} changed / ${run.entries_checked} checked.`,
                    ),
                  )
                  .catch((err: unknown) =>
                    toast.error(err instanceof Error ? err.message : "Dream consolidation failed."),
                  );
              }}
              onUndoRun={(runId) => {
                setUndoingDreamRunId(runId);
                void undoDreamRunMutation
                  .mutateAsync({ botId: bot.id, runId })
                  .then(() => toast.success("Reverted dream run changes."))
                  .catch((err: unknown) =>
                    toast.error(err instanceof Error ? err.message : "Could not undo dream run."),
                  )
                  .finally(() => setUndoingDreamRunId(null));
              }}
            />
          )}

          <div className="mt-1 flex flex-col gap-2 rounded-lg border border-border bg-card/40 p-3">
            <div className="flex items-center justify-between gap-2">
              <span className="flex items-center gap-1.5 text-xs font-medium text-foreground">
                <SearchIcon aria-hidden="true" className="size-3.5 text-muted-foreground" />
                Recall past sessions
              </span>
              <label className="flex cursor-pointer items-center gap-1.5 text-[11px] text-muted-foreground">
                <Checkbox
                  checked={recallIncludeProjects}
                  onCheckedChange={(checked) => setRecallIncludeProjects(Boolean(checked))}
                  data-testid="bot-recall-include-projects"
                />
                Linked projects
              </label>
            </div>
            <form
              onSubmit={(e) => {
                e.preventDefault();
                const q = recallQuery.trim();
                if (!q) return;
                setRecallError(null);
                void recallMutation
                  .mutateAsync({
                    botId: bot.id,
                    query: q,
                    include_projects: recallIncludeProjects,
                    limit: 8,
                  })
                  .then((res) => setRecallResult(res))
                  .catch((err: unknown) =>
                    setRecallError(err instanceof Error ? err.message : "Recall search failed."),
                  );
              }}
              className="flex items-center gap-1.5"
            >
              <Input
                value={recallQuery}
                onChange={(e) => setRecallQuery(e.target.value)}
                placeholder="Search past bot transcripts…"
                className="h-8 text-xs"
                data-testid="bot-recall-input"
              />
              <Button
                type="submit"
                size="sm"
                variant="secondary"
                loading={recallMutation.isPending}
                data-testid="bot-recall-submit"
                className="h-8 shrink-0 px-2.5 text-xs"
              >
                Search
              </Button>
            </form>
            {recallError && (
              <p role="alert" className="text-xs text-destructive">
                {recallError}
              </p>
            )}
            {recallResult && (
              <div data-testid="bot-recall-results" className="flex flex-col gap-1.5">
                <p className="text-[11px] text-muted-foreground">
                  {recallResult.matches.length} match
                  {recallResult.matches.length === 1 ? "" : "es"} across{" "}
                  {recallResult.searched_session_count} session
                  {recallResult.searched_session_count === 1 ? "" : "s"}
                </p>
                {recallResult.matches.length === 0 ? (
                  <p className="text-[11px] text-muted-foreground">No matching snippets found.</p>
                ) : (
                  <ul className="flex flex-col gap-1.5">
                    {recallResult.matches.map((hit) => (
                      <li
                        key={hit.item_id}
                        className="rounded-md border border-border/80 bg-background/70 px-2.5 py-1.5 text-[11px]"
                      >
                        <div className="mb-0.5 flex items-center justify-between gap-2 text-[10px] text-muted-foreground">
                          <span className="truncate font-medium text-foreground/85">
                            {hit.session_title || hit.session_id.slice(0, 8)}
                          </span>
                          <Badge variant="outline" className="h-4 px-1 text-[9px] uppercase">
                            {hit.scope}
                          </Badge>
                        </div>
                        <p className="line-clamp-2 leading-snug text-muted-foreground">
                          {hit.snippet}
                        </p>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            )}
          </div>

          <BotMemoryObservabilityCard
            metrics={
              memoryMetricsQuery.data ?? {
                bot_id: bot.id,
                core_memory: {
                  count: coreMemory.entries.length,
                  char_count: coreMemory.char_count,
                  char_limit: coreMemory.char_limit,
                  usage_percent: coreMemory.usage_percent,
                },
                shared_profile: {
                  enabled: useSharedProfile,
                  count: sharedProfile.entries.length,
                  char_count: sharedProfile.char_count,
                  char_limit: sharedProfile.char_limit,
                  usage_percent: sharedProfile.usage_percent,
                },
                entries: {
                  total: memory.length,
                  active: memory.filter((e) => (e.status ?? "active") === "active").length,
                  staged: memory.filter((e) => e.status === "staged").length,
                  archived: memory.filter((e) => e.status === "archived").length,
                  pinned: memory.filter((e) => Boolean(e.pinned)).length,
                  playbooks: memory.filter((e) => e.kind === "playbook").length,
                  working: memory.filter((e) => e.kind === "working").length,
                },
                snapshot: {
                  session_id: snapshot?.session_id ?? bot.home_session_id,
                  frozen_at: snapshot?.frozen_at ?? null,
                  stale: snapshot?.stale ?? false,
                  prefix_cached: Boolean(snapshot?.frozen_at) && !snapshot?.stale,
                },
                dream: {
                  enabled: dreamEnabled,
                  total_runs: dreamRunsQuery.data?.length ?? 0,
                  total_mutations:
                    dreamRunsQuery.data?.reduce((acc, r) => acc + r.mutations.length, 0) ?? 0,
                  total_undos: dreamRunsQuery.data?.filter((r) => r.undone_at !== null).length ?? 0,
                  last_run_at: dreamRunsQuery.data?.[0]?.finished_at ?? null,
                },
                provider: {
                  provider: "local",
                  hindsight_available: false,
                  recall_mode: hindsightRecallMode,
                  bank_id: "",
                },
              }
            }
            recallMode={hindsightRecallMode}
            isUpdatingMode={updateBotMutation.isPending}
            isExporting={exportMemoryMutation.isPending}
            isImporting={importMemoryMutation.isPending}
            onChangeRecallMode={(mode) => {
              void updateBotMutation
                .mutateAsync({ botId: bot.id, payload: { hindsight_recall_mode: mode } })
                .then(() => toast.success(`Hindsight recall mode set to ${mode}.`))
                .catch((err: unknown) =>
                  toast.error(err instanceof Error ? err.message : "Could not update recall mode."),
                );
            }}
            onExport={(format) => {
              void exportMemoryMutation
                .mutateAsync({ botId: bot.id, format })
                .then((res) => {
                  const content =
                    res.format === "markdown"
                      ? (res.markdown ?? "")
                      : JSON.stringify(res.bundle ?? {}, null, 2);
                  const mime = res.format === "markdown" ? "text/markdown" : "application/json";
                  const blob = new Blob([content], { type: mime });
                  const url = URL.createObjectURL(blob);
                  const anchor = document.createElement("a");
                  anchor.href = url;
                  anchor.download = res.filename;
                  anchor.click();
                  URL.revokeObjectURL(url);
                  toast.success(`Exported ${res.filename}`);
                })
                .catch((err: unknown) =>
                  toast.error(err instanceof Error ? err.message : "Export failed."),
                );
            }}
            onImportJsonText={(jsonText) => {
              let parsed: unknown;
              try {
                parsed = JSON.parse(jsonText);
              } catch {
                toast.error("Invalid JSON file.");
                return;
              }
              if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
                toast.error("Import file must contain a JSON object.");
                return;
              }
              const obj = parsed as Record<string, unknown>;
              const bundle =
                obj.bundle && typeof obj.bundle === "object" && !Array.isArray(obj.bundle)
                  ? (obj.bundle as Record<string, unknown>)
                  : obj;
              void importMemoryMutation
                .mutateAsync({ botId: bot.id, bundle })
                .then((res) => {
                  const total = res.imported_core + res.imported_profile + res.imported_entries;
                  const skippedSuffix =
                    res.skipped.length > 0 ? ` (${res.skipped.length} skipped by guard)` : "";
                  toast.success(`Imported ${total} item(s)${skippedSuffix}.`);
                })
                .catch((err: unknown) =>
                  toast.error(err instanceof Error ? err.message : "Import failed."),
                );
            }}
          />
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
