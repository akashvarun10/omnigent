import { BotModelPicker } from "@/components/bots/BotModelPicker";
import { useScheduledHarnessSettings } from "@/components/scheduled/useScheduledHarnessSettings";
import { useHosts } from "@/hooks/useHosts";
import { type FormEvent, useEffect, useMemo, useState } from "react";
import { ShuffleIcon, SparklesIcon } from "lucide-react";
import { toast } from "sonner";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { CLAUDE_NATIVE_EFFORTS, PI_NATIVE_EFFORTS } from "@/components/HarnessConfigControls";
import { BOT_AVATAR_PRESETS, BotAvatar } from "@/components/bots/BotAvatar";
import { OnDemandExecutionPicker } from "@/components/composer/OnDemandExecutionPicker";
import { Badge } from "@/components/ui/badge";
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
import { Textarea } from "@/components/ui/textarea";
import { useAvailableAgents, type AvailableAgent } from "@/hooks/useAvailableAgents";
import { useBots, useBotTemplates, useCreateBot } from "@/hooks/useBots";
import { useProjects } from "@/hooks/useConversations";
import { selectableSessionAgents } from "@/lib/agentGrouping";
import type { BotExecutionMode, BotSummary, BotTemplate } from "@/lib/botsApi";
import { nativeCodingAgentForAvailableAgent } from "@/lib/nativeCodingAgents";
import {
  getOnDemandExecutionEligibility,
  type OnDemandExecutionMode,
} from "@/lib/onDemandExecution";
import { useNavigate } from "@/lib/routing";
import { cn } from "@/lib/utils";

const DEFAULT_EFFORT_SENTINEL = "__default__";

function effortOptionsForHarness(harness: string | null | undefined) {
  if (harness === "pi-native" || harness === "pi") return PI_NATIVE_EFFORTS;
  return CLAUDE_NATIVE_EFFORTS;
}

export interface CreateBotDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onCreated?: (bot: BotSummary) => void;
  navigateOnCreate?: boolean;
  defaultProjectIds?: string[];
}

