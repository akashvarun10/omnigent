import { deliverBotInput } from "@/lib/botDelivery";
import { type FormEvent, useEffect, useMemo, useState } from "react";
import { AlertTriangleIcon, BotIcon, SendIcon, TerminalIcon, WorkflowIcon } from "lucide-react";
import { toast } from "sonner";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { BotAvatar } from "@/components/bots/BotAvatar";
import { SwarmRunPanel } from "@/components/swarms/SwarmRunPanel";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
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
import { useBots, useHandoffBotSession, useMessageBot } from "@/hooks/useBots";
import { useProjects } from "@/hooks/useConversations";
import { selectableSessionAgents } from "@/lib/agentGrouping";
import { ApiError } from "@/lib/apiError";
import type { BotContextMode, BotSummary } from "@/lib/botsApi";
import { Link, useNavigate } from "@/lib/routing";
import { cn } from "@/lib/utils";

const NO_PROJECT_SENTINEL = "__none__";

export interface BotMessageDialogProps {
  bot: BotSummary;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  defaultTab?: "message" | "worker" | "swarm";
  initialTargetBotId?: string;
  onSent?: () => void;
}

export function BotMessageDialog({
  bot,
  open,
  onOpenChange,
  defaultTab = "message",
  initialTargetBotId,
  onSent,
}: BotMessageDialogProps) {
  const navigate = useNavigate();
  const messageMutation = useMessageBot();
  const handoffMutation = useHandoffBotSession();
  const { data: bots } = useBots({ enabled: open });
  const { data: agents } = useAvailableAgents({ enabled: open });
  const { data: projects } = useProjects({ enabled: open });

  const peerBots = useMemo(
    () => (bots ?? []).filter((candidate) => candidate.id !== bot.id),
    [bots, bot.id],
  );
  const selectableAgents = useMemo(() => selectableSessionAgents(agents ?? []), [agents]);

  const [activeTab, setActiveTab] = useState<"message" | "worker" | "swarm">(defaultTab);

  // Message Bot state
  const [targetBotId, setTargetBotId] = useState<string>("");
  const [additional, setAdditional] = useState<string[]>([]);
  const [reports, setReports] = useState<
    { id: string; name: string; session?: string; status: string }[]
  >([]);
  const [sending, setSending] = useState(false);
  const [messageTask, setMessageTask] = useState("");
  const [constraints, setConstraints] = useState("");
  const [expectedOutput, setExpectedOutput] = useState("");
  const [messageProjectId, setMessageProjectId] = useState<string>(NO_PROJECT_SENTINEL);
  const [messageContextMode, setMessageContextMode] = useState<BotContextMode>("status");
  const [createTopicThread, setCreateTopicThread] = useState(false);
  const [messageError, setMessageError] = useState<string | null>(null);
  const [runnerUnavailableNotice, setRunnerUnavailableNotice] = useState<string | null>(null);

  // Spawn Coding Worker state
  const [workerAgentId, setWorkerAgentId] = useState<string>("");
  const [workerTask, setWorkerTask] = useState("");
  const [workerWorkspace, setWorkerWorkspace] = useState<string>(bot.default_workspace ?? "");
  const [workerProjectId, setWorkerProjectId] = useState<string>(NO_PROJECT_SENTINEL);
  const [workerContextMode, setWorkerContextMode] = useState<"status" | "transcript">("status");
  const [workerError, setWorkerError] = useState<string | null>(null);
  const [spawnedSessionId, setSpawnedSessionId] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setActiveTab(defaultTab);
    setMessageError(null);
    setRunnerUnavailableNotice(null);
    setWorkerError(null);
    setSpawnedSessionId(null);
    setWorkerWorkspace(bot.default_workspace ?? "");
    if (initialTargetBotId) {
      setTargetBotId(initialTargetBotId);
    } else if (peerBots.length > 0) {
      setTargetBotId((prev) => (peerBots.some((p) => p.id === prev) ? prev : peerBots[0]!.id));
    }
    const defaultProj = bot.linked_project_ids[0] ?? NO_PROJECT_SENTINEL;
    setMessageProjectId(defaultProj);
    setWorkerProjectId(defaultProj);
  }, [
    open,
    defaultTab,
    initialTargetBotId,
    peerBots,
    bot.default_workspace,
    bot.linked_project_ids,
  ]);

  const resolvedTargetBotId = targetBotId || initialTargetBotId || peerBots[0]?.id || "";
  const targets = peerBots.filter(
    (peer) => peer.id === resolvedTargetBotId || additional.includes(peer.id),
  );
  const resolvedWorkerAgentId = workerAgentId || selectableAgents[0]?.id || "";
  const selectedWorkerAgent = useMemo<AvailableAgent | null>(
    () => selectableAgents.find((agent) => agent.id === resolvedWorkerAgentId) ?? null,
    [selectableAgents, resolvedWorkerAgentId],
  );

  async function handleMessageSubmit(event: FormEvent): Promise<void> {
    event.preventDefault();
    setMessageError(null);
    setRunnerUnavailableNotice(null);

    if (reports.length) {
      if (!sending) {
        setReports([]);
        setAdditional([]);
        setMessageTask("");
        onOpenChange(false);
      }
      return;
    }
    if (!resolvedTargetBotId) {
      setMessageError("Select a peer bot to message.");
      return;
    }
    const trimmedTask = messageTask.trim();
    if (!trimmedTask) {
      setMessageError("Describe the task or question for the peer bot.");
      return;
    }

    if (sending) return;
    setSending(true);
    setReports([]);
    try {
      const send = (id: string) =>
        messageMutation.mutateAsync({
          targetBotId: id,
          sourceBotId: bot.id,
          payload: {
            task: trimmedTask,
            constraints: constraints.trim() || null,
            expected_output: expectedOutput.trim() || null,
            project_id: messageProjectId !== NO_PROJECT_SENTINEL ? messageProjectId : null,
            context_mode: messageContextMode,
            create_topic_thread: createTopicThread,
            isolated_worktree: targets.length > 1,
          },
        });

      if (targets.length > 1) {
        setReports(targets.map((peer) => ({ id: peer.id, name: peer.name, status: "Sending…" })));
        await Promise.all(
          targets.map(async (peer) => {
            let status: string;
            let session: string | undefined;
            try {
              const result = await send(peer.id);
              status = result.delivered ? "Delivered" : result.message || "Delivery failed";
              session = result.target_session_id;
            } catch (e) {
              status = e instanceof Error ? e.message : "Delivery failed";
            }
            setReports((rows) =>
              rows.map((row) => (row.id === peer.id ? { ...row, status, session } : row)),
            );
          }),
        );
        onSent?.();
        return;
      }
      const result = await send(resolvedTargetBotId);
      if (result.status === "runner_unavailable" || !result.delivered) {
        setRunnerUnavailableNotice(
          result.message?.trim() || "Attach a host or sandbox to this bot to deliver the message.",
        );
        onSent?.();
        return;
      }

      const targetName =
        peerBots.find((candidate) => candidate.id === resolvedTargetBotId)?.name ?? "peer bot";
      setAdditional([]);
      toast.success(`Sent task to ${targetName}`);
      setMessageTask("");
      setConstraints("");
      setExpectedOutput("");
      onSent?.();
      onOpenChange(false);
    } catch (err) {
      if (err instanceof ApiError && err.code === "runner_unavailable") {
        setRunnerUnavailableNotice(
          err.message ||
            "The target bot's runner is currently unavailable. Bring its session online and try again.",
        );
        return;
      }
      setMessageError(err instanceof Error ? err.message : "Could not send message.");
    } finally {
      setSending(false);
    }
  }

  async function handleWorkerSubmit(event: FormEvent): Promise<void> {
    event.preventDefault();
    setWorkerError(null);

    const trimmedTask = workerTask.trim();
    if (!trimmedTask) {
      setWorkerError("Describe the task for the coding worker.");
      return;
    }

    try {
      const result = await handoffMutation.mutateAsync({
        botId: bot.id,
        payload: {
          direction: "bot_to_session",
          send_immediately: bot.default_host_type === "managed",
          ...(selectedWorkerAgent?.id !== bot.default_agent_id
            ? { model_override: null, reasoning_effort: null }
            : {}),
          agent_id: selectedWorkerAgent?.id ?? null,
          task: trimmedTask,
          workspace: workerWorkspace.trim() || null,
          project_id: workerProjectId !== NO_PROJECT_SENTINEL ? workerProjectId : null,
          context_mode: workerContextMode,
          source_session_id: bot.home_session_id,
        },
      });

      setSpawnedSessionId(result.session_id);
      setWorkerTask("");
      try {
        if (bot.default_host_type !== "managed" && result.session) {
          await deliverBotInput(result.session_id, result.session, result.handoff_prompt);
        }
        toast.success("Spawned coding worker session");
      } catch (e) {
        toast.error(e instanceof Error ? e.message : "Worker handoff incomplete.");
      }

      onSent?.();
      onOpenChange(false);
      navigate(`/c/${result.session_id}`);
    } catch (err) {
      setWorkerError(err instanceof Error ? err.message : "Could not spawn coding worker.");
    }
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!sending) {
          setAdditional([]);
          setReports([]);
          onOpenChange(next);
        }
      }}
    >
      <DialogContent
        data-testid="bot-message-dialog"
        className={cn(
          "max-h-[90dvh] overflow-y-auto",
          activeTab === "swarm" ? "sm:max-w-3xl" : "sm:max-w-lg",
        )}
      >
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <SendIcon aria-hidden="true" className="size-4 text-muted-foreground" />
            Delegate from {bot.name}
          </DialogTitle>
          <DialogDescription>
            Send a structured task to a peer bot or spawn a dedicated coding worker session.
          </DialogDescription>
        </DialogHeader>

        <Tabs
          value={activeTab}
          onValueChange={(value) => setActiveTab(value as "message" | "worker" | "swarm")}
          className="flex flex-col gap-3"
        >
          <TabsList className="w-full">
            <TabsTrigger value="message" className="flex-1" data-testid="bot-message-tab-message">
              <BotIcon aria-hidden="true" className="size-3.5" />
              Message Bot
            </TabsTrigger>
            <TabsTrigger value="worker" className="flex-1" data-testid="bot-message-tab-worker">
              <TerminalIcon aria-hidden="true" className="size-3.5" />
              Spawn Coding Worker
            </TabsTrigger>
            <TabsTrigger value="swarm" className="flex-1" data-testid="bot-message-tab-swarm">
              <WorkflowIcon aria-hidden="true" className="size-3.5" />
              Agent Swarm
            </TabsTrigger>
          </TabsList>

          <TabsContent value="message">
            <form onSubmit={(e) => void handleMessageSubmit(e)} className="flex flex-col gap-3">
              <div className="flex flex-col gap-1.5">
                <span className="text-xs font-medium text-muted-foreground">Target bot</span>
                {peerBots.length === 0 ? (
                  <p className="rounded-lg border border-border bg-card/50 px-3 py-2 text-xs text-muted-foreground">
                    No other bots exist yet. Create a specialist bot first to delegate between bots.
                  </p>
                ) : (
                  <Select
                    value={resolvedTargetBotId}
                    onValueChange={(id) => {
                      setTargetBotId(id);
                      setAdditional([]);
                    }}
                  >
                    <SelectTrigger className="w-full" data-testid="bot-message-target-select">
                      <SelectValue placeholder="Choose a peer bot" />
                    </SelectTrigger>
                    <SelectContent>
                      {peerBots.map((peer) => (
                        <SelectItem key={peer.id} value={peer.id}>
                          <span className="inline-flex items-center gap-2">
                            <BotAvatar
                              seed={peer.avatar_seed}
                              name={peer.name}
                              status={peer.status}
                              size={18}
                              showHarnessBadge={false}
                              showStatusDot={false}
                            />
                            <span className="font-medium">{peer.name}</span>
                            {peer.title && (
                              <span className="truncate text-xs text-muted-foreground">
                                · {peer.title}
                              </span>
                            )}
                          </span>
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                )}
              </div>

              {peerBots.length > 1 && (
                <details className="rounded-lg border p-3 text-xs">
                  <summary className="cursor-pointer">
                    Add parallel specialists ({targets.length} selected)
                  </summary>
                  <p className="my-2 text-muted-foreground">
                    Each selected bot receives the same task in a new Git worktree on its own local
                    host. Branches stay separate. Choose up to four bots.
                  </p>
                  {peerBots
                    .filter((peer) => peer.id !== resolvedTargetBotId)
                    .map((peer) => (
                      <label key={peer.id} className="flex gap-2 py-1">
                        <input
                          type="checkbox"
                          disabled={
                            sending || (!additional.includes(peer.id) && targets.length >= 4)
                          }
                          checked={additional.includes(peer.id)}
                          onChange={(e) =>
                            setAdditional(
                              e.target.checked
                                ? [...additional, peer.id]
                                : additional.filter((id) => id !== peer.id),
                            )
                          }
                        />
                        {peer.name}
                      </label>
                    ))}
                </details>
              )}
              {reports.length > 0 && (
                <div aria-live="polite" className="text-xs">
                  {reports.map((r) => (
                    <div key={r.id} className="flex items-center justify-between gap-2 py-1">
                      <span>
                        {r.name} · {r.status}
                      </span>
                      {r.session && (
                        <Button
                          variant="outline"
                          size="sm"
                          type="button"
                          onClick={() => navigate("/c/" + r.session)}
                        >
                          Open thread
                        </Button>
                      )}
                    </div>
                  ))}
                </div>
              )}
              <label className="flex flex-col gap-1.5">
                <span className="text-xs font-medium text-muted-foreground">Task</span>
                <Textarea
                  value={messageTask}
                  onChange={(e) => setMessageTask(e.target.value)}
                  placeholder="What should the peer bot investigate, draft, or review?"
                  rows={3}
                  data-testid="bot-message-task-input"
                />
              </label>

              <div className="grid gap-3 sm:grid-cols-2">
                <label className="flex flex-col gap-1.5">
                  <span className="text-xs font-medium text-muted-foreground">
                    Constraints (optional)
                  </span>
                  <Textarea
                    value={constraints}
                    onChange={(e) => setConstraints(e.target.value)}
                    placeholder="Scope limits, style rules, files to avoid…"
                    rows={2}
                    data-testid="bot-message-constraints-input"
                  />
                </label>
                <label className="flex flex-col gap-1.5">
                  <span className="text-xs font-medium text-muted-foreground">
                    Expected output (optional)
                  </span>
                  <Textarea
                    value={expectedOutput}
                    onChange={(e) => setExpectedOutput(e.target.value)}
                    placeholder="Summary bullets, patch plan, review findings…"
                    rows={2}
                    data-testid="bot-message-output-input"
                  />
                </label>
              </div>

              <div className="grid gap-3 sm:grid-cols-2">
                <div className="flex flex-col gap-1.5">
                  <span className="text-xs font-medium text-muted-foreground">Project</span>
                  <Select value={messageProjectId} onValueChange={setMessageProjectId}>
                    <SelectTrigger className="w-full" data-testid="bot-message-project-select">
                      <SelectValue placeholder="None" />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value={NO_PROJECT_SENTINEL}>No project</SelectItem>
                      {(projects ?? []).map((project) => (
                        <SelectItem key={project.id} value={project.id}>
                          {project.icon ? `${project.icon} ` : ""}
                          {project.name}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>

                <div className="flex flex-col gap-1.5">
                  <span className="text-xs font-medium text-muted-foreground">Context mode</span>
                  <Select
                    value={messageContextMode}
                    onValueChange={(value) => setMessageContextMode(value as BotContextMode)}
                  >
                    <SelectTrigger className="w-full" data-testid="bot-message-context-select">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="none">None</SelectItem>
                      <SelectItem value="status">Latest status</SelectItem>
                      <SelectItem value="transcript">Transcript context</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
              </div>

              <label className="flex cursor-pointer items-center gap-2 text-xs text-foreground">
                <Checkbox
                  checked={createTopicThread}
                  onCheckedChange={(checked) => setCreateTopicThread(checked === true)}
                  data-testid="bot-message-topic-thread"
                />
                <span>Create a separate topic thread for this exchange</span>
              </label>

              {runnerUnavailableNotice && (
                <div
                  role="alert"
                  data-testid="bot-message-runner-unavailable"
                  className="flex items-start gap-2 rounded-lg border border-warning/40 bg-warning/10 px-3 py-2 text-xs text-foreground"
                >
                  <AlertTriangleIcon
                    aria-hidden="true"
                    className="mt-0.5 size-3.5 shrink-0 text-warning"
                  />
                  <span>{runnerUnavailableNotice}</span>
                </div>
              )}

              {messageError && (
                <p
                  role="alert"
                  data-testid="bot-message-error"
                  className="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
                >
                  {messageError}
                </p>
              )}

              <DialogFooter>
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => onOpenChange(false)}
                  disabled={sending}
                >
                  Cancel
                </Button>
                <Button
                  type="submit"
                  disabled={peerBots.length === 0 || sending}
                  loading={sending}
                  data-testid="bot-message-submit"
                >
                  {reports.length
                    ? "Done"
                    : targets.length > 1
                      ? "Send to " + targets.length + " bots"
                      : "Send to bot"}
                </Button>
              </DialogFooter>
            </form>
          </TabsContent>

          <TabsContent value="worker">
            <form onSubmit={(e) => void handleWorkerSubmit(e)} className="flex flex-col gap-3">
              <div className="flex flex-col gap-1.5">
                <span className="text-xs font-medium text-muted-foreground">Worker harness</span>
                <Select value={resolvedWorkerAgentId || undefined} onValueChange={setWorkerAgentId}>
                  <SelectTrigger className="w-full" data-testid="bot-worker-harness-select">
                    <SelectValue placeholder="Choose harness" />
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
              </div>

              <label className="flex flex-col gap-1.5">
                <span className="text-xs font-medium text-muted-foreground">Task</span>
                <Textarea
                  value={workerTask}
                  onChange={(e) => setWorkerTask(e.target.value)}
                  placeholder="Describe the implementation, bug fix, or test suite run for the coding worker."
                  rows={3}
                  data-testid="bot-worker-task-input"
                />
              </label>

              <label className="flex flex-col gap-1.5">
                <span className="text-xs font-medium text-muted-foreground">
                  Workspace (optional)
                </span>
                <Input
                  value={workerWorkspace}
                  onChange={(e) => setWorkerWorkspace(e.target.value)}
                  placeholder="/path/to/repo"
                  data-testid="bot-worker-workspace-input"
                />
              </label>

              <div className="grid gap-3 sm:grid-cols-2">
                <div className="flex flex-col gap-1.5">
                  <span className="text-xs font-medium text-muted-foreground">Project</span>
                  <Select value={workerProjectId} onValueChange={setWorkerProjectId}>
                    <SelectTrigger className="w-full" data-testid="bot-worker-project-select">
                      <SelectValue placeholder="None" />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value={NO_PROJECT_SENTINEL}>No project</SelectItem>
                      {(projects ?? []).map((project) => (
                        <SelectItem key={project.id} value={project.id}>
                          {project.icon ? `${project.icon} ` : ""}
                          {project.name}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>

                <div className="flex flex-col gap-1.5">
                  <span className="text-xs font-medium text-muted-foreground">Context mode</span>
                  <Select
                    value={workerContextMode}
                    onValueChange={(value) =>
                      setWorkerContextMode(value as "status" | "transcript")
                    }
                  >
                    <SelectTrigger className="w-full" data-testid="bot-worker-context-select">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="status">Latest status</SelectItem>
                      <SelectItem value="transcript">Transcript context</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
              </div>

              {spawnedSessionId && (
                <p className="rounded-lg border border-success/40 bg-success/10 px-3 py-2 text-xs text-foreground">
                  Worker session ready.{" "}
                  <Link
                    to={`/c/${spawnedSessionId}`}
                    className="font-medium text-brand-accent underline"
                  >
                    Open session
                  </Link>
                </p>
              )}

              {workerError && (
                <p
                  role="alert"
                  data-testid="bot-worker-error"
                  className="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
                >
                  {workerError}
                </p>
              )}

              <DialogFooter>
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => onOpenChange(false)}
                  disabled={handoffMutation.isPending}
                >
                  Cancel
                </Button>
                <Button
                  type="submit"
                  loading={handoffMutation.isPending}
                  data-testid="bot-worker-submit"
                >
                  Spawn worker
                </Button>
              </DialogFooter>
            </form>
          </TabsContent>

          <TabsContent value="swarm">
            <SwarmRunPanel enabled={open && activeTab === "swarm"} />
          </TabsContent>
        </Tabs>
      </DialogContent>
    </Dialog>
  );
}
