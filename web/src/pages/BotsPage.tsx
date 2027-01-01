import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowRightLeftIcon,
  ChevronDownIcon,
  Loader2Icon,
  LockIcon,
  MessageSquarePlusIcon,
  PanelRightCloseIcon,
  PanelRightOpenIcon,
  PlusIcon,
  PlugIcon,
  SendIcon,
  SendToBackIcon,
  ServerCrashIcon,
  SparklesIcon,
  UnlockIcon,
} from "lucide-react";
import { toast } from "sonner";
import { BotActivityStrip } from "@/components/bots/BotActivityStrip";
import { BotAvatar, BOT_STATUS_VISUALS } from "@/components/bots/BotAvatar";
import { BotConnections } from "@/components/bots/BotConnections";
import { BotInspectorPanel } from "@/components/bots/BotInspectorPanel";
import { BotMessageDialog } from "@/components/bots/BotMessageDialog";
import { BotRuntimeSwitchDialog } from "@/components/bots/BotRuntimeSwitchDialog";
import { CreateBotDialog } from "@/components/bots/CreateBotDialog";
import { FullSessionChat } from "@/components/chat/FullSessionChat";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { SessionHarnessPicker } from "@/components/composer/SessionHarnessPicker";
import { useSessionPickerInputs } from "@/components/composer/sessionPickerInputs";
import { useSessionHarnessPickerProps } from "@/components/composer/useSessionHarnessPickerProps";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useCanEdit } from "@/hooks/usePermissions";
import { useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { useSession } from "@/hooks/useSession";
import {
  useBot,
  useBotTemplates,
  useBots,
  useEnsureBotSession,
  useSetBotSessionNoMemory,
} from "@/hooks/useBots";
import { useHosts } from "@/hooks/useHosts";
import { SuppressBrowserView } from "@/hooks/useSuppressBrowserView";
import type { BotDetail, BotSummary } from "@/lib/botsApi";
import { useDocumentTitle } from "@/lib/documentTitle";
import { isNativeWrapper } from "@/lib/nativeCodingAgents";
import { useNavigate, useParams } from "@/lib/routing";
import { readOnlyReasonForSessionLabels } from "@/lib/sessionCapabilities";
import { deliverBotInput } from "@/lib/botDelivery";
import type { Session } from "@/lib/types";
import { cn } from "@/lib/utils";

const JARVIS_STARTER_PROMPTS = [
  "Give me a status pulse across my active projects and stuck sessions.",
  "Create a Code Reviewer specialist bot configured for thorough diff audits.",
  "Coordinate a research brief on our recent work and summarize next steps.",
];

const DEFAULT_STARTER_PROMPTS = [
  "Help me plan the next milestone and break it into clear tasks.",
  "Summarize what needs attention right now across my linked projects.",
  "Walk me through your recommended approach for this problem.",
];

function BotSessionHarnessPicker({
  sessionId,
  session,
  canEdit,
  runnerOnline,
}: {
  sessionId: string;
  session: Session;
  canEdit: boolean;
  runnerOnline: boolean | undefined;
}) {
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const inputs = useSessionPickerInputs(sessionId, session);
  const wrapper = session.labels?.["omnigent.wrapper"] ?? null;
  const picker = useSessionHarnessPickerProps({
    sessionId,
    hostId: session.hostId,
    inputs,
    agentName: session.agentName,
    wrapperLabel: wrapper,
    isNativeWrapper: isNativeWrapper(wrapper),
    runnerOnline,
    gates: {
      permissionLevel: canEdit ? (session.permissionLevel ?? null) : 1,
      readOnlyReason: readOnlyReasonForSessionLabels(session, null),
      sendDisabledReason: null,
      unreachable: runnerOnline === false,
    },
  });
  return (
    <SessionHarnessPicker
      appearance="composer"
      busy={busy}
      busyRef={busyRef}
      setBusy={setBusy}
      {...picker}
    />
  );
}

function ActiveBotSessionHeaderPicker({
  sessionId,
  bot,
  onSwitchRuntime,
}: {
  sessionId: string | null;
  bot: BotSummary;
  onSwitchRuntime: () => void;
}) {
  const harnessLabel = bot.resolved_harness ?? bot.default_harness ?? "Default runtime";
  const modelLabel = bot.resolved_model ?? bot.default_model;

  return (
    <div className="flex min-w-0 max-w-full items-center gap-1.5">
      {sessionId ? (
        <BoundBotSessionHarnessPicker sessionId={sessionId} />
      ) : (
        <span
          className="hidden max-w-full items-center gap-1.5 rounded-full border border-border bg-card px-2.5 py-1 text-xs text-muted-foreground @2xl:inline-flex"
          data-testid="bot-runtime-pill"
        >
          <ComposerAgentIcon
            agent={{
              name: bot.default_agent_id ?? harnessLabel,
              harness: bot.resolved_harness ?? bot.default_harness,
            }}
            className="size-3.5 shrink-0"
          />
          <span className="max-w-32 truncate font-medium text-foreground">{harnessLabel}</span>
          {modelLabel && <span className="max-w-28 truncate">{modelLabel}</span>}
        </span>
      )}
      <Button
        type="button"
        variant="ghost"
        size="sm"
        onClick={onSwitchRuntime}
        data-testid="bot-switch-runtime-button"
        className="h-7 gap-1 px-2 text-xs text-muted-foreground hover:text-foreground"
        title="Switch harness or runtime"
      >
        <ArrowRightLeftIcon aria-hidden="true" className="size-3.5" />
        <span className="hidden @7xl:inline">Switch harness…</span>
      </Button>
    </div>
  );
}

function BoundBotSessionHarnessPicker({ sessionId }: { sessionId: string }) {
  const { session } = useSession(sessionId);
  const canEdit = useCanEdit(sessionId);
  const runnerOnline = useSessionRunnerOnline(sessionId);
  if (!session) return null;
  return (
    <div
      className="hidden w-64 max-w-full min-w-0 items-center @2xl:flex @5xl:w-80"
      data-testid="bot-inline-harness-picker"
    >
      <BotSessionHarnessPicker
        sessionId={sessionId}
        session={session}
        canEdit={canEdit}
        runnerOnline={runnerOnline}
      />
    </div>
  );
}

function UnboundHostBanner({
  sessionId,
  bot,
  onEnsureSession,
  ensuring,
}: {
  sessionId: string;
  bot: BotSummary;
  onEnsureSession: () => void;
  ensuring: boolean;
}) {
  const { session } = useSession(sessionId);
  const { data: hosts } = useHosts({ enabled: Boolean(session && !session.hostId) });
  const onlineHostCount = useMemo(
    () => (hosts ?? []).filter((h) => h.status === "online").length,
    [hosts],
  );

  if (!session || session.hostId) return null;

  return (
    <div
      role="status"
      data-testid="bot-unbound-host-banner"
      className="mx-4 mt-2 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-warning/40 bg-warning/10 px-3 py-2 text-xs text-foreground"
    >
      <span className="flex min-w-0 items-center gap-2">
        <ServerCrashIcon aria-hidden="true" className="size-3.5 shrink-0 text-warning" />
        <span className="truncate">
          {onlineHostCount > 0
            ? `${bot.name}'s thread isn't bound to a host yet.`
            : `No runner host is connected for ${bot.name} yet. Connect a host or re-bind this session.`}
        </span>
      </span>
      <Button
        type="button"
        variant="outline"
        size="sm"
        onClick={onEnsureSession}
        disabled={ensuring}
        className="h-6 px-2 text-xs"
      >
        {ensuring ? <Loader2Icon className="mr-1 size-3 animate-spin" /> : null}
        Ensure session
      </Button>
    </div>
  );
}

function BotWelcomeCanvas({
  detail,
  starterPrompts,
  onStartPrompt,
  starting,
  error,
}: {
  detail: BotDetail;
  starterPrompts: string[];
  onStartPrompt: (prompt: string) => void;
  starting: boolean;
  error: string | null;
}) {
  const { bot, linked_projects: linkedProjects } = detail;
  const [draft, setDraft] = useState("");
  const statusVisual = BOT_STATUS_VISUALS[bot.status];
  const harnessLabel = bot.resolved_harness ?? bot.default_harness ?? "Auto runtime";
  const modelLabel = bot.resolved_model ?? bot.default_model;

  function handleSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmed = draft.trim();
    if (!trimmed || starting) return;
    onStartPrompt(trimmed);
  }

  return (
    <div
      className="flex min-h-0 flex-1 flex-col items-center justify-center overflow-y-auto px-6 py-10"
      data-testid="bot-welcome-canvas"
    >
      <div className="flex w-full max-w-2xl flex-col items-center gap-7">
        {/* Presence hero */}
        <div className="flex flex-col items-center gap-3 text-center">
          <BotAvatar
            seed={bot.avatar_seed}
            name={bot.name}
            status={bot.status}
            harness={bot.resolved_harness ?? bot.default_harness}
            agentName={bot.default_agent_id}
            size={64}
          />
          <div className="flex flex-col items-center gap-1">
            <div className="flex flex-wrap items-center justify-center gap-2">
              <h1 className="text-2xl font-semibold tracking-tight text-foreground">{bot.name}</h1>
              {bot.is_primary && (
                <span className="inline-flex items-center gap-1 rounded-full border border-brand-accent/30 bg-brand-accent/10 px-2 py-0.5 text-[11px] font-medium text-brand-accent">
                  <SparklesIcon aria-hidden="true" className="size-3" />
                  Chief of Staff
                </span>
              )}
            </div>
            <p className="max-w-lg text-sm leading-relaxed text-muted-foreground">
              {bot.title ||
                (bot.is_primary
                  ? "Orchestrates your projects, delegates to specialist bots, and remembers your preferences."
                  : "Persistent specialist ready to collaborate across your workspace.")}
            </p>
            <div className="mt-1 flex flex-wrap items-center justify-center gap-2 text-xs text-muted-foreground">
              <span className="inline-flex items-center gap-1.5 rounded-full border border-border bg-card px-2.5 py-0.5">
                <span
                  aria-hidden="true"
                  className={cn("size-1.5 rounded-full", statusVisual.dotClass)}
                />
                {statusVisual.label}
              </span>
              <span className="inline-flex items-center gap-1.5 rounded-full border border-border bg-card px-2.5 py-0.5">
                <ComposerAgentIcon
                  agent={{
                    name: bot.default_agent_id ?? harnessLabel,
                    harness: bot.resolved_harness ?? bot.default_harness,
                  }}
                  className="size-3"
                />
                <span>{harnessLabel}</span>
                {modelLabel ? <span className="text-foreground/80">· {modelLabel}</span> : null}
              </span>
              {linkedProjects.length > 0 && (
                <span className="rounded-full border border-border bg-card px-2.5 py-0.5">
                  {linkedProjects.length} linked{" "}
                  {linkedProjects.length === 1 ? "project" : "projects"}
                </span>
              )}
            </div>
          </div>
        </div>

        {/* Minimal inline composer */}
        <form onSubmit={handleSubmit} className="w-full">
          <div className="flex flex-col gap-2 rounded-2xl border border-border bg-card p-3 shadow-xs transition-colors focus-within:border-ring">
            <textarea
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey) {
                  event.preventDefault();
                  const trimmed = draft.trim();
                  if (trimmed && !starting) onStartPrompt(trimmed);
                }
              }}
              placeholder={
                bot.is_primary
                  ? "Ask Jarvis to coordinate work, review projects, or create a specialist…"
                  : `Message ${bot.name}…`
              }
              rows={3}
              data-testid="bot-welcome-composer"
              className="w-full resize-none bg-transparent text-sm leading-relaxed text-foreground placeholder:text-muted-foreground outline-none"
            />
            <div className="flex items-center justify-between gap-2 pt-1">
              <span className="text-xs text-muted-foreground">
                Starts {bot.name}&apos;s persistent home chat · Shift+Enter for newline
              </span>
              <Button
                type="submit"
                size="sm"
                disabled={starting || draft.trim().length === 0}
                data-testid="bot-welcome-send"
                className="h-8 gap-1.5 rounded-full px-3.5"
              >
                {starting ? (
                  <Loader2Icon aria-hidden="true" className="size-3.5 animate-spin" />
                ) : (
                  <SendIcon aria-hidden="true" className="size-3.5" />
                )}
                Start chat
              </Button>
            </div>
          </div>
          {error && (
            <p role="alert" className="mt-2 text-xs text-destructive" data-testid="bot-start-error">
              {error}
            </p>
          )}
        </form>

        {/* Starter prompt chips */}
        <div className="flex w-full flex-col gap-2">
          <p className="text-center text-xs font-medium text-muted-foreground">Try asking</p>
          <div className="grid gap-2 sm:grid-cols-3">
            {starterPrompts.slice(0, 3).map((prompt) => (
              <button
                key={prompt}
                type="button"
                disabled={starting}
                onClick={() => onStartPrompt(prompt)}
                className="cursor-pointer rounded-xl border border-border bg-card/60 px-3.5 py-2.5 text-left text-xs leading-relaxed text-foreground/90 transition-colors hover:border-ring/60 hover:bg-muted/50 disabled:opacity-50"
              >
                {prompt}
              </button>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}

export function BotsPage() {
  const { botId: routeBotParam } = useParams<{ botId?: string }>();
  const navigate = useNavigate();
  const { data: bots, isLoading: botsLoading, error: botsError } = useBots();
  const { data: templates } = useBotTemplates();
  const ensureSessionMutation = useEnsureBotSession();
  const setNoMemoryMutation = useSetBotSessionNoMemory();

  const resolvedBotSummary = useMemo(() => {
    const list = bots ?? [];
    if (list.length === 0) return null;
    if (routeBotParam) {
      return list.find((item) => item.id === routeBotParam || item.slug === routeBotParam) ?? null;
    }
    return list.find((item) => item.is_primary) ?? list[0] ?? null;
  }, [bots, routeBotParam]);

  const targetBotId = resolvedBotSummary?.id ?? routeBotParam ?? null;
  const { data: detail, isLoading: detailLoading, error: detailError } = useBot(targetBotId);

  const bot = detail?.bot ?? resolvedBotSummary;
  useDocumentTitle(bot ? `${bot.name} · Bots` : "Bots");

  const [selectedSessionByBot, setSelectedSessionByBot] = useState<
    Record<string, string | undefined>
  >({});
  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [createDialogOpen, setCreateDialogOpen] = useState(false);
  const [connectionsOpen, setConnectionsOpen] = useState(false);
  const [switchDialogOpen, setSwitchDialogOpen] = useState(false);
  const [messageDialogOpen, setMessageDialogOpen] = useState(false);
  const [messageInitialTarget, setMessageInitialTarget] = useState<string | undefined>(undefined);
  const [startError, setStartError] = useState<string | null>(null);
  const [startingChat, setStartingChat] = useState(false);

  // If route has no botId and Jarvis loaded, leave URL on /bots cleanly while selecting Jarvis.
  const activeSessionId = useMemo(() => {
    if (!bot) return null;
    const picked = selectedSessionByBot[bot.id];
    if (picked) return picked;
    return detail?.home_session?.id ?? bot.home_session_id ?? detail?.threads?.[0]?.id ?? null;
  }, [bot, detail, selectedSessionByBot]);

  const activeSessionNoMemory = useMemo(() => {
    if (!activeSessionId || !detail) return false;
    if (detail.home_session?.id === activeSessionId) {
      return Boolean(detail.home_session.no_memory);
    }
    const thread = detail.threads?.find((t) => t.id === activeSessionId);
    return Boolean(thread?.no_memory);
  }, [activeSessionId, detail]);

  const activeThreadLabel = useMemo(() => {
    if (!activeSessionId) return "Home Chat";
    if (detail?.home_session?.id === activeSessionId || bot?.home_session_id === activeSessionId) {
      return "Home Chat";
    }
    const thread = detail?.threads?.find((t) => t.id === activeSessionId);
    return thread?.title?.trim() || "Topic thread";
  }, [activeSessionId, bot?.home_session_id, detail?.home_session?.id, detail?.threads]);

  const starterPrompts = useMemo(() => {
    if (!bot) return DEFAULT_STARTER_PROMPTS;
    if (bot.is_primary) return JARVIS_STARTER_PROMPTS;
    const templateMatch = (templates ?? []).find(
      (t) =>
        t.title.toLowerCase() === bot.title.toLowerCase() ||
        t.name.toLowerCase() === bot.name.toLowerCase() ||
        t.id === bot.slug,
    );
    if (templateMatch?.starter_prompts && templateMatch.starter_prompts.length > 0) {
      return templateMatch.starter_prompts;
    }
    return DEFAULT_STARTER_PROMPTS;
  }, [bot, templates]);

  // Reset per-bot transient state when switching bots.
  useEffect(() => {
    setStartError(null);
  }, [targetBotId]);

  const handleEnsureAndSend = useCallback(
    async (options: { prompt?: string; createTopicThread?: boolean }) => {
      if (!bot || startingChat) return;
      setStartingChat(true);
      setStartError(null);
      try {
        const result = await ensureSessionMutation.mutateAsync({
          botId: bot.id,
          payload: {
            create_topic_thread: options.createTopicThread ?? false,
            ...(options.createTopicThread && options.prompt
              ? { title: options.prompt.slice(0, 64) }
              : {}),
          },
        });
        setSelectedSessionByBot((prev) => ({
          ...prev,
          [bot.id]: options.createTopicThread ? result.session_id : undefined,
        }));

        await deliverBotInput(result.session_id, result.session, options.prompt);
      } catch (err) {
        const message =
          err instanceof Error ? err.message : "Couldn't start a session for this bot.";
        setStartError(message);
        toast.error(message);
      } finally {
        setStartingChat(false);
      }
    },
    [bot, ensureSessionMutation, startingChat],
  );

  if (botsLoading || (targetBotId && detailLoading && !detail)) {
    return (
      <div className="flex h-full min-h-0 flex-1 items-center justify-center bg-background">
        <Loader2Icon
          aria-label="Loading bot workspace"
          className="size-5 animate-spin text-muted-foreground"
        />
      </div>
    );
  }

  if (botsError || (detailError && !bot)) {
    const err = botsError ?? detailError;
    return (
      <div className="flex h-full min-h-0 flex-1 flex-col items-center justify-center gap-3 bg-background px-6 text-center">
        <p className="text-sm font-medium text-foreground">Couldn&apos;t load this bot.</p>
        <p className="max-w-md text-xs text-muted-foreground">
          {err instanceof Error ? err.message : "Please try again."}
        </p>
        <Button type="button" variant="outline" size="sm" onClick={() => navigate("/bots")}>
          Open Jarvis
        </Button>
      </div>
    );
  }

  if (!bot || !detail) {
    return (
      <div className="flex h-full min-h-0 flex-1 flex-col items-center justify-center gap-3 bg-background px-6 text-center">
        <p className="text-sm font-medium text-foreground">No bots found yet.</p>
        <Button type="button" size="sm" onClick={() => setCreateDialogOpen(true)}>
          <PlusIcon aria-hidden="true" className="mr-1.5 size-3.5" />
          New bot
        </Button>
        <CreateBotDialog open={createDialogOpen} onOpenChange={setCreateDialogOpen} />
      </div>
    );
  }

  const threads = detail.threads ?? [];
  const homeSession = detail.home_session;
  const activeSession =
    activeSessionId === homeSession?.id
      ? homeSession
      : threads.find((thread) => thread.id === activeSessionId);
  const differentAgent = Boolean(
    homeSession?.agent_id && bot.default_agent_id && homeSession.agent_id !== bot.default_agent_id,
  );
  const recentExchanges = detail.recent_exchanges ?? [];

  return (
    <div
      className="flex h-full min-h-0 min-w-0 flex-1 overflow-hidden bg-background"
      data-testid="bots-page"
    >
      {/* Main calm Craft/Grok workspace column */}
      <div className="@container flex min-h-0 min-w-0 flex-1 flex-col">
        {/* Sticky minimal header matching Omnigent's glass chrome */}
        <header
          data-testid="bots-header"
          className="session-header-glass relative z-10 flex min-w-0 shrink-0 flex-wrap items-center gap-x-3 gap-y-2 border-b border-border/70 px-3 py-2.5 @2xl:px-4"
        >
          <div className="flex min-w-0 max-w-full items-center gap-2.5">
            <BotAvatar
              seed={bot.avatar_seed}
              name={bot.name}
              status={bot.status}
              harness={activeSession?.harness ?? bot.resolved_harness ?? bot.default_harness}
              agentName={bot.default_agent_id}
              size={30}
            />
            <div className="flex min-w-0 flex-col">
              <div className="flex min-w-0 items-center gap-1.5">
                <span className="truncate text-sm font-semibold text-foreground">{bot.name}</span>
                {bot.is_primary && (
                  <span
                    data-testid="bot-chief-of-staff-badge"
                    className="hidden shrink-0 items-center gap-1 rounded-full border border-brand-accent/30 bg-brand-accent/10 px-1.5 py-0.5 text-[10px] font-medium text-brand-accent @7xl:inline-flex"
                  >
                    <SparklesIcon aria-hidden="true" className="size-2.5" />
                    Chief of Staff
                  </span>
                )}
              </div>
              <span className="truncate text-[11px] text-muted-foreground">
                {bot.title || BOT_STATUS_VISUALS[bot.status].label}
              </span>
            </div>

            {/* Thread switcher pill: Home Chat + topic threads + New thread */}
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <button
                  type="button"
                  data-testid="bot-thread-switcher"
                  className="ml-1 hidden cursor-pointer items-center gap-1 rounded-full border border-border bg-card/80 px-2.5 py-1 text-xs font-medium text-foreground transition-colors hover:bg-muted/60 @3xl:inline-flex"
                >
                  <span className="max-w-36 truncate">{activeThreadLabel}</span>
                  <ChevronDownIcon aria-hidden="true" className="size-3 text-muted-foreground" />
                </button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="start" className="w-60">
                <DropdownMenuLabel className="text-xs text-muted-foreground">
                  Threads
                </DropdownMenuLabel>
                <DropdownMenuItem
                  onSelect={() => {
                    if (homeSession) {
                      setSelectedSessionByBot((prev) => ({ ...prev, [bot.id]: undefined }));
                    } else {
                      void handleEnsureAndSend({ createTopicThread: false });
                    }
                  }}
                >
                  <span className="flex w-full items-center justify-between gap-2">
                    <span className="truncate">Home Chat</span>
                    {activeSessionId === homeSession?.id && (
                      <span className="text-[10px] text-muted-foreground">Active</span>
                    )}
                  </span>
                </DropdownMenuItem>
                {threads.length > 0 && <DropdownMenuSeparator />}
                {threads.map((thread) => (
                  <DropdownMenuItem
                    key={thread.id}
                    onSelect={() =>
                      setSelectedSessionByBot((prev) => ({ ...prev, [bot.id]: thread.id }))
                    }
                  >
                    <span className="flex w-full items-center justify-between gap-2">
                      <span className="truncate">{thread.title || "Topic thread"}</span>
                      {activeSessionId === thread.id && (
                        <span className="text-[10px] text-muted-foreground">Active</span>
                      )}
                    </span>
                  </DropdownMenuItem>
                ))}
                <DropdownMenuSeparator />
                <DropdownMenuItem
                  disabled={startingChat}
                  onSelect={() => void handleEnsureAndSend({ createTopicThread: true })}
                >
                  <MessageSquarePlusIcon aria-hidden="true" className="mr-1.5 size-3.5" />
                  New thread
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          </div>

          <div className="ml-auto flex min-w-0 max-w-full flex-wrap items-center justify-end gap-1">
            <ActiveBotSessionHeaderPicker
              sessionId={activeSessionId}
              bot={bot}
              onSwitchRuntime={() => setSwitchDialogOpen(true)}
            />
            {bot.is_primary && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => setCreateDialogOpen(true)}
                data-testid="bot-header-create-bot"
                title="New bot"
                className="h-7 gap-1 px-2 text-xs"
              >
                <PlusIcon aria-hidden="true" className="size-3.5" />
                <span className="hidden @4xl:inline">New bot</span>
              </Button>
            )}
            {activeSessionId && (
              <Button
                type="button"
                variant={activeSessionNoMemory ? "secondary" : "ghost"}
                size="sm"
                loading={setNoMemoryMutation.isPending}
                onClick={() => {
                  const next = !activeSessionNoMemory;
                  void setNoMemoryMutation
                    .mutateAsync({ botId: bot.id, sessionId: activeSessionId, enabled: next })
                    .then(() => {
                      toast.success(
                        next
                          ? "Memory capture paused for this session."
                          : "Memory capture resumed for this session.",
                      );
                    })
                    .catch((err: unknown) => {
                      toast.error(
                        err instanceof Error
                          ? err.message
                          : "Failed to update session memory lock.",
                      );
                    });
                }}
                aria-pressed={activeSessionNoMemory}
                data-testid="bot-no-memory-toggle"
                className={cn(
                  "h-7 gap-1 px-2 text-xs",
                  activeSessionNoMemory
                    ? "border border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300"
                    : "text-muted-foreground hover:text-foreground",
                )}
                title={
                  activeSessionNoMemory
                    ? "Memory capture & pre-flush paused for this session (click to resume)"
                    : "Pause memory capture & pre-flush for this session"
                }
              >
                {activeSessionNoMemory ? (
                  <LockIcon aria-hidden="true" className="size-3.5" />
                ) : (
                  <UnlockIcon aria-hidden="true" className="size-3.5" />
                )}
                <span className="hidden @7xl:inline">
                  {activeSessionNoMemory ? "No memory" : "Memory on"}
                </span>
              </Button>
            )}
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={() => {
                setMessageInitialTarget(undefined);
                setMessageDialogOpen(true);
              }}
              data-testid="bot-delegate-button"
              className="h-7 gap-1 px-2 text-xs text-muted-foreground hover:text-foreground"
              title="Delegate to another bot or spawn a worker"
            >
              <SendToBackIcon aria-hidden="true" className="size-3.5" />
              <span className="hidden @4xl:inline">Delegate</span>
            </Button>
            <Button
              variant="ghost"
              size="sm"
              aria-label="Connections"
              title="Connections"
              className="h-7 gap-1 px-2 text-xs text-muted-foreground"
              onClick={() => setConnectionsOpen(true)}
            >
              <PlugIcon className="size-3.5" />
              <span className="hidden @7xl:inline">Connections</span>
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              onClick={() => setInspectorOpen((open) => !open)}
              aria-label={inspectorOpen ? "Close inspector" : "Open inspector"}
              aria-pressed={inspectorOpen}
              data-testid="bot-inspector-toggle"
              className="size-7 text-muted-foreground hover:text-foreground"
            >
              {inspectorOpen ? (
                <PanelRightCloseIcon aria-hidden="true" className="size-4" />
              ) : (
                <PanelRightOpenIcon aria-hidden="true" className="size-4" />
              )}
            </Button>
          </div>
        </header>

        {differentAgent && activeSessionId === homeSession?.id && (
          <div
            role="status"
            className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 border-b border-border/50 bg-muted/40 px-4 py-2 text-sm"
          >
            <span className="min-w-0 flex-1 basis-48">
              Home Chat is still using the previous agent. Switch to apply your saved defaults.
            </span>
            <Button size="sm" variant="outline" onClick={() => setSwitchDialogOpen(true)}>
              Review switch
            </Button>
          </div>
        )}

        {/* Heterogeneous activity strip (renders null when empty) */}
        {recentExchanges.length > 0 && (
          <div className="shrink-0 border-b border-border/50 px-4 py-1.5">
            <BotActivityStrip exchanges={recentExchanges} />
          </div>
        )}

        {/* Active session chat OR calm Grok/Craft welcome canvas */}
        {activeSessionId ? (
          <div className="flex min-h-0 flex-1 flex-col">
            <UnboundHostBanner
              sessionId={activeSessionId}
              bot={bot}
              onEnsureSession={() => void handleEnsureAndSend({ createTopicThread: false })}
              ensuring={startingChat}
            />
            <FullSessionChat key={activeSessionId} sessionId={activeSessionId} />
          </div>
        ) : (
          <BotWelcomeCanvas
            detail={detail}
            starterPrompts={starterPrompts}
            onStartPrompt={(prompt) => void handleEnsureAndSend({ prompt })}
            starting={startingChat}
            error={startError}
          />
        )}
      </div>

      {/* Right inspector drawer (inline on desktop, overlay with SuppressBrowserView on mobile) */}
      {inspectorOpen && (
        <>
          <div className="hidden min-h-0 w-80 shrink-0 border-l border-border bg-card/30 xl:flex xl:flex-col">
            <BotInspectorPanel
              detail={detail}
              allBots={bots}
              onClose={() => setInspectorOpen(false)}
              onCreateBot={() => setCreateDialogOpen(true)}
              onMessageBot={(targetId) => {
                setMessageInitialTarget(targetId);
                setMessageDialogOpen(true);
              }}
              onDeleted={() => navigate("/bots")}
              className="h-full"
            />
          </div>
          <div className="fixed inset-y-0 right-0 z-40 flex w-80 max-w-[90vw] flex-col border-l border-border bg-background shadow-lg xl:hidden">
            <SuppressBrowserView />
            <BotInspectorPanel
              detail={detail}
              allBots={bots}
              onClose={() => setInspectorOpen(false)}
              onCreateBot={() => setCreateDialogOpen(true)}
              onMessageBot={(targetId) => {
                setMessageInitialTarget(targetId);
                setMessageDialogOpen(true);
              }}
              onDeleted={() => navigate("/bots")}
              className="h-full"
            />
          </div>
        </>
      )}

      {/* Dialogs */}
      <CreateBotDialog open={createDialogOpen} onOpenChange={setCreateDialogOpen} />
      {connectionsOpen && (
        <BotConnections
          key={bot.id}
          bot={bot}
          home={homeSession}
          close={() => setConnectionsOpen(false)}
        />
      )}
      {switchDialogOpen && (
        <BotRuntimeSwitchDialog
          bot={bot}
          key={bot.id}
          differentAgent={differentAgent}
          homeHostId={homeSession?.host_id}
          open
          onOpenChange={setSwitchDialogOpen}
          onSwitched={() => {
            setSelectedSessionByBot((prev) => ({ ...prev, [bot.id]: undefined }));
          }}
        />
      )}
      <BotMessageDialog
        bot={bot}
        open={messageDialogOpen}
        onOpenChange={setMessageDialogOpen}
        initialTargetBotId={messageInitialTarget}
      />
    </div>
  );
}
