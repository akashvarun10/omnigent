import { useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import {
  AlertTriangleIcon,
  ArrowRightLeftIcon,
  ChevronDownIcon,
  ChevronUpIcon,
  GitBranchIcon,
  InfoIcon,
  MonitorCloudIcon,
} from "lucide-react";
import { OnDemandExecutionPicker } from "@/components/composer/OnDemandExecutionPicker";
import { BotAvatar } from "@/components/bots/BotAvatar";
import {
  BotHandoffTransferPanel,
  type BotHandoffTransferPanelResult,
} from "@/components/bots/BotHandoffTransferPanel";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectSeparator,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useSessionAgent } from "@/hooks/useAgents";
import { useBots, useBotsEnabled, useHandoffBotSession } from "@/hooks/useBots";
import {
  prefetchAvailableAgentDetails,
  useAvailableAgents,
  type AvailableAgent,
} from "@/hooks/useAvailableAgents";
import { useDirectorySessions } from "@/hooks/useDirectorySessions";
import { checkHostDirectory, hostDirectoryMissing } from "@/hooks/useHostFilesystem";
import { useHosts } from "@/hooks/useHosts";
import {
  newSandboxModelOptions,
  noReachableModelsMessage,
  useNewSandboxModelCatalog,
} from "@/hooks/useNewSandboxModelCatalog";
import { useRecentWorkspaces } from "@/hooks/useRecentWorkspaces";
import { useRunnerHealthRegistration } from "@/hooks/RunnerHealthProvider";
import { markSandboxLaunch } from "@/hooks/useSandboxLaunchSelectionCheck";
import { useSession } from "@/hooks/useSession";
import { partitionAgentsByKind, selectableSessionAgents } from "@/lib/agentGrouping";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { sandboxOptionLabel, sandboxProviderOptions } from "@/lib/capabilities";
import { agentRootName, harnessFamily } from "@/lib/forkHarness";
import { rememberForkSource } from "@/lib/forkSources";
import { getCliServerUrl } from "@/lib/host";
import { sandboxHostChoice, sandboxHostChoiceProvider } from "@/lib/hostPreferences";
import { getCurrentUserId } from "@/lib/identity";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { managedSandboxHostId } from "@/lib/managedSandboxHost";
import {
  nativeCodingAgentForAvailableAgent,
  nativeCodingAgentForSession,
} from "@/lib/nativeCodingAgents";
import {
  buildOnDemandExecutionLabels,
  getOnDemandExecutionEligibility,
  readOnDemandExecutionMode,
  type OnDemandExecutionMode,
} from "@/lib/onDemandExecution";
import type { LastSandboxRepo } from "@/lib/repoPreferences";
import { useNavigate } from "@/lib/routing";
import {
  composeSandboxWorkspaces,
  isValidSandboxBranch,
  isValidSandboxRepoUrl,
  isValidSandboxWorkspaceLength,
  MAX_SANDBOX_REPOS,
  SANDBOX_WORKSPACE_LENGTH_MESSAGE,
  splitSandboxWorkspace,
} from "@/lib/sandboxRepositories";
import { launchBotRunner, saveBotDraft } from "@/lib/botDelivery";
import { setSessionDraft } from "@/lib/sessionDrafts";
import {
  retrySessionHandoffTransfer,
  type BotHandoffTransferResult,
  type HandoffBotSessionResult,
  type SessionHandoffTransferResult,
} from "@/lib/botsApi";
import { conversationRowFromSession, insertCreatedRowIntoCaches } from "@/lib/sessionListCache";
import {
  fetchSessionRepositoryBranches,
  handoffSession,
  launchRunner,
  postEvent,
  type HandoffContextMode,
  type HandoffSessionResult,
} from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";
import { nativeModelLabel } from "@/components/HarnessConfigControls";
import { ForkRunConfig, HostLabel, type ForkRunConfigValue } from "./ForkSessionDialog";
import {
  ConnectHostInstructions,
  normalizeWorkspacePath,
  SANDBOX_REPO_LABEL_KEY,
  sessionsSharingDirectory,
} from "./NewChatDialog";
import { SandboxRepositoryPicker } from "./SandboxRepositoryPicker";
import { resolveWorkspacePath, useResolvedHostHome } from "./WorkspacePicker";
import { WorkspacePathField } from "./WorkspacePathField";
import { WorkspacePickerDialog } from "./WorkspacePickerDialog";

type HandoffField = "host" | "agent" | "directory" | "sandboxRepo";
const HANDOFF_FIELD_IDS: Record<HandoffField, string> = {
  host: "handoff-session-host",
  agent: "handoff-session-agent",
  directory: "handoff-session-directory",
  sandboxRepo: "handoff-session-sandbox-repo-input",
};

function HandoffFieldError({ message }: { message: string | null }) {
  if (message === null) return null;
  return (
    <p role="alert" className="text-sm text-destructive" data-testid="handoff-session-field-error">
      {message}
    </p>
  );
}

function splitWorktreePath(workspace: string): { repo: string; branchDir: string } | null {
  const slash = workspace.lastIndexOf("/");
  if (slash <= 0 || slash === workspace.length - 1) return null;
  const parent = workspace.slice(0, slash);
  if (!parent.endsWith("-worktrees")) return null;
  const repo = parent.slice(0, -"-worktrees".length);
  if (!repo.includes("/") || repo.endsWith("/")) return null;
  return { repo, branchDir: workspace.slice(slash + 1) };
}

function defaultHandoffTitle(sourceTitle: string | null | undefined): string {
  const trimmed = sourceTitle?.trim();
  return trimmed ? `Handoff: ${trimmed}` : "Handoff session title";
}

function sandboxRepositoryHint(count: number): string {
  if (count === 0) return "No repositories selected. The handoff starts in an empty workspace.";
  if (count === 1) {
    return "The agent starts in this repository. Remove it to start with an empty workspace.";
  }
  return "Repositories are cloned side by side. The agent starts in the directory containing them.";
}

export interface HandoffSessionDialogProps {
  sourceSessionId: string;
  sourceTitle?: string | null;
  sourceWorkspace?: string | null;
  sourceHostId?: string | null;
  sourceGitBranch?: string | null;
  initialAgentName?: string | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

export function HandoffSessionDialog({
  sourceSessionId,
  sourceTitle,
  sourceWorkspace,
  sourceHostId,
  sourceGitBranch,
  initialAgentName,
  open,
  onOpenChange,
}: HandoffSessionDialogProps) {
  const description =
    "Starts a fresh session on any agent with either a compact status recap or bounded transcript context. Your original session stays untouched.";

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        data-testid="handoff-session-dialog"
        className="flex max-h-[85vh] flex-col gap-4 sm:max-w-lg"
      >
        <DialogHeader>
          <DialogTitle className="flex items-center gap-1.5">
            <ArrowRightLeftIcon aria-hidden className="size-4 text-muted-foreground" />
            Hand off to agent
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  aria-label="What does handing off do?"
                  data-testid="handoff-session-info"
                  tabIndex={-1}
                  className="cursor-pointer text-muted-foreground transition-colors hover:text-foreground"
                >
                  <InfoIcon className="size-4" />
                </button>
              </TooltipTrigger>
              <TooltipContent>{description}</TooltipContent>
            </Tooltip>
          </DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>
        <HandoffSessionForm
          sourceSessionId={sourceSessionId}
          sourceTitle={sourceTitle}
          sourceWorkspace={sourceWorkspace}
          sourceHostId={sourceHostId}
          sourceGitBranch={sourceGitBranch}
          initialAgentName={initialAgentName}
          visible={open}
          onClose={() => onOpenChange(false)}
        />
      </DialogContent>
    </Dialog>
  );
}

