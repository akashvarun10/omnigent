import { type FormEvent, useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { ArrowRightLeftIcon } from "lucide-react";
import { toast } from "sonner";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { BotModelPicker } from "@/components/bots/BotModelPicker";
import { useScheduledHarnessSettings } from "@/components/scheduled/useScheduledHarnessSettings";
import { BotAvatar } from "@/components/bots/BotAvatar";
import { OnDemandExecutionPicker } from "@/components/composer/OnDemandExecutionPicker";
import { Badge } from "@/components/ui/badge";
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
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { useAvailableAgents, type AvailableAgent } from "@/hooks/useAvailableAgents";
import { BOTS_QUERY_KEY, botQueryKey, useSwitchBotRuntime } from "@/hooks/useBots";
import { useHosts } from "@/hooks/useHosts";
import { selectableSessionAgents } from "@/lib/agentGrouping";
import {
  recommendBotRuntime,
  retryBotHandoffTransfer,
  type BotExecutionMode,
  type BotSummary,
  type SwitchBotRuntimeResult,
} from "@/lib/botsApi";
import { nativeCodingAgentForAvailableAgent } from "@/lib/nativeCodingAgents";
import {
  getOnDemandExecutionEligibility,
  type OnDemandExecutionMode,
} from "@/lib/onDemandExecution";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { deliverBotInput, launchBotRunner } from "@/lib/botDelivery";
import {
  BotHandoffTransferPanel,
  type BotHandoffTransferPanelResult,
} from "@/components/bots/BotHandoffTransferPanel";

const DEFAULT_EFFORT_SENTINEL = "__default__";

export interface BotRuntimeSwitchDialogProps {
  bot: BotSummary;
  differentAgent?: boolean;
  homeHostId?: string | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSwitched?: (result: SwitchBotRuntimeResult) => void;
}

export function BotRuntimeSwitchDialog({
  bot,
  differentAgent = false,
  homeHostId,
  open,
  onOpenChange,
  onSwitched,
}: BotRuntimeSwitchDialogProps) {
  const info = useServerInfo();
  const [task, setTask] = useState("");
  const [routing, setRouting] = useState(false);
  const [suggestion, setSuggestion] = useState<{
    agentId: string;
    model: string;
    reason: string;
    hostId: string;
  } | null>(null);
  const queryClient = useQueryClient();
  const switchMutation = useSwitchBotRuntime();
  const { data: agents } = useAvailableAgents({ enabled: open });
  const { data: hosts } = useHosts({ enabled: open });

  const selectableAgents = useMemo(() => selectableSessionAgents(agents ?? []), [agents]);

  const currentHarness = bot.resolved_harness ?? bot.default_harness;
  const currentModel = bot.resolved_model ?? (differentAgent ? "" : (bot.default_model ?? ""));
  const currentEffort =
    bot.resolved_reasoning_effort ?? bot.default_reasoning_effort ?? DEFAULT_EFFORT_SENTINEL;

  const [pickedAgentId, setPickedAgentId] = useState<string>("");
  const [modelOverride, setModelOverride] = useState<string>(
    differentAgent ? (bot.default_model ?? "") : currentModel,
  );
  const [reasoningEffort, setReasoningEffort] = useState<string>(
    differentAgent ? (bot.default_reasoning_effort ?? DEFAULT_EFFORT_SENTINEL) : currentEffort,
  );
  const [contextMode, setContextMode] = useState<"status" | "transcript">("status");
  const [executionMode, setExecutionMode] = useState<OnDemandExecutionMode>(bot.execution_mode);
  const [hostId, setHostId] = useState<string>(homeHostId ?? bot.default_host_id ?? "");
  const [workspace, setWorkspace] = useState<string>(bot.default_workspace ?? "");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [transferResult, setTransferResult] = useState<SwitchBotRuntimeResult | null>(null);

  const currentAgent =
    selectableAgents.find((agent) => agent.id === bot.default_agent_id) ??
    selectableAgents.find(
      (agent) =>
        agent.harness === currentHarness ||
        nativeCodingAgentForAvailableAgent(agent)?.harness === currentHarness,
    );
  const fallback = selectableAgents.find((agent) => agent.id === bot.fallback_agent_id);
  const resolvedAgentId = pickedAgentId || currentAgent?.id || selectableAgents[0]?.id || "";
  const targetAgent = useMemo<AvailableAgent | null>(
    () => selectableAgents.find((agent) => agent.id === resolvedAgentId) ?? null,
    [selectableAgents, resolvedAgentId],
  );
  const targetHarness = useMemo(
    () =>
      nativeCodingAgentForAvailableAgent(targetAgent)?.harness ??
      targetAgent?.harness ??
      currentHarness,
    [targetAgent, currentHarness],
  );
  const isCrossHarness = Boolean(
    currentHarness && targetHarness && currentHarness !== targetHarness,
  );

  const needsRelaunch = targetHarness === "antigravity-native" || targetHarness === "hermes-native";
  const eligibility = useMemo(
    () =>
      getOnDemandExecutionEligibility({
        harness: targetHarness,
        agentName: targetAgent?.name,
      }),
    [targetHarness, targetAgent?.name],
  );
  const effectiveExecutionMode: BotExecutionMode = eligibility.eligible ? executionMode : "local";
  const onlineHosts = useMemo(() => (hosts ?? []).filter((h) => h.status === "online"), [hosts]);

  const catalogHostId = isCrossHarness ? hostId : homeHostId || bot.default_host_id;
  const catalogHost = catalogHostId
    ? hosts?.find((host) => host.host_id === catalogHostId)
    : onlineHosts[0];
  const settings = useScheduledHarnessSettings(
    targetAgent ?? undefined,
    catalogHost,
    effectiveExecutionMode === "cloud",
    modelOverride,
    open,
  );

  function changeModel(value: string) {
    setModelOverride(value);
    if (!settings.effortsForModel(value).some((option) => option.value === reasoningEffort)) {
      setReasoningEffort(DEFAULT_EFFORT_SENTINEL);
    }
  }

  async function recommend() {
    if (!catalogHost || !task.trim() || routing) return;
    setRouting(true);
    setSuggestion(null);
    setError(null);
    try {
      const pick = await recommendBotRuntime(bot.id, catalogHost.host_id, task.trim());
      const agent = selectableAgents.find(
        (entry) =>
          nativeCodingAgentForAvailableAgent(entry)?.harness === pick.harness ||
          entry.harness === pick.harness,
      );
      if (!agent) throw new Error("Suggested agent is unavailable on this host.");
      setSuggestion({
        agentId: agent.id,
        model: pick.model,
        reason: pick.rationale,
        hostId: catalogHost.host_id,
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not recommend a runtime.");
    } finally {
      setRouting(false);
    }
  }

  function resetOverrides() {
    setModelOverride("");
    setReasoningEffort(DEFAULT_EFFORT_SENTINEL);
  }

  async function handleSubmit(event: FormEvent): Promise<void> {
    event.preventDefault();
    if (submitting) return;
    setSubmitting(true);
    setError(null);
    const nextHostType: "external" | "managed" =
      effectiveExecutionMode === "cloud" ? "managed" : "external";
    const trimmedWorkspace = workspace.trim();
    // Omit host_id/workspace unless changing host or switching cross-harness so
    // the backend keeps same-harness model/effort updates strictly in place.
    const includeHostOverrides = isCrossHarness && nextHostType === "external";
    const resolvedHostId = catalogHost?.host_id ?? bot.default_host_id ?? undefined;
    const resolvedWorkspace = trimmedWorkspace || bot.default_workspace || undefined;

    try {
      const result = await switchMutation.mutateAsync({
        botId: bot.id,
        payload: {
          agent_id: targetAgent?.id ?? bot.default_agent_id ?? null,
          model_override: modelOverride.trim() || null,
          reasoning_effort: reasoningEffort !== DEFAULT_EFFORT_SENTINEL ? reasoningEffort : null,
          context_mode: contextMode,
          execution_mode: effectiveExecutionMode,
          ...(nextHostType !== bot.default_host_type || isCrossHarness
            ? { host_type: nextHostType }
            : {}),
          ...(includeHostOverrides && resolvedHostId ? { host_id: resolvedHostId } : {}),
          ...(includeHostOverrides && resolvedWorkspace ? { workspace: resolvedWorkspace } : {}),
          send_immediately: nextHostType === "managed",
        },
      });

      let finalResult: SwitchBotRuntimeResult = result;
      if (!result.switched_in_place && result.session) {
        finalResult = {
          ...result,
          session: {
            ...result.session,
            host_id: result.session.host_id ?? resolvedHostId,
            workspace: result.session.workspace ?? resolvedWorkspace,
          },
        };
      }

      let delivered = true;
      if (!finalResult.switched_in_place && !finalResult.transfer && finalResult.handoff_prompt) {
        // Compatibility with servers that still return a prompt without a transfer.
        try {
          await deliverBotInput(
            finalResult.session_id,
            finalResult.session,
            finalResult.handoff_prompt,
          );
        } catch (deliveryError) {
          delivered = false;
          toast.error("Runtime switched. Handoff incomplete.", {
            description: deliveryError instanceof Error ? deliveryError.message : undefined,
          });
        }
      }

      // The target may not have a runner yet. Launch it and redeliver through the
      // server transfer path when the pending target is on an external host.
      if (
        finalResult.transfer &&
        !finalResult.switched_in_place &&
        nextHostType !== "managed" &&
        (finalResult.transfer.delivery_status === "unavailable" ||
          finalResult.transfer.delivery_status === "failed") &&
        finalResult.session?.host_id &&
        !finalResult.session.runner_id
      ) {
        try {
          await launchBotRunner(finalResult.session_id, finalResult.session);
          const retried = await retryBotHandoffTransfer(bot.id, finalResult.transfer.id, {
            idempotency_key: `launch-${finalResult.transfer.id}`,
          });
          finalResult = {
            ...finalResult,
            ...retried,
            session: retried.session ?? finalResult.session,
            session_id: retried.session_id ?? finalResult.session_id,
            bot: retried.bot ?? finalResult.bot,
            exchange: retried.exchange ?? finalResult.exchange,
          };
        } catch (deliveryError) {
          toast.error("Could not deliver the handoff context yet.", {
            description: deliveryError instanceof Error ? deliveryError.message : undefined,
          });
        }
      }

      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: botQueryKey(bot.id) });
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });

      if (finalResult.transfer && finalResult.transfer.status !== "promoted") {
        setTransferResult(finalResult);
        onSwitched?.(finalResult);
        if (finalResult.transfer.status === "failed") {
          toast.error("Runtime switch is pending. Handoff delivery failed.", {
            description: finalResult.transfer.error ?? finalResult.message,
          });
        } else {
          toast.info("Runtime switch is pending verification.", {
            description: "Review the receiver summary before Home Chat changes.",
          });
        }
        return;
      }

      if (delivered)
        toast.success(
          finalResult.switched_in_place
            ? `Updated ${bot.name} runtime`
            : `Switched ${bot.name} to ${targetAgent?.display_name ?? targetHarness ?? "new runtime"}`,
        );
      onSwitched?.(finalResult);
      onOpenChange(false);
    } catch (err) {
      const message = err instanceof Error ? err.message : "Could not switch runtime.";
      setError(message);
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(nextOpen) => {
        if (!nextOpen) {
          setError(null);
          setTransferResult(null);
        }
        onOpenChange(nextOpen);
      }}
    >
      <DialogContent
        data-testid="bot-runtime-switch-dialog"
        className="max-h-[calc(100dvh-2rem)] overflow-y-auto sm:max-w-lg"
      >
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <ArrowRightLeftIcon aria-hidden="true" className="size-4 text-muted-foreground" />
            Switch runtime
          </DialogTitle>
          <DialogDescription>
            Update {bot.name}&apos;s model or reasoning effort live, or migrate to another harness
            while keeping its identity and memory.
          </DialogDescription>
        </DialogHeader>

        <form onSubmit={(e) => void handleSubmit(e)} className="flex flex-col gap-4">
          {/* Current runtime summary */}
          <div className="flex items-center justify-between gap-3 rounded-xl border border-border bg-card/60 px-3 py-2.5">
            <div className="flex min-w-0 items-center gap-2.5">
              <BotAvatar
                seed={bot.avatar_seed}
                name={bot.name}
                status={bot.status}
                harness={currentHarness}
                size={32}
              />
              <div className="min-w-0">
                <div className="truncate text-sm font-medium text-foreground">{bot.name}</div>
                <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
                  {currentHarness && (
                    <ComposerAgentIcon
                      agent={{ name: currentHarness, harness: currentHarness }}
                      className="size-3"
                    />
                  )}
                  <span className="truncate">
                    {currentHarness ?? "Default harness"}
                    {currentModel ? ` · ${currentModel}` : ""}
                  </span>
                </div>
              </div>
            </div>
            <Badge variant={isCrossHarness ? "default" : "secondary"} className="text-[11px]">
              {isCrossHarness ? "Cross-harness" : needsRelaunch ? "New thread" : "In place"}
            </Badge>
          </div>

          {info !== "loading" &&
            info.native_provider_routing &&
            catalogHost?.status === "online" &&
            effectiveExecutionMode === "local" && (
              <div className="flex min-w-0 flex-col gap-2">
                <label htmlFor="routing-task" className="text-xs font-medium text-muted-foreground">
                  Smart Routing · optional
                </label>
                <div className="flex flex-wrap gap-2">
                  <Input
                    id="routing-task"
                    className="min-w-0 flex-1 basis-48"
                    placeholder="Describe the task"
                    maxLength={4000}
                    value={task}
                    disabled={routing}
                    onKeyDown={(event) => {
                      if (event.key === "Enter") {
                        event.preventDefault();
                        if (!event.nativeEvent.isComposing) void recommend();
                      }
                    }}
                    onChange={(e) => {
                      setTask(e.target.value);
                      setSuggestion(null);
                    }}
                  />
                  <Button
                    type="button"
                    variant="outline"
                    disabled={!task.trim() || routing}
                    onClick={() => void recommend()}
                  >
                    {routing ? "Checking…" : "Recommend"}
                  </Button>
                </div>
                {suggestion && suggestion.hostId === catalogHost.host_id && (
                  <div
                    role="status"
                    className="rounded-md border p-3 text-sm [overflow-wrap:anywhere]"
                  >
                    <strong>
                      {
                        selectableAgents.find((entry) => entry.id === suggestion.agentId)
                          ?.display_name
                      }{" "}
                      · {suggestion.model}
                    </strong>
                    <p className="my-1 text-muted-foreground">{suggestion.reason}</p>
                    <Button
                      type="button"
                      size="sm"
                      variant="secondary"
                      onClick={() => {
                        setPickedAgentId(suggestion.agentId);
                        setHostId(suggestion.hostId);
                        setModelOverride(suggestion.model);
                        setReasoningEffort(DEFAULT_EFFORT_SENTINEL);
                        setSuggestion(null);
                      }}
                    >
                      Use suggestion
                    </Button>
                  </div>
                )}
              </div>
            )}

          {/* Target harness & execution mode */}
          <div className="flex flex-col gap-3">
            <div className="flex items-center justify-between gap-2">
              <span className="text-xs font-medium text-muted-foreground">Target harness</span>
              {fallback && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => {
                    setPickedAgentId(fallback.id);
                    setModelOverride(bot.fallback_model ?? "");
                    setReasoningEffort(DEFAULT_EFFORT_SENTINEL);
                  }}
                >
                  Use fallback · {fallback.display_name}
                </Button>
              )}
              <OnDemandExecutionPicker
                value={effectiveExecutionMode}
                onChange={(mode) => {
                  setExecutionMode(mode);
                  resetOverrides();
                }}
                eligibility={eligibility}
                testIdPrefix="bot-runtime-switch"
              />
            </div>

            <Select
              value={resolvedAgentId || undefined}
              onValueChange={(value) => {
                setPickedAgentId(value);
                resetOverrides();
              }}
            >
              <SelectTrigger className="w-full" data-testid="bot-runtime-switch-harness-select">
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

          <div className="grid gap-3 sm:grid-cols-2">
            <div className="flex min-w-0 flex-col gap-1.5">
              <span className="text-xs font-medium text-muted-foreground">Model override</span>
              <BotModelPicker
                value={modelOverride}
                onChange={changeModel}
                models={settings.models}
                message={settings.blockedReason ?? settings.catalogMessage}
              />
            </div>
            <div className="flex flex-col gap-1.5">
              <span className="text-xs font-medium text-muted-foreground">Reasoning effort</span>
              <Select value={reasoningEffort} onValueChange={setReasoningEffort}>
                <SelectTrigger className="w-full" data-testid="bot-runtime-switch-effort-select">
                  <SelectValue placeholder="Default" />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value={DEFAULT_EFFORT_SENTINEL}>Default</SelectItem>
                  {settings.efforts.map((option) => (
                    <SelectItem key={option.value} value={option.value}>
                      {option.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          </div>

          {/* Context transfer mode */}
          <div className="flex flex-col gap-2">
            <span className="text-xs font-medium text-muted-foreground">
              Context transfer{" "}
              {isCrossHarness ? "(recommended for harness switch)" : "(if relaunched)"}
            </span>
            <RadioGroup
              value={contextMode}
              onValueChange={(value) => setContextMode(value as "status" | "transcript")}
              className="grid gap-2"
            >
              <label className="flex cursor-pointer items-start gap-2.5 rounded-lg border border-border bg-card/50 p-2.5 transition-colors hover:bg-muted/40">
                <RadioGroupItem value="status" id="bot-switch-context-status" className="mt-0.5" />
                <span className="flex flex-col gap-0.5">
                  <span className="text-xs font-medium text-foreground">Latest status</span>
                  <span className="text-[11px] leading-snug text-muted-foreground">
                    Compact recap of current goal, decisions, and next steps. Fast and low token
                    usage.
                  </span>
                </span>
              </label>
              <label className="flex cursor-pointer items-start gap-2.5 rounded-lg border border-border bg-card/50 p-2.5 transition-colors hover:bg-muted/40">
                <RadioGroupItem
                  value="transcript"
                  id="bot-switch-context-transcript"
                  className="mt-0.5"
                />
                <span className="flex flex-col gap-0.5">
                  <span className="text-xs font-medium text-foreground">
                    Full transcript context
                  </span>
                  <span className="text-[11px] leading-snug text-muted-foreground">
                    Carries bounded recent conversation history into the new runtime.
                  </span>
                </span>
              </label>
            </RadioGroup>
          </div>

          {isCrossHarness && effectiveExecutionMode !== "cloud" && onlineHosts.length > 0 && (
            <div className="grid gap-3 sm:grid-cols-2">
              <div className="flex flex-col gap-1.5">
                <span className="text-xs font-medium text-muted-foreground">Host</span>
                <Select
                  value={catalogHost?.host_id}
                  onValueChange={(id) => {
                    setHostId(id);
                    resetOverrides();
                  }}
                >
                  <SelectTrigger className="w-full" data-testid="bot-runtime-switch-host-select">
                    <SelectValue placeholder="Default host" />
                  </SelectTrigger>
                  <SelectContent>
                    {onlineHosts.map((host) => (
                      <SelectItem key={host.host_id} value={host.host_id}>
                        {host.name}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <label className="flex flex-col gap-1.5">
                <span className="text-xs font-medium text-muted-foreground">Workspace</span>
                <Input
                  value={workspace}
                  onChange={(e) => setWorkspace(e.target.value)}
                  placeholder="/path/to/repo"
                  data-testid="bot-runtime-switch-workspace-input"
                />
              </label>
            </div>
          )}

          {transferResult?.transfer && (
            <BotHandoffTransferPanel
              botId={bot.id}
              transfer={transferResult.transfer}
              testIdPrefix="bot-runtime-switch"
              onClose={() => {
                setTransferResult(null);
                onOpenChange(false);
              }}
              onBeforeRetry={async () => {
                if (
                  transferResult.session &&
                  !transferResult.session.runner_id &&
                  transferResult.session.host_id
                ) {
                  await launchBotRunner(transferResult.session_id, transferResult.session);
                }
              }}
              onResult={(updated: BotHandoffTransferPanelResult) => {
                if (!("bot" in updated)) return;
                setTransferResult((previous) => {
                  if (!previous) return previous;
                  const merged: SwitchBotRuntimeResult = {
                    ...previous,
                    ...updated,
                    bot: updated.bot ?? previous.bot,
                    session: updated.session ?? previous.session,
                    session_id: updated.session_id ?? previous.session_id,
                    handoff_prompt: updated.handoff_prompt ?? previous.handoff_prompt,
                    exchange: updated.exchange ?? previous.exchange,
                    transfer: updated.transfer,
                    transfer_id: updated.transfer_id,
                    transfer_status: updated.transfer_status,
                  };
                  return merged;
                });
                if (updated.transfer_status === "promoted" && transferResult) {
                  toast.success(`Switched ${bot.name} to the new runtime.`);
                  onSwitched?.({
                    ...transferResult,
                    ...updated,
                    session: updated.session ?? transferResult.session,
                    session_id: updated.session_id ?? transferResult.session_id,
                    transfer: updated.transfer,
                  });
                } else if (updated.transfer_status === "returned") {
                  toast.info("Returned to the original Home Chat.");
                }
              }}
            />
          )}

          {error && (
            <p
              role="alert"
              data-testid="bot-runtime-switch-error"
              className="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
            >
              {error}
            </p>
          )}

          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => onOpenChange(false)}
              disabled={submitting}
            >
              Cancel
            </Button>
            <Button type="submit" loading={submitting} data-testid="bot-runtime-switch-submit">
              {isCrossHarness ? "Switch harness" : "Apply runtime"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