export function CreateBotDialog({
  open,
  onOpenChange,
  onCreated,
  navigateOnCreate = true,
  defaultProjectIds,
}: CreateBotDialogProps) {
  const navigate = useNavigate();
  const createBotMutation = useCreateBot();
  const { data: templates } = useBotTemplates(open);
  const { data: roleSources } = useBots({ enabled: open });
  const { data: agents } = useAvailableAgents({ enabled: open });
  const { data: projects } = useProjects({ enabled: open });

  const selectableAgents = useMemo(() => selectableSessionAgents(agents ?? []), [agents]);

  const [selectedTemplateId, setSelectedTemplateId] = useState<string>("blank");
  const [name, setName] = useState("");
  const [title, setTitle] = useState("");
  const [avatarSeed, setAvatarSeed] = useState<string>(BOT_AVATAR_PRESETS[0]!.id);
  const [instructions, setInstructions] = useState("");
  const [selectedAgentId, setSelectedAgentId] = useState<string>("");
  const [modelOverride, setModelOverride] = useState("");
  const [reasoningEffort, setReasoningEffort] = useState<string>(DEFAULT_EFFORT_SENTINEL);
  const [executionMode, setExecutionMode] = useState<OnDemandExecutionMode>("local");
  const [linkedProjectIds, setLinkedProjectIds] = useState<string[]>(defaultProjectIds ?? []);
  const [maxHopDepth, setMaxHopDepth] = useState<number>(2);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setError(null);
    if (defaultProjectIds && defaultProjectIds.length > 0 && linkedProjectIds.length === 0) {
      setLinkedProjectIds(defaultProjectIds);
    }
  }, [open, defaultProjectIds, linkedProjectIds.length]);

  const resolvedAgentId = selectedAgentId || selectableAgents[0]?.id || "";
  const selectedAgent = useMemo<AvailableAgent | null>(
    () => selectableAgents.find((agent) => agent.id === resolvedAgentId) ?? null,
    [selectableAgents, resolvedAgentId],
  );
  const selectedHarness = useMemo(
    () =>
      nativeCodingAgentForAvailableAgent(selectedAgent)?.harness ?? selectedAgent?.harness ?? null,
    [selectedAgent],
  );
  const eligibility = useMemo(
    () =>
      getOnDemandExecutionEligibility({
        harness: selectedHarness,
        agentName: selectedAgent?.name,
      }),
    [selectedHarness, selectedAgent?.name],
  );
  const effectiveExecutionMode: BotExecutionMode = eligibility.eligible ? executionMode : "local";
  const { data: hosts } = useHosts({ enabled: open });
  const settings = useScheduledHarnessSettings(
    selectedAgent ?? undefined,
    hosts?.find((h) => h.status === "online"),
    effectiveExecutionMode === "cloud",
    modelOverride,
    open,
  );
  const effortOptions = useMemo(() => effortOptionsForHarness(selectedHarness), [selectedHarness]);

  function resetForm(): void {
    setSelectedTemplateId("blank");
    setName("");
    setTitle("");
    setAvatarSeed(BOT_AVATAR_PRESETS[0]!.id);
    setInstructions("");
    setSelectedAgentId("");
    setModelOverride("");
    setReasoningEffort(DEFAULT_EFFORT_SENTINEL);
    setExecutionMode("local");
    setLinkedProjectIds(defaultProjectIds ?? []);
    setMaxHopDepth(2);
    setError(null);
  }

  function applyTemplate(template: BotTemplate | null): void {
    setError(null);
    if (!template) {
      setSelectedTemplateId("blank");
      setTitle("");
      setInstructions("");
      setModelOverride("");
      setReasoningEffort(DEFAULT_EFFORT_SENTINEL);
      setExecutionMode("local");
      setMaxHopDepth(2);
      return;
    }
    setSelectedTemplateId(template.id);
    if (!name.trim()) setName(template.name);
    setTitle(template.title);
    setAvatarSeed(template.avatar_seed || BOT_AVATAR_PRESETS[0]!.id);
    setInstructions(template.instructions);
  }

  function shuffleAvatar(): void {
    const currentIndex = BOT_AVATAR_PRESETS.findIndex((preset) => preset.id === avatarSeed);
    const nextIndex =
      (Math.max(0, currentIndex) +
        1 +
        Math.floor(Math.random() * (BOT_AVATAR_PRESETS.length - 1))) %
      BOT_AVATAR_PRESETS.length;
    setAvatarSeed(BOT_AVATAR_PRESETS[nextIndex]!.id);
  }

  function toggleProject(projectId: string, checked: boolean): void {
    setLinkedProjectIds((prev) => {
      if (checked) {
        return prev.includes(projectId) ? prev : [...prev, projectId];
      }
      return prev.filter((id) => id !== projectId);
    });
  }

  async function handleSubmit(event: FormEvent): Promise<void> {
    event.preventDefault();
    const trimmedName = name.trim();
    if (!trimmedName) {
      setError("Give your bot a name.");
      return;
    }
    setError(null);
    try {
      const created = await createBotMutation.mutateAsync({
        name: trimmedName,
        title: title.trim() || null,
        template_id: selectedTemplateId !== "blank" ? selectedTemplateId : null,
        avatar_seed: avatarSeed,
        instructions: instructions.trim(),
        default_agent_id: selectedAgent?.id ?? null,
        default_harness: selectedHarness,
        default_model: modelOverride.trim() || null,
        default_reasoning_effort:
          reasoningEffort !== DEFAULT_EFFORT_SENTINEL ? reasoningEffort : null,
        execution_mode: effectiveExecutionMode,
        linked_project_ids: linkedProjectIds,
        max_hop_depth: maxHopDepth,
      });
      toast.success(`Created ${created.name}`);
      onCreated?.(created);
      resetForm();
      onOpenChange(false);
      if (navigateOnCreate) {
        navigate(`/bots/${created.id}`);
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : "Could not create bot.";
      setError(message);
    }
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(nextOpen) => {
        if (!nextOpen) setError(null);
        onOpenChange(nextOpen);
      }}
    >
      <DialogContent
        data-testid="create-bot-dialog"
        className="flex max-h-[92vh] flex-col gap-0 overflow-hidden sm:max-w-xl"
      >
        <DialogHeader className="shrink-0 pb-3">
          <DialogTitle className="flex items-center gap-2">
            <SparklesIcon aria-hidden="true" className="size-4 text-brand-accent" />
            New bot
          </DialogTitle>
          <DialogDescription>
            Create a persistent specialist with its own avatar, standing instructions, memory, and
            default runtime.
          </DialogDescription>
        </DialogHeader>

        <form
          onSubmit={(e) => void handleSubmit(e)}
          className="flex min-h-0 flex-1 flex-col gap-3 overflow-hidden"
        >
          <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto pr-1 [scrollbar-width:thin]">
            {roleSources && roleSources.length > 0 && (
              <div className="space-y-1">
                <select
                  className="w-full rounded-lg border bg-background p-2 text-sm"
                  aria-label="Copy role from bot"
                  value=""
                  onChange={(event) => {
                    const source = roleSources.find((b) => b.id === event.target.value);
                    if (!source) return;
                    setSelectedTemplateId("blank");
                    setName(source.name.slice(0, 115) + " copy");
                    setTitle(source.title);
                    setInstructions(source.instructions);
                    setAvatarSeed(source.avatar_seed);
                    setSelectedAgentId(source.default_agent_id ?? "");
                    setModelOverride(source.default_model ?? "");
                    setReasoningEffort(source.default_reasoning_effort ?? DEFAULT_EFFORT_SENTINEL);
                    setExecutionMode(source.execution_mode);
                    setMaxHopDepth(source.max_hop_depth);
                  }}
                >
                  <option value="">Copy role from an existing bot…</option>
                  {roleSources.map((b) => (
                    <option key={b.id} value={b.id}>
                      {b.name}
                    </option>
                  ))}
                </select>
                <p className="text-xs text-muted-foreground">
                  Copies role and runtime settings only. Memory, access, policies and connections
                  stay separate.
                </p>
              </div>
            )}
            {/* Role template strip */}
            <div className="flex flex-col gap-1.5">
              <span className="text-xs font-medium text-muted-foreground">Start from template</span>
              <div className="flex gap-1.5 overflow-x-auto pb-1">
                <button
                  type="button"
                  onClick={() => applyTemplate(null)}
                  data-testid="create-bot-template-blank"
                  className={cn(
                    "shrink-0 cursor-pointer rounded-lg border px-2.5 py-1.5 text-left text-xs transition-colors outline-none focus-visible:ring-2 focus-visible:ring-ring",
                    selectedTemplateId === "blank"
                      ? "border-brand-accent/60 bg-brand-accent/10 text-foreground"
                      : "border-border bg-card text-muted-foreground hover:bg-muted/60 hover:text-foreground",
                  )}
                >
                  <div className="font-medium text-foreground">Blank</div>
                  <div className="text-[11px] text-muted-foreground">Custom setup</div>
                </button>
                {(templates ?? []).map((template) => {
                  const active = selectedTemplateId === template.id;
                  return (
                    <button
                      key={template.id}
                      type="button"
                      onClick={() => applyTemplate(template)}
                      data-testid={`create-bot-template-${template.id}`}
                      className={cn(
                        "flex shrink-0 cursor-pointer items-center gap-2 rounded-lg border px-2.5 py-1.5 text-left text-xs transition-colors outline-none focus-visible:ring-2 focus-visible:ring-ring",
                        active
                          ? "border-brand-accent/60 bg-brand-accent/10 text-foreground"
                          : "border-border bg-card text-muted-foreground hover:bg-muted/60 hover:text-foreground",
                      )}
                    >
                      <BotAvatar
                        seed={template.avatar_seed}
                        name={template.name}
                        size={22}
                        showHarnessBadge={false}
                        showStatusDot={false}
                      />
                      <span className="min-w-0">
                        <span className="block font-medium text-foreground">{template.name}</span>
                        <span className="block max-w-36 truncate text-[11px] text-muted-foreground">
                          {template.title || template.description}
                        </span>
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>

            {/* Live avatar preview & preset picker */}
            <div className="flex items-start gap-4 rounded-xl border border-border bg-card/60 p-3">
              <div className="flex shrink-0 flex-col items-center gap-2">
                <BotAvatar
                  seed={avatarSeed}
                  name={name.trim() || "New bot"}
                  harness={selectedHarness}
                  agentName={selectedAgent?.name}
                  status="idle"
                  size={56}
                />
                <Button
                  type="button"
                  variant="outline"
                  size="xs"
                  onClick={shuffleAvatar}
                  data-testid="create-bot-shuffle-avatar"
                >
                  <ShuffleIcon aria-hidden="true" className="size-3" />
                  Shuffle
                </Button>
              </div>
              <div className="grid min-w-0 flex-1 grid-cols-6 gap-1.5 sm:grid-cols-9">
                {BOT_AVATAR_PRESETS.map((preset) => {
                  const selected = preset.id === avatarSeed;
                  return (
                    <button
                      key={preset.id}
                      type="button"
                      aria-label={`Choose ${preset.label} avatar`}
                      aria-pressed={selected}
                      onClick={() => setAvatarSeed(preset.id)}
                      className={cn(
                        "flex size-8 cursor-pointer items-center justify-center rounded-lg border p-0.5 transition-colors outline-none focus-visible:ring-2 focus-visible:ring-ring",
                        selected
                          ? "border-brand-accent bg-brand-accent/10"
                          : "border-transparent hover:border-border hover:bg-muted/60",
                      )}
                    >
                      <BotAvatar
                        seed={preset.id}
                        name={preset.label}
                        size={24}
                        showHarnessBadge={false}
                        showStatusDot={false}
                      />
                    </button>
                  );
                })}
              </div>
            </div>

            {/* Identity */}
            <div className="grid gap-3 sm:grid-cols-2">
              <label className="flex flex-col gap-1.5">
                <span className="text-xs font-medium text-muted-foreground">Name</span>
                <Input
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="e.g. Reviewer"
                  data-testid="create-bot-name-input"
                  autoFocus
                />
              </label>
              <label className="flex flex-col gap-1.5">
                <span className="text-xs font-medium text-muted-foreground">Title / Role</span>
                <Input
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                  placeholder="e.g. Code review & architecture"
                  data-testid="create-bot-title-input"
                />
              </label>
            </div>

            {/* Standing instructions */}
            <label className="flex flex-col gap-1.5">
              <span className="text-xs font-medium text-muted-foreground">
                Standing instructions
              </span>
              <Textarea
                value={instructions}
                onChange={(e) => setInstructions(e.target.value)}
                placeholder="Define responsibilities, tone, guardrails, and how this bot collaborates with peers."
                rows={3}
                data-testid="create-bot-instructions-input"
              />
            </label>

            {/* Runtime defaults */}
            <div className="flex flex-col gap-3 rounded-xl border border-border bg-card/40 p-3">
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs font-medium text-foreground">Default runtime</span>
                <OnDemandExecutionPicker
                  value={effectiveExecutionMode}
                  onChange={setExecutionMode}
                  eligibility={eligibility}
                  testIdPrefix="create-bot"
                />
              </div>

              <div className="grid gap-3 sm:grid-cols-3">
                <div className="flex flex-col gap-1.5">
                  <span className="text-xs font-medium text-muted-foreground">Harness</span>
                  <Select
                    value={resolvedAgentId || undefined}
                    onValueChange={(value) => {
                      setSelectedAgentId(value);
                      setModelOverride("");
                      setReasoningEffort(DEFAULT_EFFORT_SENTINEL);
                    }}
                  >
                    <SelectTrigger className="w-full" data-testid="create-bot-harness-select">
                      <SelectValue placeholder="Select harness" />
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
                  <span className="text-xs font-medium text-muted-foreground">Model override</span>
                  <BotModelPicker
                    value={modelOverride}
                    onChange={setModelOverride}
                    models={settings.models}
                    message={settings.blockedReason ?? settings.catalogMessage}
                  />
                </label>

                <div className="flex flex-col gap-1.5">
                  <span className="text-xs font-medium text-muted-foreground">
                    Reasoning effort
                  </span>
                  <Select value={reasoningEffort} onValueChange={setReasoningEffort}>
                    <SelectTrigger className="w-full" data-testid="create-bot-effort-select">
                      <SelectValue placeholder="Default" />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value={DEFAULT_EFFORT_SENTINEL}>Default</SelectItem>
                      {effortOptions.map((option) => (
                        <SelectItem key={option.value} value={option.value}>
                          {option.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
              </div>
            </div>

            {/* Linked projects */}
            {(projects ?? []).length > 0 && (
              <div className="flex flex-col gap-2">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-medium text-muted-foreground">Linked projects</span>
                  {linkedProjectIds.length > 0 && (
                    <Badge variant="secondary" className="h-4 px-1.5 text-[11px]">
                      {linkedProjectIds.length} selected
                    </Badge>
                  )}
                </div>
                <div className="grid max-h-36 gap-1.5 overflow-y-auto rounded-lg border border-border bg-card/40 p-2 sm:grid-cols-2">
                  {(projects ?? []).map((project) => {
                    const checked = linkedProjectIds.includes(project.id);
                    return (
                      <label
                        key={project.id}
                        className="flex cursor-pointer items-center gap-2 rounded-md px-2 py-1 text-xs transition-colors hover:bg-muted/60"
                      >
                        <Checkbox
                          checked={checked}
                          onCheckedChange={(value) => toggleProject(project.id, value === true)}
                        />
                        <span className="truncate text-foreground">
                          {project.icon ? `${project.icon} ` : ""}
                          {project.name}
                        </span>
                      </label>
                    );
                  })}
                </div>
              </div>
            )}
          </div>

          {error && (
            <p
              role="alert"
              data-testid="create-bot-error"
              className="shrink-0 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
            >
              {error}
            </p>
          )}

          <DialogFooter className="shrink-0 border-t border-border/60 pt-3">
            <Button
              type="button"
              variant="outline"
              onClick={() => onOpenChange(false)}
              disabled={createBotMutation.isPending}
            >
              Cancel
            </Button>
            <Button
              type="submit"
              loading={createBotMutation.isPending}
              data-testid="create-bot-submit"
            >
              Create bot
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