function HandoffSessionForm({
  sourceSessionId,
  sourceTitle,
  sourceWorkspace,
  sourceHostId,
  sourceGitBranch,
  initialAgentName,
  visible,
  onClose,
}: {
  sourceSessionId: string;
  sourceTitle?: string | null;
  sourceWorkspace?: string | null;
  sourceHostId?: string | null;
  sourceGitBranch?: string | null;
  initialAgentName?: string | null;
  visible: boolean;
  onClose: () => void;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const info = useServerInfo();
  const botsEnabled = useBotsEnabled();
  const { data: bots } = useBots({ enabled: botsEnabled && visible });
  const handoffBotMutation = useHandoffBotSession();

  const { data: agents } = useAvailableAgents({ enabled: true });
  const { data: sourceAgent } = useSessionAgent(sourceSessionId);
  const { session: sourceSession } = useSession(sourceSessionId);

  const effectiveSourceTitle = sourceTitle ?? sourceSession?.title ?? null;
  const effectiveSourceWorkspace = sourceWorkspace ?? sourceSession?.workspace ?? null;
  const effectiveSourceHostId = sourceHostId ?? sourceSession?.hostId ?? null;
  const effectiveSourceGitBranch = sourceGitBranch ?? sourceSession?.gitBranch ?? null;
  const isCodingSource = Boolean(effectiveSourceWorkspace);

  const [targetKind, setTargetKind] = useState<"session" | "bot">("session");
  const [pickedBotId, setPickedBotId] = useState<string>("");
  const [botTask, setBotTask] = useState<string>("");
  const [pickedAgentId, setPickedAgentId] = useState<string>("");
  const [mode, setMode] = useState<HandoffContextMode>("status");
  const [title, setTitle] = useState("");
  const [onDemandMode, setOnDemandMode] = useState<OnDemandExecutionMode>(() =>
    readOnDemandExecutionMode(),
  );
  const [sendImmediately, setSendImmediately] = useState(true);
  const [runConfig, setRunConfig] = useState<ForkRunConfigValue>({});
  const [runConfigModelPending, setRunConfigModelPending] = useState(false);

  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [handoffTransferResult, setHandoffTransferResult] =
    useState<HandoffBotSessionResult | null>(null);
  const [sessionTransferResult, setSessionTransferResult] = useState<HandoffSessionResult | null>(
    null,
  );

  useEffect(() => {
    if (!visible) {
      setHandoffTransferResult(null);
      setSessionTransferResult(null);
    }
  }, [visible]);
  const [showErrors, setShowErrors] = useState(false);
  const [focusField, setFocusField] = useState<HandoffField | null>(null);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const isComposingRef = useRef(false);

  const [selectedHostId, setSelectedHostId] = useState<string | null>(null);
  const [workspace, setWorkspace] = useState("");
  const [branchName, setBranchName] = useState("");
  const [browsing, setBrowsing] = useState(false);
  const [sandboxSelected, setSandboxSelected] = useState(false);
  const [sandboxProvider, setSandboxProvider] = useState<string | null>(null);
  const [sandboxRepos, setSandboxRepos] = useState<LastSandboxRepo[]>([]);
  const [sandboxBranchNotes, setSandboxBranchNotes] = useState<Record<string, string>>({});
  const [sandboxBranchesChecked, setSandboxBranchesChecked] = useState(false);
  const [pendingRepoUrl, setPendingRepoUrl] = useState("");
  const [showConnect, setShowConnect] = useState(false);
  const dirSeededRef = useRef(false);
  const sandboxRepoSeededRef = useRef(false);
  const editedSandboxReposRef = useRef(new Set<string>());

  useEffect(() => {
    for (const agent of agents ?? []) {
      void prefetchAvailableAgentDetails(agent, queryClient);
    }
  }, [agents, queryClient]);

  // Show ALL selectable agents (Codex, Claude Code, Antigravity, Pi, custom, etc.)
  // without filtering by forkTargetCarriesHistory.
  const selectableAgents = useMemo(() => selectableSessionAgents(agents ?? []), [agents]);
  const { builtins: builtinAgents, customs: customAgents } = useMemo(
    () => partitionAgentsByKind(selectableAgents),
    [selectableAgents],
  );

  const sourceAgentName = sourceAgent?.name ?? sourceSession?.agentName ?? null;
  const sourceAgentBaseName = sourceAgentName ? agentRootName(sourceAgentName) : null;
  const sourceHarness =
    sourceSession?.harness ??
    sourceAgent?.harness ??
    nativeCodingAgentForSession(sourceSession)?.harness ??
    null;

  const currentAgentId = useMemo(() => {
    const direct = selectableAgents.find(
      (a) =>
        (sourceAgent?.id && a.id === sourceAgent.id) ||
        (sourceSession?.agentId && a.id === sourceSession.agentId) ||
        (sourceAgentName && a.name === sourceAgentName) ||
        (sourceAgentBaseName && a.name === sourceAgentBaseName),
    );
    if (direct) return direct.id;
    if (sourceHarness) {
      const byHarness = selectableAgents.find((a) => a.harness === sourceHarness);
      if (byHarness) return byHarness.id;
    }
    return null;
  }, [
    selectableAgents,
    sourceAgent?.id,
    sourceSession?.agentId,
    sourceAgentName,
    sourceAgentBaseName,
    sourceHarness,
  ]);

  const initialAgentId = useMemo(() => {
    if (!initialAgentName) return null;
    const match = selectableAgents.find(
      (a) => a.name === initialAgentName || a.id === initialAgentName,
    );
    return match?.id ?? null;
  }, [initialAgentName, selectableAgents]);

  const selectedAgentId =
    pickedAgentId ||
    initialAgentId ||
    currentAgentId ||
    selectableAgents[0]?.id ||
    sourceAgent?.id ||
    sourceSession?.agentId ||
    "";

  const targetAgent = useMemo<AvailableAgent | null>(() => {
    const match = selectableAgents.find((a) => a.id === selectedAgentId);
    if (match) return match;
    if (sourceAgent && selectedAgentId === sourceAgent.id) {
      return {
        id: sourceAgent.id,
        name: sourceAgent.name,
        display_name: sourceAgent.name,
        harness: sourceAgent.harness ?? null,
        description: null,
        skills: [],
      };
    }
    return null;
  }, [selectableAgents, selectedAgentId, sourceAgent]);

  const targetNativeHarness = useMemo(
    () => nativeCodingAgentForAvailableAgent(targetAgent)?.harness ?? null,
    [targetAgent],
  );
  const targetHarness = useMemo(
    () => targetNativeHarness ?? targetAgent?.harness ?? null,
    [targetNativeHarness, targetAgent?.harness],
  );

  const sourceFamily = harnessFamily(sourceHarness);
  const targetFamily = harnessFamily(targetHarness);
  const sameAgentAsSource = currentAgentId !== null && selectedAgentId === currentAgentId;
  const sameFamilyAsSource =
    sameAgentAsSource || (sourceFamily !== null && sourceFamily === targetFamily);

  const onDemandEligibility = useMemo(
    () =>
      getOnDemandExecutionEligibility({
        harness: targetHarness,
        agentName: targetAgent?.name,
      }),
    [targetHarness, targetAgent?.name],
  );

  const reusableSourceHostId =
    info !== "loading" && info.sibling_sessions ? effectiveSourceHostId : undefined;
  const { data: hosts } = useHosts({
    enabled: isCodingSource,
    sourceHostId: reusableSourceHostId,
  });
  const allHosts = hosts ?? [];
  const onlineHosts = useMemo(() => (hosts ?? []).filter((h) => h.status === "online"), [hosts]);
  const offlineHosts = useMemo(() => (hosts ?? []).filter((h) => h.status === "offline"), [hosts]);
  const sourceHostOnline = onlineHosts.some((h) => h.host_id === effectiveSourceHostId);
  const { data: hostsWithSandboxes, isLoading: sourceHostLoading } = useHosts({
    includeSandbox: true,
    enabled: isCodingSource && Boolean(effectiveSourceHostId),
  });
  const sourceSandboxProvider =
    hostsWithSandboxes?.find((h) => h.host_id === effectiveSourceHostId)?.sandbox_provider ?? null;
  const serverUrl = getCliServerUrl();

  const managedSandboxesEnabled = info !== "loading" && info.managed_sandboxes_enabled;
  const sandboxProviderRows = useMemo(
    () => (info !== "loading" ? sandboxProviderOptions(info) : []),
    [info],
  );
  const sourceProviderRow = useMemo((): string | null | undefined => {
    if (sourceSandboxProvider === null || info === "loading") return undefined;
    if (sandboxProviderRows.includes(sourceSandboxProvider)) return sourceSandboxProvider;
    const defaultRowIsSource =
      sandboxProviderRows.length === 1 &&
      sandboxProviderRows[0] === null &&
      info.sandbox_provider === sourceSandboxProvider;
    return defaultRowIsSource ? null : undefined;
  }, [info, sandboxProviderRows, sourceSandboxProvider]);

  const { recent, addRecent } = useRecentWorkspaces(selectedHostId);

  const onSourceHost =
    isCodingSource &&
    !sandboxSelected &&
    selectedHostId !== null &&
    selectedHostId === effectiveSourceHostId;
  const onDifferentHost =
    isCodingSource &&
    !sandboxSelected &&
    selectedHostId !== null &&
    selectedHostId !== effectiveSourceHostId;

  const sourceWorkspaceNorm = effectiveSourceWorkspace
    ? normalizeWorkspacePath(effectiveSourceWorkspace)
    : null;
  const sourceWorktree =
    sourceWorkspaceNorm !== null ? splitWorktreePath(sourceWorkspaceNorm) : null;
  const sourceRepo = sourceWorktree?.repo ?? null;
  const sourceBranch = effectiveSourceGitBranch ?? sourceWorktree?.branchDir ?? null;

  useEffect(() => {
    if (!isCodingSource || sandboxSelected || selectedHostId !== null) return;
    if (effectiveSourceHostId && sourceHostLoading) return;
    if (sourceSandboxProvider !== null && info === "loading") return;
    if (managedSandboxesEnabled && sourceProviderRow !== undefined) {
      setSandboxSelected(true);
      setSandboxProvider(sourceProviderRow);
    } else if (effectiveSourceHostId && sourceHostOnline) {
      setSelectedHostId(effectiveSourceHostId);
    } else if (onlineHosts.length > 0) {
      setSelectedHostId(onlineHosts[0].host_id);
    } else if (managedSandboxesEnabled && sandboxProviderRows.length > 0) {
      setSandboxSelected(true);
      setSandboxProvider(sandboxProviderRows[0]);
    }
  }, [
    isCodingSource,
    sandboxSelected,
    selectedHostId,
    effectiveSourceHostId,
    sourceHostOnline,
    sourceHostLoading,
    sourceSandboxProvider,
    info,
    sourceProviderRow,
    onlineHosts,
    managedSandboxesEnabled,
    sandboxProviderRows,
  ]);

  useEffect(() => {
    if (!onSourceHost || dirSeededRef.current || !effectiveSourceWorkspace) return;
    dirSeededRef.current = true;
    if (sourceRepo !== null && sourceBranch !== null) {
      setWorkspace(sourceRepo);
      setBranchName(sourceBranch);
    } else {
      setWorkspace(effectiveSourceWorkspace);
    }
  }, [onSourceHost, effectiveSourceWorkspace, sourceRepo, sourceBranch]);

  const sourceSandboxRepo = sourceSession?.labels?.[SANDBOX_REPO_LABEL_KEY] ?? null;
  const originalSandboxWorkspaces = useMemo(
    () => (sourceSandboxRepo ?? "").split(/\s+/).filter(Boolean),
    [sourceSandboxRepo],
  );
  const originalSandboxRepos = useMemo(
    () => originalSandboxWorkspaces.map(splitSandboxWorkspace),
    [originalSandboxWorkspaces],
  );
  const sandboxWorkspacesSupported = info !== "loading" && info.session_fork_workspaces === true;
  const canDiscoverSandboxBranches =
    originalSandboxRepos.length > 0 &&
    (sandboxWorkspacesSupported || originalSandboxRepos.length === 1);
  const sandboxBranchesPending =
    sandboxSelected && canDiscoverSandboxBranches && !sandboxBranchesChecked;

  useEffect(() => {
    if (!sandboxSelected || sandboxRepoSeededRef.current || sourceSandboxRepo === null) return;
    sandboxRepoSeededRef.current = true;
    setSandboxRepos(originalSandboxRepos);
  }, [sandboxSelected, sourceSandboxRepo, originalSandboxRepos]);

  useEffect(() => {
    if (
      !visible ||
      !sandboxSelected ||
      submitting ||
      !canDiscoverSandboxBranches ||
      sandboxBranchesChecked
    ) {
      return;
    }
    const controller = new AbortController();
    const timeout = setTimeout(() => {
      controller.abort();
      setSandboxBranchesChecked(true);
    }, 8_000);
    void fetchSessionRepositoryBranches(sourceSessionId, controller.signal)
      .then(({ repositories }) => {
        if (controller.signal.aborted) return;
        const ambiguousUrls = new Set<string>();
        for (const entries of [originalSandboxRepos, repositories]) {
          const seen = new Set<string>();
          for (const repo of entries) {
            if (seen.has(repo.url)) ambiguousUrls.add(repo.url);
            seen.add(repo.url);
          }
        }
        const currentBranches = new Map(
          repositories
            .filter((repo) => !ambiguousUrls.has(repo.url))
            .map((repo) => [repo.url, repo]),
        );
        setSandboxRepos((current) =>
          current.map((repo) => {
            const live = currentBranches.get(repo.url);
            return !editedSandboxReposRef.current.has(repo.url) &&
              live?.pushed &&
              live.branch &&
              isValidSandboxBranch(live.branch) &&
              isValidSandboxWorkspaceLength(repo.url, live.branch)
              ? { ...repo, branch: live.branch }
              : repo;
          }),
        );
        setSandboxBranchNotes(
          Object.fromEntries(
            originalSandboxRepos.flatMap((repo) => {
              const live = currentBranches.get(repo.url);
              if (
                editedSandboxReposRef.current.has(repo.url) ||
                live?.pushed !== false ||
                !live.branch
              ) {
                return [];
              }
              return [
                [
                  repo.url,
                  `“${live.branch}” isn’t pushed. Using ${repo.branch || "the default branch"}.`,
                ],
              ];
            }),
          ),
        );
      })
      .catch(() => {})
      .finally(() => {
        clearTimeout(timeout);
        if (!controller.signal.aborted) setSandboxBranchesChecked(true);
      });
    return () => {
      controller.abort();
      clearTimeout(timeout);
    };
  }, [
    visible,
    sandboxSelected,
    submitting,
    canDiscoverSandboxBranches,
    originalSandboxRepos,
    sourceSessionId,
    sandboxBranchesChecked,
  ]);

  const resolvedHome = useResolvedHostHome(selectedHostId);
  const resolvedWorkspace = resolveWorkspacePath(workspace, resolvedHome);
  const workspaceTrimmed = resolvedWorkspace ?? normalizeWorkspacePath(workspace) ?? "";
  const workspaceValid = resolvedWorkspace !== null;
  const usingSourceWorktree =
    onSourceHost &&
    sourceRepo !== null &&
    sourceBranch !== null &&
    workspaceTrimmed === sourceRepo &&
    branchName.trim() === sourceBranch;
  const effectiveWorkspace = usingSourceWorktree ? (sourceWorkspaceNorm ?? "") : workspaceTrimmed;

  const selectedHostOnline =
    selectedHostId !== null && onlineHosts.some((h) => h.host_id === selectedHostId);
  const handoffEffectiveProvider =
    sandboxProvider ?? (info !== "loading" ? info.sandbox_provider : null);
  const destinationBindsInference =
    info !== "loading" &&
    handoffEffectiveProvider !== null &&
    info.sandbox_provider_capabilities?.[handoffEffectiveProvider]?.inference_models === true;
  const newSandbox = useNewSandboxModelCatalog(
    handoffEffectiveProvider,
    targetNativeHarness,
    selectedAgentId || null,
    getCurrentUserId(),
    sandboxSelected && !destinationBindsInference,
  );
  const sandboxUnsupportedReason = newSandbox.unsupported
    ? (newSandbox.preview.data?.error ??
      noReachableModelsMessage(targetAgent?.display_name ?? undefined))
    : null;
  const sandboxModelCatalog = useMemo(() => {
    if (!sandboxSelected) return undefined;
    return {
      options: newSandboxModelOptions(
        targetNativeHarness,
        newSandbox.catalog,
        newSandbox.pending || newSandbox.unsupported || newSandbox.boundCatalogError !== null,
      ),
      loading: newSandbox.pending,
      emptyReason:
        sandboxUnsupportedReason ?? newSandbox.boundCatalogError ?? newSandbox.defaultCatalogError,
    };
  }, [
    sandboxSelected,
    targetNativeHarness,
    newSandbox.catalog,
    newSandbox.pending,
    newSandbox.unsupported,
    newSandbox.boundCatalogError,
    newSandbox.defaultCatalogError,
    sandboxUnsupportedReason,
  ]);
  const modelCatalogSource = sandboxSelected
    ? `sandbox:${handoffEffectiveProvider ?? ""}`
    : (selectedHostId ?? "");

  const handoffProviderMultiRepo =
    info !== "loading" &&
    handoffEffectiveProvider !== null &&
    info.sandbox_provider_capabilities?.[handoffEffectiveProvider]?.multi_repo === true;
  const maxSandboxRepos = handoffProviderMultiRepo ? MAX_SANDBOX_REPOS : 1;
  const sandboxWorkspaces = composeSandboxWorkspaces(sandboxRepos);
  const originalSandboxReposUnchanged =
    sandboxWorkspaces.length === originalSandboxWorkspaces.length &&
    sandboxWorkspaces.every((entry, index) => entry === originalSandboxWorkspaces[index]);
  const unsupportedMultiRepoEdit =
    !sandboxWorkspacesSupported && sandboxWorkspaces.length > 1 && !originalSandboxReposUnchanged;
  const multiRepoUpgradeHint =
    "Upgrade the server to change multiple repositories. You can keep the original repositories or select at most one.";
  const sandboxWorkspaceFields = (() => {
    if (sandboxWorkspacesSupported) return { workspaces: sandboxWorkspaces };
    if (sandboxWorkspaces.length <= 1) return { workspace: sandboxWorkspaces[0] ?? null };
    return {};
  })();

  const submitBlocker = ((): { field: HandoffField; message: string } | null => {
    if (!selectedAgentId) {
      return { field: "agent", message: "Pick a target agent to hand off to." };
    }
    if (sandboxSelected) {
      if (sandboxUnsupportedReason !== null) {
        return { field: "agent", message: sandboxUnsupportedReason };
      }
      if (sandboxRepos.length > maxSandboxRepos) {
        return {
          field: "sandboxRepo",
          message: `This provider clones at most ${maxSandboxRepos} ${maxSandboxRepos === 1 ? "repository" : "repositories"}. Remove extra repositories or choose another provider.`,
        };
      }
      if (pendingRepoUrl.trim() !== "") {
        return {
          field: "sandboxRepo",
          message: isValidSandboxRepoUrl(pendingRepoUrl)
            ? "Finish or clear the repository URL before handing off."
            : "Enter a repository URL like https://github.com/org/repo.",
        };
      }
      if (sandboxRepos.some((repo) => !isValidSandboxRepoUrl(repo.url))) {
        return {
          field: "sandboxRepo",
          message: "Enter a repository URL like https://github.com/org/repo.",
        };
      }
      if (sandboxRepos.some((repo) => !isValidSandboxWorkspaceLength(repo.url, repo.branch))) {
        return { field: "sandboxRepo", message: SANDBOX_WORKSPACE_LENGTH_MESSAGE };
      }
      if (unsupportedMultiRepoEdit) return { field: "sandboxRepo", message: multiRepoUpgradeHint };
      return sandboxRepos.every((repo) => isValidSandboxBranch(repo.branch))
        ? null
        : {
            field: "sandboxRepo",
            message: "Enter a valid branch name or leave it blank for the default branch.",
          };
    }
    if (!isCodingSource) return null;
    if (!selectedHostOnline) {
      return {
        field: "host",
        message:
          selectedHostId === null
            ? "Pick a host to start the handoff on."
            : "This host is offline.",
      };
    }
    if (!workspaceValid) {
      return {
        field: "directory",
        message:
          workspace.trim() === ""
            ? "Pick a working directory."
            : workspace.trim().startsWith("~") && resolvedHome === null
              ? "Resolving the host's home directory…"
              : "Enter an absolute path, like /home/you/project or ~/project.",
      };
    }
    return null;
  })();

  const submitPending = sandboxBranchesPending || runConfigModelPending;
  const canSubmit = submitBlocker === null && !submitPending;
  const fieldError = (field: HandoffField) =>
    showErrors && submitBlocker?.field === field ? submitBlocker.message : null;

  useEffect(() => {
    if (focusField === null) return;
    const section = document.getElementById("handoff-session-repositories");
    const invalid =
      focusField === "sandboxRepo" && pendingRepoUrl.trim() === ""
        ? section?.querySelector<HTMLElement>('[aria-invalid="true"]')
        : null;
    const input = invalid ?? document.getElementById(HANDOFF_FIELD_IDS[focusField]);
    (input ?? section)?.focus();
    setFocusField(null);
  }, [focusField, pendingRepoUrl]);

  const { data: directorySessions } = useDirectorySessions(
    isCodingSource && !sandboxSelected && Boolean(selectedHostId),
  );
  const conflictCandidates = useMemo(
    () =>
      isCodingSource && !sandboxSelected
        ? (directorySessions ?? []).filter(
            (s) => s.host_id === selectedHostId && s.workspace != null,
          )
        : [],
    [isCodingSource, sandboxSelected, directorySessions, selectedHostId],
  );
  const runnerHealth = useRunnerHealthRegistration(conflictCandidates);
  const conflictingSessions = useMemo(
    () =>
      sessionsSharingDirectory(
        conflictCandidates,
        selectedHostId,
        effectiveWorkspace,
        (id) => runnerHealth.get(id) === true,
      ),
    [conflictCandidates, selectedHostId, effectiveWorkspace, runnerHealth],
  );
  const showConflictHint =
    (branchName.trim() === "" || usingSourceWorktree) && conflictingSessions.length > 0;
  const directoryAtTop = onDifferentHost;
  const hostMismatch =
    effectiveSourceHostId != null &&
    selectedHostId !== null &&
    selectedHostId !== effectiveSourceHostId;
  const showMismatchWarning =
    isCodingSource &&
    !sandboxSelected &&
    ((hostMismatch && workspaceTrimmed !== "") ||
      (sourceWorkspaceNorm !== null &&
        workspaceTrimmed !== "" &&
        workspaceTrimmed !== sourceWorkspaceNorm &&
        (sourceRepo === null || workspaceTrimmed !== sourceRepo)));
  const usingSourceDir = onSourceHost && workspaceTrimmed !== "" && !showMismatchWarning;

  function commitWorkspacePath(path: string): void {
    setWorkspace(path);
    setBrowsing(true);
  }

  function selectHost(hostId: string): void {
    setSandboxSelected(false);
    setSelectedHostId(hostId);
    dirSeededRef.current = false;
    setWorkspace("");
    setBranchName("");
    setBrowsing(false);
  }

  function selectSandbox(provider: string | null): void {
    setSandboxSelected(true);
    setSandboxProvider(provider);
    setWorkspace("");
    setBranchName("");
    setBrowsing(false);
  }

  const sortedBots = useMemo(() => {
    const list = bots ?? [];
    return [...list].sort((a, b) => {
      if (a.is_primary !== b.is_primary) return a.is_primary ? -1 : 1;
      return a.name.localeCompare(b.name);
    });
  }, [bots]);
  const selectedBotId = pickedBotId || sortedBots[0]?.id || "";
  const selectedBot = useMemo(
    () => sortedBots.find((b) => b.id === selectedBotId) ?? null,
    [sortedBots, selectedBotId],
  );
  const isBotTarget = botsEnabled && targetKind === "bot";

  async function handleBotHandoff(): Promise<void> {
    if (submitting) return;
    if (!selectedBot) {
      setError("Pick a bot to hand off to.");
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      const trimmedTask = botTask.trim();
      const trimmedTitle = title.trim();
      const result = await handoffBotMutation.mutateAsync({
        botId: selectedBot.id,
        payload: {
          direction: "session_to_bot",
          source_session_id: sourceSessionId,
          context_mode: mode,
          ...(trimmedTask ? { task: trimmedTask } : {}),
          ...(trimmedTitle ? { title: trimmedTitle } : {}),
          send_immediately: sendImmediately,
        },
      });
      if (result.transfer && result.transfer.status !== "promoted") {
        setHandoffTransferResult(result);
        if (result.transfer.status === "failed") {
          toast.error("Handoff is pending. Context delivery failed.", {
            description: result.transfer.error ?? result.message,
          });
        } else {
          toast.info("Handoff is pending verification.", {
            description: "Check the receiver summary before the target is promoted.",
          });
        }
        return;
      }
      if (result.status === "runner_unavailable" || result.status === "queued") {
        saveBotDraft(result.session_id, result.handoff_prompt);
        if (result.status === "runner_unavailable") {
          toast.error("Handoff saved as a draft.", { description: result.message });
        }
      }
      onClose();
      navigate(`/bots/${encodeURIComponent(selectedBot.slug)}`);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't hand off to the selected bot.");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleHandoff(): Promise<void> {
    if (isBotTarget) {
      await handleBotHandoff();
      return;
    }
    if (submitPending || submitting) return;
    if (submitBlocker !== null) {
      setShowErrors(true);
      if (submitBlocker.field === "directory" && !directoryAtTop) {
        setShowAdvanced(true);
      }
      setFocusField(submitBlocker.field);
      return;
    }

    setSubmitting(true);
    setError(null);
    try {
      let recreateSourceWorktree = false;
      if (isCodingSource && !sandboxSelected && selectedHostId) {
        const problem = await checkHostDirectory(selectedHostId, effectiveWorkspace);
        if (problem !== null && problem !== undefined) {
          if (
            usingSourceWorktree &&
            (await hostDirectoryMissing(selectedHostId, effectiveWorkspace))
          ) {
            const repoProblem = await checkHostDirectory(selectedHostId, workspaceTrimmed);
            if (repoProblem !== null && repoProblem !== undefined) {
              setError(repoProblem);
              return;
            }
            recreateSourceWorktree = true;
          } else {
            setError(problem);
            return;
          }
        }
      }

      const trimmedTitle = title.trim();
      const sandboxHostId = sandboxSelected ? await managedSandboxHostId(info) : undefined;
      const labels = buildOnDemandExecutionLabels(onDemandMode, onDemandEligibility);

      const result = await handoffSession(sourceSessionId, {
        mode,
        agentId: selectedAgentId,
        ...(trimmedTitle !== "" ? { title: trimmedTitle } : {}),
        hostType: sandboxSelected ? "managed" : "external",
        ...(sandboxSelected && handoffEffectiveProvider !== null
          ? { sandboxProvider: handoffEffectiveProvider }
          : {}),
        ...(sandboxSelected && sandboxHostId ? { hostId: sandboxHostId } : {}),
        ...(sandboxSelected ? sandboxWorkspaceFields : {}),
        ...(runConfig.modelOverride !== undefined
          ? { modelOverride: runConfig.modelOverride }
          : {}),
        ...(runConfig.reasoningEffort !== undefined
          ? { reasoningEffort: runConfig.reasoningEffort }
          : {}),
        ...(runConfig.terminalLaunchArgs !== undefined
          ? { terminalLaunchArgs: runConfig.terminalLaunchArgs }
          : {}),
        labels,
        sendImmediately,
      });

      if (sandboxSelected) {
        const model =
          runConfig.modelOverride && runConfig.modelOverride !== "default"
            ? runConfig.modelOverride
            : null;
        const pickedRow = sandboxModelCatalog?.options.find((row) => row.id === model);
        markSandboxLaunch(result.session.id, {
          model,
          effort:
            runConfig.reasoningEffort && runConfig.reasoningEffort !== "default"
              ? runConfig.reasoningEffort
              : null,
          modelLabel: pickedRow ? nativeModelLabel(pickedRow) : null,
        });
      }

      let finalResult = result;
      let runnerLaunched = false;
      let runnerLaunchFailed = false;
      // The server can wait for a connecting runner only after launch binds its ID.
      try {
        if (isCodingSource && !sandboxSelected && selectedHostId && !result.session.runnerId) {
          const trimmedBranch = branchName.trim();
          addRecent(workspaceTrimmed);
          const launchPath = recreateSourceWorktree ? workspaceTrimmed : effectiveWorkspace;
          const hasWorktreeOptions =
            trimmedBranch !== "" && (!usingSourceWorktree || recreateSourceWorktree);
          if (hasWorktreeOptions) {
            const baseOnSource =
              onSourceHost &&
              (workspaceTrimmed === sourceRepo || workspaceTrimmed === sourceWorkspaceNorm);
            await launchRunner(
              selectedHostId,
              result.session.id,
              launchPath,
              recreateSourceWorktree
                ? { branchName: trimmedBranch, existingBranch: true }
                : {
                    branchName: trimmedBranch,
                    baseBranch: baseOnSource && sourceBranch ? sourceBranch : undefined,
                  },
            );
          } else {
            await launchRunner(selectedHostId, result.session.id, launchPath);
          }
          runnerLaunched = true;
        }
      } catch (err) {
        if (result.transfer) {
          setSessionTransferResult(result);
        } else if (sendImmediately) {
          runnerLaunchFailed = true;
          setSessionDraft(result.session.id, { text: result.handoffPrompt, files: [] });
        }
        toast.error(
          result.transfer
            ? "Could not start the runner for the pending handoff."
            : sendImmediately
              ? "Handoff incomplete. The prompt is saved as a draft."
              : "Couldn't start the runner for the handed-off session.",
          { description: err instanceof Error ? err.message : undefined },
        );
        if (result.transfer) {
          rememberForkSource(result.session.id, sourceSessionId);
          insertCreatedRowIntoCaches(queryClient, conversationRowFromSession(result.session));
          void queryClient.invalidateQueries({ queryKey: ["conversations"] });
          void queryClient.invalidateQueries({ queryKey: ["project-sessions"] });
          return;
        }
      }

      if (result.transfer) {
        const needsRedelivery =
          sendImmediately &&
          !sandboxSelected &&
          (result.transfer.delivery_status === "unavailable" ||
            result.transfer.delivery_status === "failed" ||
            result.transfer.delivery_status === "pending");
        if (needsRedelivery && (runnerLaunched || !result.session.hostId)) {
          try {
            const retried = await retrySessionHandoffTransfer(sourceSessionId, result.transfer.id, {
              idempotency_key: `launch-${result.transfer.id}`,
            });
            finalResult = { ...result, ...retried };
          } catch (retryError) {
            toast.error("Could not deliver the handoff context yet.", {
              description: retryError instanceof Error ? retryError.message : undefined,
            });
          }
        }
        if (finalResult.transfer && finalResult.transfer.status !== "promoted") {
          setSessionTransferResult(finalResult);
          rememberForkSource(finalResult.session.id, sourceSessionId);
          insertCreatedRowIntoCaches(queryClient, conversationRowFromSession(finalResult.session));
          void queryClient.invalidateQueries({ queryKey: ["conversations"] });
          void queryClient.invalidateQueries({ queryKey: ["project-sessions"] });
          if (finalResult.transfer.status === "failed") {
            toast.error("Handoff is pending. Context delivery failed.", {
              description: finalResult.transfer.error ?? finalResult.message ?? undefined,
            });
          } else {
            toast.info("Handoff is pending verification.", {
              description: "Check the receiver summary before using the new session.",
            });
          }
          return;
        }
      } else if (sendImmediately && !sandboxSelected && !runnerLaunchFailed) {
        try {
          const delivery = await postEvent(
            result.session.id,
            {
              type: "message",
              data: { role: "user", content: [{ type: "input_text", text: result.handoffPrompt }] },
            },
            { holdWhenHostOffline: true },
          );
          if (delivery.rejected || delivery.denied) {
            throw new Error(delivery.reason || "The new session could not accept the handoff.");
          }
        } catch (err) {
          setSessionDraft(result.session.id, { text: result.handoffPrompt, files: [] });
          toast.error("Handoff incomplete. The prompt is saved as a draft.", {
            description: err instanceof Error ? err.message : undefined,
          });
        }
      }

      rememberForkSource(finalResult.session.id, sourceSessionId);
      insertCreatedRowIntoCaches(queryClient, conversationRowFromSession(finalResult.session));
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
      void queryClient.invalidateQueries({ queryKey: ["project-sessions"] });

      onClose();
      navigate(`/c/${finalResult.session.id}`);
    } catch (e) {
      const message = e instanceof Error ? e.message : "Couldn't hand off the session. Try again.";
      setError(message);
    } finally {
      setSubmitting(false);
    }
  }

  const namePlaceholder = defaultHandoffTitle(effectiveSourceTitle);

  const directoryField = (
    <div className="flex flex-col gap-2">
      <span className="text-sm font-medium text-muted-foreground">Working directory</span>
      {selectedHostId ? (
        <>
          {hostMismatch && workspaceTrimmed === "" && fieldError("directory") === null && (
            <p
              className="text-sm text-muted-foreground"
              data-testid="handoff-session-pick-dir-hint"
            >
              The original session ran on a different host, so pick a directory on this one.
            </p>
          )}
          <WorkspacePathField
            hostId={selectedHostId}
            value={workspace}
            onChange={setWorkspace}
            onBrowse={() => setBrowsing((v) => !v)}
            onCommit={commitWorkspacePath}
            recent={recent}
            dropdownDisabled={browsing}
            inputId={HANDOFF_FIELD_IDS.directory}
            placeholder="Type a path or browse…"
            invalid={fieldError("directory") !== null}
          />
          <HandoffFieldError message={fieldError("directory")} />
          <WorkspacePickerDialog
            open={browsing}
            onOpenChange={setBrowsing}
            hostId={selectedHostId}
            initialPath={workspaceTrimmed}
            onConfirm={setWorkspace}
          />
          {showMismatchWarning && (
            <p
              className="flex items-start gap-1.5 text-sm text-warning"
              data-testid="handoff-session-mismatch-warning"
            >
              <AlertTriangleIcon className="mt-0.5 size-3.5 shrink-0" />
              <span>
                This directory differs from the original session&apos;s. Earlier file references may
                not apply — the new agent will re-orient from the handoff context.
              </span>
            </p>
          )}
        </>
      ) : (
        <p className="text-sm text-muted-foreground">Select a host to choose a directory.</p>
      )}
    </div>
  );

  const worktreeField = (
    <div className="flex flex-col gap-1">
      <label
        htmlFor="handoff-session-branch"
        className="flex items-center gap-1.5 text-sm font-medium text-muted-foreground"
      >
        <GitBranchIcon className="size-3.5" />
        Git worktree (optional)
      </label>
      <input
        id="handoff-session-branch"
        type="text"
        value={branchName}
        onChange={(e) => setBranchName(e.target.value)}
        placeholder="feature/my-branch"
        data-testid="handoff-session-branch-input"
        className="rounded-md border border-input bg-background px-3 py-2 font-mono text-sm outline-none transition-colors focus-visible:border-ring"
      />
      <p className="text-sm text-muted-foreground">
        {usingSourceWorktree
          ? "The handoff starts in the original session's existing worktree for this branch. Name a different branch to work in an isolated copy."
          : "Creates a git worktree for a new branch in an isolated directory. Leave blank to start in the picked directory."}
      </p>
    </div>
  );

  return (
    <>
      <div className="-mr-4 flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto pr-4 [scrollbar-width:thin] [&::-webkit-scrollbar]:w-2 [&::-webkit-scrollbar-thumb]:rounded-full [&::-webkit-scrollbar-thumb]:bg-border [&::-webkit-scrollbar-track]:bg-transparent">
        {/* Target kind toggle when Bots are enabled */}
        {botsEnabled && (
          <div className="flex flex-col gap-1.5">
            <span className="text-sm font-medium text-muted-foreground">Destination</span>
            <div
              role="group"
              aria-label="Handoff destination"
              data-testid="handoff-target-mode"
              className="grid grid-cols-2 gap-1 rounded-lg border border-border bg-muted/40 p-1"
            >
              <button
                type="button"
                aria-pressed={targetKind === "session"}
                data-testid="handoff-target-session"
                onClick={() => {
                  setTargetKind("session");
                  setError(null);
                }}
                className={cn(
                  "cursor-pointer rounded-md px-3 py-1.5 text-xs font-medium transition-colors",
                  targetKind === "session"
                    ? "bg-card text-foreground shadow-xs"
                    : "text-muted-foreground hover:text-foreground",
                )}
              >
                Agent session
              </button>
              <button
                type="button"
                aria-pressed={targetKind === "bot"}
                data-testid="handoff-target-bot"
                onClick={() => {
                  setTargetKind("bot");
                  setError(null);
                }}
                className={cn(
                  "cursor-pointer rounded-md px-3 py-1.5 text-xs font-medium transition-colors",
                  targetKind === "bot"
                    ? "bg-card text-foreground shadow-xs"
                    : "text-muted-foreground hover:text-foreground",
                )}
              >
                Bot
              </button>
            </div>
          </div>
        )}

        {/* Target bot picker vs Target agent/harness picker */}
        {isBotTarget ? (
          <div className="flex flex-col gap-3">
            <div className="flex flex-col gap-1.5">
              <label
                htmlFor="handoff-session-bot"
                className="text-sm font-medium text-muted-foreground"
              >
                Target bot
              </label>
              <Select value={selectedBotId} onValueChange={setPickedBotId}>
                <SelectTrigger
                  id="handoff-session-bot"
                  data-testid="handoff-session-bot-select"
                  className="w-full text-sm"
                >
                  <SelectValue placeholder="Select a bot">
                    {selectedBot ? (
                      <span className="flex items-center gap-2">
                        <BotAvatar
                          seed={selectedBot.avatar_seed}
                          name={selectedBot.name}
                          status={selectedBot.status}
                          size={18}
                          showHarnessBadge={false}
                          showStatusDot={false}
                        />
                        <span className="truncate">{selectedBot.name}</span>
                        {selectedBot.is_primary && (
                          <span className="rounded bg-muted px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground">
                            Primary
                          </span>
                        )}
                      </span>
                    ) : null}
                  </SelectValue>
                </SelectTrigger>
                <SelectContent position="popper" align="start">
                  {sortedBots.map((bot) => (
                    <SelectItem
                      key={bot.id}
                      value={bot.id}
                      textValue={bot.name}
                      data-testid={`handoff-session-bot-option-${bot.slug}`}
                      className="text-sm"
                    >
                      <span className="flex items-center gap-2">
                        <BotAvatar
                          seed={bot.avatar_seed}
                          name={bot.name}
                          status={bot.status}
                          size={18}
                          showHarnessBadge={false}
                          showStatusDot={false}
                        />
                        <span className="truncate">{bot.name}</span>
                        {bot.title ? (
                          <span className="truncate text-xs text-muted-foreground">
                            · {bot.title}
                          </span>
                        ) : null}
                      </span>
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="flex flex-col gap-1.5">
              <label
                htmlFor="handoff-session-bot-task"
                className="text-sm font-medium text-muted-foreground"
              >
                Note or task (optional)
              </label>
              <textarea
                id="handoff-session-bot-task"
                rows={2}
                value={botTask}
                onChange={(e) => setBotTask(e.target.value)}
                placeholder="What should the bot do with this session context?"
                data-testid="handoff-session-bot-task"
                className="resize-none rounded-md border border-input bg-background px-3 py-2 text-sm outline-none transition-colors focus-visible:border-ring"
              />
            </div>
          </div>
        ) : (
          <div className="flex flex-col gap-1.5">
            <label
              htmlFor={HANDOFF_FIELD_IDS.agent}
              className="text-sm font-medium text-muted-foreground"
            >
              Target agent
            </label>
            <Select value={selectedAgentId} onValueChange={setPickedAgentId}>
              <SelectTrigger
                id={HANDOFF_FIELD_IDS.agent}
                data-testid="handoff-session-agent-select"
                className="w-full text-sm"
              >
                <SelectValue placeholder="Select an agent">
                  {targetAgent ? (
                    <span className="flex items-center gap-2">
                      <span className="truncate">{targetAgent.display_name}</span>
                      {targetAgent.id === currentAgentId && (
                        <span className="rounded bg-muted px-1.5 py-0.5 text-[11px] font-medium text-muted-foreground">
                          Current
                        </span>
                      )}
                    </span>
                  ) : null}
                </SelectValue>
              </SelectTrigger>
              <SelectContent position="popper" align="start">
                {builtinAgents.map((agent) => (
                  <SelectItem
                    key={agent.id}
                    value={agent.id}
                    textValue={agent.display_name}
                    data-testid={`handoff-session-agent-option-${agent.id}`}
                    className="text-sm"
                  >
                    <span className="flex w-full items-center justify-between gap-2">
                      <span className="truncate">{agent.display_name}</span>
                      {agent.id === currentAgentId && (
                        <span className="rounded bg-muted px-1.5 py-0.5 text-[11px] font-medium text-muted-foreground">
                          Current
                        </span>
                      )}
                    </span>
                  </SelectItem>
                ))}
                {builtinAgents.length > 0 && customAgents.length > 0 && <SelectSeparator />}
                {customAgents.map((agent) => (
                  <SelectItem
                    key={agent.id}
                    value={agent.id}
                    textValue={agent.display_name}
                    data-testid={`handoff-session-agent-option-${agent.id}`}
                    className="text-sm"
                  >
                    <span className="flex w-full items-center justify-between gap-2">
                      <span className="truncate">{agent.display_name}</span>
                      {agent.id === currentAgentId && (
                        <span className="rounded bg-muted px-1.5 py-0.5 text-[11px] font-medium text-muted-foreground">
                          Current
                        </span>
                      )}
                    </span>
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <HandoffFieldError message={fieldError("agent")} />
          </div>
        )}

        {/* Context mode radio group */}
        <fieldset className="flex flex-col gap-2">
          <legend className="mb-1.5 text-sm font-medium text-muted-foreground">Context mode</legend>
          <div className="grid gap-2" role="radiogroup" aria-label="Context mode">
            <label
              className={cn(
                "flex cursor-pointer items-start gap-2.5 rounded-lg border px-3 py-2.5 transition-colors",
                mode === "status"
                  ? "border-brand-accent/60 bg-brand-accent/10"
                  : "border-border bg-background hover:bg-muted/40",
              )}
            >
              <input
                type="radio"
                name="handoff-context-mode"
                value="status"
                checked={mode === "status"}
                onChange={() => setMode("status")}
                data-testid="handoff-mode-status"
                className="mt-0.5 size-4 shrink-0 accent-primary"
              />
              <span className="flex min-w-0 flex-col gap-0.5">
                <span className="text-sm font-medium text-foreground">Latest status</span>
                <span className="text-xs leading-relaxed text-muted-foreground">
                  Compact recap of goal, decisions, files/branch, latest status, and next steps.
                </span>
              </span>
            </label>
            <label
              className={cn(
                "flex cursor-pointer items-start gap-2.5 rounded-lg border px-3 py-2.5 transition-colors",
                mode === "transcript"
                  ? "border-brand-accent/60 bg-brand-accent/10"
                  : "border-border bg-background hover:bg-muted/40",
              )}
            >
              <input
                type="radio"
                name="handoff-context-mode"
                value="transcript"
                checked={mode === "transcript"}
                onChange={() => setMode("transcript")}
                data-testid="handoff-mode-transcript"
                className="mt-0.5 size-4 shrink-0 accent-primary"
              />
              <span className="flex min-w-0 flex-col gap-0.5">
                <span className="text-sm font-medium text-foreground">Full transcript context</span>
                <span className="text-xs leading-relaxed text-muted-foreground">
                  Bounded history from Omnigent&apos;s stored transcript. Works even if the source
                  provider is out of quota or errored.
                </span>
              </span>
            </label>
          </div>
        </fieldset>

        {/* On-demand execution picker (Codex/Antigravity cloud offload; Claude Code & Pi stay Local) */}
        {!isBotTarget && (
          <>
            <div className="flex items-center justify-between gap-3 rounded-lg border border-border bg-muted/20 px-3 py-2">
              <div className="flex min-w-0 flex-col">
                <span className="text-sm font-medium text-foreground">Execution</span>
                <span className="text-xs text-muted-foreground">
                  {onDemandEligibility.eligible
                    ? `Run ${onDemandEligibility.providerName} locally or offload to ${onDemandEligibility.cloudLabel}.`
                    : "Claude Code, Pi, and other harnesses run locally."}
                </span>
              </div>
              <OnDemandExecutionPicker
                value={onDemandMode}
                onChange={setOnDemandMode}
                eligibility={onDemandEligibility}
                testIdPrefix="handoff-session"
              />
            </div>

            {/* Host & sandbox selector for coding sources */}
            {isCodingSource && (
              <div className="flex flex-col gap-2">
                <span className="text-sm font-medium text-muted-foreground">Host</span>
                {hosts === undefined ? (
                  <p
                    className="text-sm text-muted-foreground"
                    data-testid="handoff-session-no-hosts"
                  >
                    Loading hosts…
                  </p>
                ) : onlineHosts.length === 0 && !managedSandboxesEnabled ? (
                  <ConnectHostInstructions
                    serverUrl={serverUrl}
                    label={
                      allHosts.length === 0
                        ? "No hosts connected yet. Connect one from your terminal:"
                        : "No hosts online. Reconnect from your terminal to start the handoff:"
                    }
                    onSshConnected={selectHost}
                  />
                ) : (
                  <>
                    <Select
                      value={
                        sandboxSelected
                          ? sandboxHostChoice(sandboxProvider)
                          : (selectedHostId ?? "")
                      }
                      onValueChange={(v) => {
                        const provider = sandboxHostChoiceProvider(v);
                        if (provider !== undefined) {
                          selectSandbox(provider);
                          return;
                        }
                        selectHost(v);
                      }}
                    >
                      <SelectTrigger
                        id={HANDOFF_FIELD_IDS.host}
                        className="w-full text-sm"
                        data-testid="handoff-session-host-select"
                        aria-invalid={fieldError("host") !== null || undefined}
                      >
                        <SelectValue
                          placeholder={
                            managedSandboxesEnabled ? "Select a host or sandbox" : "Select a host"
                          }
                        />
                      </SelectTrigger>
                      <SelectContent>
                        {managedSandboxesEnabled &&
                          sandboxProviderRows.map((provider, index) => (
                            <SelectItem
                              key={provider ?? "default"}
                              value={sandboxHostChoice(provider)}
                              data-testid={
                                index === 0
                                  ? "handoff-session-sandbox-option"
                                  : `handoff-session-sandbox-option-${provider}`
                              }
                            >
                              <span className="flex items-center gap-2">
                                <MonitorCloudIcon className="size-4 text-muted-foreground" />
                                <span className="text-sm">{sandboxOptionLabel(provider)}</span>
                              </span>
                            </SelectItem>
                          ))}
                        {managedSandboxesEnabled && allHosts.length > 0 && <SelectSeparator />}
                        {onlineHosts.map((h) => (
                          <SelectItem
                            key={h.host_id}
                            value={h.host_id}
                            data-testid={`handoff-session-host-option-${h.host_id}`}
                          >
                            <HostLabel host={h} />
                          </SelectItem>
                        ))}
                        {offlineHosts.map((h) => (
                          <SelectItem
                            key={h.host_id}
                            value={h.host_id}
                            disabled
                            data-testid={`handoff-session-host-option-${h.host_id}`}
                          >
                            <HostLabel host={h} />
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                    <button
                      type="button"
                      onClick={() => setShowConnect((v) => !v)}
                      className="flex cursor-pointer items-center gap-1 self-start text-sm text-muted-foreground transition hover:text-foreground"
                      data-testid="handoff-session-connect-host-toggle"
                    >
                      {showConnect ? (
                        <ChevronUpIcon className="size-3.5" />
                      ) : (
                        <ChevronDownIcon className="size-3.5" />
                      )}
                      {onlineHosts.length === 0
                        ? "Connect a host from your terminal"
                        : "Connect another host from your terminal"}
                    </button>
                    {showConnect && (
                      <ConnectHostInstructions
                        serverUrl={serverUrl}
                        onSshConnected={(hostId) => {
                          setShowConnect(false);
                          selectHost(hostId);
                        }}
                      />
                    )}
                  </>
                )}
                <HandoffFieldError message={fieldError("host")} />
              </div>
            )}

            {directoryAtTop && directoryField}

            {targetAgent !== null && targetNativeHarness !== null && (
              <ForkRunConfig
                key={selectedAgentId}
                targetHarness={targetNativeHarness}
                targetAgent={{ name: targetAgent.name, harness: targetAgent.harness ?? null }}
                sourceSession={sourceSession}
                sameFamilyAsSource={sameFamilyAsSource}
                sameAgentAsSource={sameAgentAsSource}
                selectedHostId={isCodingSource ? selectedHostId : effectiveSourceHostId}
                modelCatalog={sandboxModelCatalog}
                modelCatalogKey={modelCatalogSource}
                onChange={setRunConfig}
                onModelPendingChange={setRunConfigModelPending}
              />
            )}

            {sandboxSelected && (
              <section
                id="handoff-session-repositories"
                aria-labelledby="handoff-session-repositories-label"
                tabIndex={-1}
                className="flex flex-col gap-3 rounded-lg border border-border p-3 outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                <div className="flex items-center justify-between gap-2">
                  <h3 id="handoff-session-repositories-label" className="text-sm font-medium">
                    {maxSandboxRepos > 1 ? "Repositories" : "Repository"}
                  </h3>
                  <span className="text-xs text-muted-foreground">
                    {sandboxBranchesPending
                      ? "Checking current branches…"
                      : `${sandboxRepos.length} selected`}
                  </span>
                </div>
                <SandboxRepositoryPicker
                  selections={sandboxRepos}
                  onChange={(repos, editedBranchUrl) => {
                    sandboxRepoSeededRef.current = true;
                    if (editedBranchUrl) editedSandboxReposRef.current.add(editedBranchUrl);
                    for (const repo of [...sandboxRepos, ...repos]) {
                      if (
                        !sandboxRepos.some((previous) => previous.url === repo.url) ||
                        !repos.some((next) => next.url === repo.url)
                      ) {
                        editedSandboxReposRef.current.add(repo.url);
                      }
                    }
                    setSandboxBranchNotes((notes) =>
                      Object.fromEntries(
                        Object.entries(notes).filter(
                          ([url]) => !editedSandboxReposRef.current.has(url),
                        ),
                      ),
                    );
                    setSandboxRepos(repos);
                  }}
                  branchNotes={sandboxBranchNotes}
                  maxRepos={maxSandboxRepos}
                  enabled={visible}
                  testIdPrefix="handoff-session-sandbox-repo"
                  pendingUrl={pendingRepoUrl}
                  onPendingUrlChange={setPendingRepoUrl}
                />
                <p className="text-xs text-muted-foreground">
                  {sandboxRepositoryHint(sandboxRepos.length)}
                </p>
                <HandoffFieldError
                  message={
                    fieldError("sandboxRepo") ??
                    (unsupportedMultiRepoEdit ? multiRepoUpgradeHint : null)
                  }
                />
              </section>
            )}
          </>
        )}

        {/* Optional title input */}
        <div className="flex flex-col gap-1.5">
          <label
            htmlFor="handoff-session-title"
            className="text-sm font-medium text-muted-foreground"
          >
            Title (optional)
          </label>
          <input
            id="handoff-session-title"
            data-testid="handoff-session-title-input"
            type="text"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            onCompositionStart={() => {
              isComposingRef.current = true;
            }}
            onCompositionEnd={() => {
              isComposingRef.current = false;
            }}
            onKeyDown={(e) => {
              if (isImeCompositionKeyEvent(e, isComposingRef.current)) return;
              if (e.key === "Enter" && !submitting) void handleHandoff();
            }}
            placeholder={namePlaceholder}
            className="rounded-md border border-input bg-background px-3 py-2 font-mono text-sm outline-none transition-colors focus-visible:border-ring"
          />
        </div>

        <label className="flex cursor-pointer items-center gap-2 text-sm text-muted-foreground">
          <input
            type="checkbox"
            checked={sendImmediately}
            onChange={(e) => setSendImmediately(e.target.checked)}
            data-testid="handoff-session-send-immediately"
            className="size-4 shrink-0 accent-primary"
          />
          <span>Send handoff prompt to the new agent immediately</span>
        </label>

        {!isBotTarget && usingSourceDir && (
          <p className="text-sm text-muted-foreground" data-testid="handoff-session-reuse-dir-hint">
            Reuses the original session&apos;s{" "}
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  className="cursor-pointer underline decoration-dotted underline-offset-2"
                >
                  working directory
                </button>
              </TooltipTrigger>
              <TooltipContent className="font-mono break-all">{effectiveWorkspace}</TooltipContent>
            </Tooltip>
            . Open Advanced settings to change it.
          </p>
        )}

        {!isBotTarget && showConflictHint && (
          <p
            className="flex items-start gap-1.5 text-sm text-warning"
            data-testid="handoff-session-conflict-hint"
          >
            <AlertTriangleIcon className="mt-0.5 size-3.5 shrink-0" />
            <span>
              {conflictingSessions.length === 1
                ? "1 other agent is"
                : `${conflictingSessions.length} other agents are`}{" "}
              working in this directory, so writes may conflict. Name a git branch under Advanced
              settings to work in an isolated copy.
            </span>
          </p>
        )}

        {!isBotTarget && isCodingSource && !sandboxSelected && (
          <div className="flex flex-col gap-4">
            <button
              type="button"
              onClick={() => setShowAdvanced((v) => !v)}
              className="flex cursor-pointer select-text items-center gap-1 self-start text-sm font-medium text-foreground transition hover:text-foreground"
              data-testid="handoff-session-advanced-toggle"
              aria-expanded={showAdvanced}
              aria-controls="handoff-session-advanced-content"
            >
              {showAdvanced ? (
                <ChevronUpIcon className="size-3.5" />
              ) : (
                <ChevronDownIcon className="size-3.5" />
              )}
              Advanced settings
            </button>

            {showAdvanced && (
              <div
                id="handoff-session-advanced-content"
                className="flex flex-col gap-4"
                data-testid="handoff-session-advanced-content"
              >
                {!directoryAtTop && directoryField}
                {worktreeField}
              </div>
            )}
          </div>
        )}
      </div>

      {handoffTransferResult?.transfer && selectedBot && (
        <BotHandoffTransferPanel
          botId={selectedBot.id}
          transfer={handoffTransferResult.transfer}
          testIdPrefix="handoff-session"
          onBeforeRetry={async () => {
            const target = handoffTransferResult.session;
            if (target?.host_id && !target.runner_id && target.workspace) {
              await launchBotRunner(handoffTransferResult.session_id, {
                host_id: target.host_id,
                runner_id: target.runner_id,
                workspace: target.workspace,
              });
            }
          }}
          onClose={() => {
            setHandoffTransferResult(null);
            onClose();
            navigate(`/bots/${encodeURIComponent(selectedBot.slug)}`);
          }}
          onResult={(updated: BotHandoffTransferPanelResult) => {
            if (!("bot" in updated)) return;
            const botUpdated = updated as BotHandoffTransferResult;
            setHandoffTransferResult((previous) => {
              if (!previous) return previous;
              return {
                ...previous,
                ...botUpdated,
                bot: botUpdated.bot ?? previous.bot,
                session: botUpdated.session ?? previous.session,
                session_id: botUpdated.session_id ?? previous.session_id,
                handoff_prompt: botUpdated.handoff_prompt ?? previous.handoff_prompt,
                exchange: botUpdated.exchange ?? previous.exchange,
                transfer: botUpdated.transfer,
                transfer_id: botUpdated.transfer_id,
                transfer_status: botUpdated.transfer_status,
              };
            });
            if (botUpdated.transfer_status === "promoted") {
              toast.success("Handoff verified and promoted.");
            } else if (botUpdated.transfer_status === "returned") {
              toast.info("Returned to the original source session.");
            }
          }}
        />
      )}

      {sessionTransferResult?.transfer && (
        <BotHandoffTransferPanel
          botId=""
          sourceSessionId={sourceSessionId}
          transfer={sessionTransferResult.transfer}
          testIdPrefix="handoff-session-transfer"
          onClose={() => {
            const wasPromoted = sessionTransferResult.transfer?.status === "promoted";
            setSessionTransferResult(null);
            onClose();
            if (wasPromoted) navigate(`/c/${sessionTransferResult.session.id}`);
          }}
          onResult={(updated: BotHandoffTransferPanelResult) => {
            if (!("source_session_id" in updated)) return;
            const sessionUpdated = updated as SessionHandoffTransferResult;
            setSessionTransferResult((previous) => {
              if (!previous) return previous;
              return {
                ...previous,
                ...sessionUpdated,
                handoffPrompt: sessionUpdated.handoff_prompt ?? previous.handoffPrompt,
                transfer: sessionUpdated.transfer,
                transfer_id: sessionUpdated.transfer_id,
                transfer_status: sessionUpdated.transfer_status,
              };
            });
            if (sessionUpdated.transfer_status === "promoted") {
              toast.success("Handoff verified and promoted.");
            } else if (sessionUpdated.transfer_status === "returned") {
              toast.info("Returned to the original source session.");
            }
          }}
        />
      )}

      {error !== null && (
        <p role="alert" data-testid="handoff-session-error" className="text-sm text-destructive">
          {error}
        </p>
      )}

      <DialogFooter>
        <Button variant="ghost" onClick={onClose} disabled={submitting}>
          Cancel
        </Button>
        <Button
          data-testid="handoff-session-submit"
          onClick={() => void handleHandoff()}
          loading={submitting}
          disabled={isBotTarget ? !selectedBot : submitPending}
          aria-disabled={isBotTarget ? !selectedBot || undefined : !canSubmit || undefined}
          className="aria-disabled:opacity-50"
        >
          {isBotTarget ? "Send to bot" : "Hand off"}
        </Button>
      </DialogFooter>
    </>
  );
}
