import { type FormEvent, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { CircleAlertIcon, Loader2Icon, SwordsIcon } from "lucide-react";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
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
import { Textarea } from "@/components/ui/textarea";
import { useAvailableAgents, type AvailableAgent } from "@/hooks/useAvailableAgents";
import { selectableSessionAgents } from "@/lib/agentGrouping";
import { nativeCodingAgentForAvailableAgent } from "@/lib/nativeCodingAgents";
import { Link, useNavigate } from "@/lib/routing";
import { conversationRowFromSession, insertCreatedRowIntoCaches } from "@/lib/sessionListCache";
import { USER_SESSION_TITLE_MAX_CHARS } from "@/lib/sessionTitles";
import { createSession, postEvent } from "@/lib/sessionsApi";
import type { Session, SessionEventInput } from "@/lib/types";
import { cn } from "@/lib/utils";

/** Session label grouping parallel runs launched from the same race. */
export const RACE_GROUP_LABEL = "omnigent.race_group";

const MAX_DEFAULT_SELECTION = 3;

const PREFERRED_HARNESS_MATCHERS: readonly ((agent: AvailableAgent) => boolean)[] = [
  (agent) => {
    const native = nativeCodingAgentForAvailableAgent(agent);
    if (native?.key === "codex") return true;
    const text = `${agent.name} ${agent.display_name} ${agent.harness ?? ""}`.toLowerCase();
    return text.includes("codex");
  },
  (agent) => {
    const native = nativeCodingAgentForAvailableAgent(agent);
    if (native?.key === "claude") return true;
    const text = `${agent.name} ${agent.display_name} ${agent.harness ?? ""}`.toLowerCase();
    return text.includes("claude");
  },
  (agent) => {
    const text = `${agent.name} ${agent.display_name} ${agent.harness ?? ""}`.toLowerCase();
    return text.includes("antigravity");
  },
];

/**
 * Pick up to 3 common harnesses to pre-select (Codex, Claude Code, Antigravity).
 * If fewer than 2 preferred harnesses exist, fill from the remaining list up to 3.
 */
export function selectDefaultRaceAgentIds(agents: readonly AvailableAgent[]): string[] {
  const chosen: string[] = [];
  const chosenSet = new Set<string>();

  for (const matches of PREFERRED_HARNESS_MATCHERS) {
    if (chosen.length >= MAX_DEFAULT_SELECTION) break;
    const match = agents.find((agent) => !chosenSet.has(agent.id) && matches(agent));
    if (match) {
      chosen.push(match.id);
      chosenSet.add(match.id);
    }
  }

  if (chosen.length < 2) {
    for (const agent of agents) {
      if (chosen.length >= Math.min(MAX_DEFAULT_SELECTION, agents.length)) break;
      if (chosenSet.has(agent.id)) continue;
      chosen.push(agent.id);
      chosenSet.add(agent.id);
    }
  }

  return chosen;
}

function createRaceGroupId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `race-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

function raceSessionTitle(prompt: string, agentLabel: string): string {
  const compact = prompt.replace(/\s+/g, " ").trim();
  const snippet = compact.length > 48 ? `${compact.slice(0, 47).trimEnd()}…` : compact;
  const title = `${snippet} · ${agentLabel}`;
  return title.length > USER_SESSION_TITLE_MAX_CHARS
    ? `${title.slice(0, USER_SESSION_TITLE_MAX_CHARS - 1).trimEnd()}…`
    : title;
}

interface RaceFailure {
  agentId: string;
  agentName: string;
  message: string;
}

export interface RaceHarnessesDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

export function RaceHarnessesDialog({ open, onOpenChange }: RaceHarnessesDialogProps) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const {
    data: rawAvailableAgents = [],
    isLoading,
    isError,
    refetch,
  } = useAvailableAgents({
    enabled: open,
  });
  const availableAgents = useMemo(
    () => selectableSessionAgents(rawAvailableAgents),
    [rawAvailableAgents],
  );

  const [prompt, setPrompt] = useState("");
  const [workspace, setWorkspace] = useState("");
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const [failures, setFailures] = useState<RaceFailure[]>([]);
  const [createdSessions, setCreatedSessions] = useState<Session[]>([]);
  const didInitSelectionRef = useRef(false);

  // Reset form state when the dialog closes.
  useEffect(() => {
    if (!open) {
      didInitSelectionRef.current = false;
      setPrompt("");
      setWorkspace("");
      setSelectedIds([]);
      setFailures([]);
      setCreatedSessions([]);
      setSubmitting(false);
    }
  }, [open]);

  // Pre-select up to 3 common harnesses once agents load.
  useEffect(() => {
    if (!open || didInitSelectionRef.current || availableAgents.length === 0) return;
    didInitSelectionRef.current = true;
    setSelectedIds(selectDefaultRaceAgentIds(availableAgents));
  }, [open, availableAgents]);

  const selectedSet = useMemo(() => new Set(selectedIds), [selectedIds]);
  const selectedAgents = useMemo(
    () => availableAgents.filter((agent) => selectedSet.has(agent.id)),
    [availableAgents, selectedSet],
  );

  const canSubmit = prompt.trim().length > 0 && selectedAgents.length >= 2 && !submitting;

  const toggleAgent = (agentId: string) => {
    setSelectedIds((prev) =>
      prev.includes(agentId) ? prev.filter((id) => id !== agentId) : [...prev, agentId],
    );
  };

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmedPrompt = prompt.trim();
    if (!trimmedPrompt || selectedAgents.length < 2 || submitting) return;

    setSubmitting(true);
    setFailures([]);
    setCreatedSessions([]);

    const raceGroupId = createRaceGroupId();
    const trimmedWorkspace = workspace.trim();
    const messageEvent: SessionEventInput = {
      type: "message",
      data: {
        role: "user",
        content: [{ type: "input_text", text: trimmedPrompt }],
      },
    };

    const results = await Promise.allSettled(
      selectedAgents.map(async (agent) => {
        const session = await createSession(agent.id, [], {
          title: raceSessionTitle(trimmedPrompt, agent.display_name),
          ...(trimmedWorkspace ? { workspace: trimmedWorkspace } : {}),
          labels: {
            [RACE_GROUP_LABEL]: raceGroupId,
          },
        });
        insertCreatedRowIntoCaches(queryClient, conversationRowFromSession(session));
        await postEvent(session.id, messageEvent, { holdWhenHostOffline: true });
        return session;
      }),
    );

    const nextCreatedSessions: Session[] = [];
    const nextFailures: RaceFailure[] = [];

    results.forEach((result, index) => {
      const agent = selectedAgents[index]!;
      if (result.status === "fulfilled") {
        nextCreatedSessions.push(result.value);
      } else {
        const reason =
          result.reason instanceof Error
            ? result.reason.message
            : "Failed to start session for this harness.";
        nextFailures.push({
          agentId: agent.id,
          agentName: agent.display_name,
          message: reason,
        });
      }
    });

    setSubmitting(false);
    setCreatedSessions(nextCreatedSessions);

    if (nextCreatedSessions.length > 0) {
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
    }

    if (nextFailures.length > 0) {
      setFailures(nextFailures);
      return;
    }

    const firstCreated = nextCreatedSessions[0];
    if (firstCreated) {
      navigate(`/c/${firstCreated.id}`);
    }

    onOpenChange(false);
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(nextOpen) => {
        if (!submitting) onOpenChange(nextOpen);
      }}
    >
      <DialogContent className="max-w-lg" data-testid="race-harnesses-dialog">
        <form onSubmit={(e) => void handleSubmit(e)} className="flex flex-col gap-4">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <SwordsIcon className="size-4 text-muted-foreground" aria-hidden="true" />
              Race agents
            </DialogTitle>
            <DialogDescription>
              Run the same prompt in parallel across multiple harnesses. Sessions open as top-level
              runs labeled with a shared race group.
            </DialogDescription>
          </DialogHeader>

          <div className="flex flex-col gap-1.5">
            <label htmlFor="race-prompt-input" className="text-ui font-medium text-foreground">
              Prompt
            </label>
            <Textarea
              id="race-prompt-input"
              data-testid="race-prompt-input"
              value={prompt}
              onChange={(e) => setPrompt(e.target.value)}
              placeholder="Describe the task every selected harness should tackle…"
              rows={4}
              disabled={submitting}
              className="min-h-24 resize-y"
            />
          </div>

          <div className="flex flex-col gap-1.5">
            <div className="flex items-center justify-between gap-2">
              <span className="text-ui font-medium text-foreground">Harnesses</span>
              <span className="text-xs text-muted-foreground">
                Select at least 2 ({selectedAgents.length} selected)
              </span>
            </div>

            {isLoading && availableAgents.length === 0 ? (
              <div className="flex items-center gap-2 rounded-lg border border-border px-3 py-4 text-ui text-muted-foreground">
                <Loader2Icon className="size-4 animate-spin" aria-hidden="true" />
                Loading harnesses…
              </div>
            ) : isError && availableAgents.length === 0 ? (
              <div
                role="alert"
                className="flex items-center justify-between gap-2 rounded-lg border border-destructive/40 bg-destructive/5 px-3 py-2.5 text-ui text-destructive"
              >
                <span>Couldn&apos;t load available harnesses.</span>
                <Button type="button" variant="outline" size="sm" onClick={() => void refetch()}>
                  Retry
                </Button>
              </div>
            ) : (
              <div
                role="group"
                aria-label="Harnesses"
                className="grid max-h-56 grid-cols-1 gap-1.5 overflow-y-auto sm:grid-cols-2"
              >
                {availableAgents.map((agent) => {
                  const checked = selectedSet.has(agent.id);
                  const subtitle =
                    agent.harness &&
                    agent.harness.toLowerCase() !== agent.display_name.toLowerCase()
                      ? agent.harness
                      : null;
                  return (
                    <label
                      key={agent.id}
                      data-testid={`race-agent-${agent.id}`}
                      className={cn(
                        "flex cursor-pointer items-center gap-2.5 rounded-lg border px-2.5 py-2 transition-colors",
                        checked
                          ? "border-primary/50 bg-accent/60 text-foreground"
                          : "border-border bg-background text-foreground hover:bg-muted/50",
                        submitting && "pointer-events-none opacity-60",
                      )}
                    >
                      <Checkbox
                        checked={checked}
                        disabled={submitting}
                        aria-label={agent.display_name}
                        onCheckedChange={() => toggleAgent(agent.id)}
                      />
                      <ComposerAgentIcon agent={agent} className="size-4 shrink-0" />
                      <span className="flex min-w-0 flex-1 flex-col">
                        <span className="truncate text-ui font-medium">{agent.display_name}</span>
                        {subtitle && (
                          <span className="truncate text-[11px] text-muted-foreground">
                            {subtitle}
                          </span>
                        )}
                      </span>
                    </label>
                  );
                })}
              </div>
            )}
          </div>

          <div className="flex flex-col gap-1.5">
            <label htmlFor="race-workspace-input" className="text-ui font-medium text-foreground">
              Workspace path <span className="font-normal text-muted-foreground">(optional)</span>
            </label>
            <Input
              id="race-workspace-input"
              data-testid="race-workspace-input"
              value={workspace}
              onChange={(e) => setWorkspace(e.target.value)}
              placeholder="/path/to/repo"
              disabled={submitting}
            />
          </div>

          {failures.length > 0 && (
            <div
              role="alert"
              data-testid="race-failures"
              className="flex flex-col gap-2 rounded-lg border border-destructive/40 bg-destructive/5 px-3 py-2.5 text-ui text-destructive"
            >
              <div className="flex items-center gap-1.5 font-medium">
                <CircleAlertIcon className="size-4 shrink-0" aria-hidden="true" />
                <span>
                  {createdSessions.length > 0
                    ? `Started ${createdSessions.length} session${createdSessions.length === 1 ? "" : "s"}, but ${failures.length} failed:`
                    : `Couldn't start ${failures.length} selected harness${failures.length === 1 ? "" : "es"}:`}
                </span>
              </div>
              <ul className="ml-5 list-disc space-y-0.5 text-xs">
                {failures.map((failure) => (
                  <li key={failure.agentId}>
                    <span className="font-medium">{failure.agentName}:</span> {failure.message}
                  </li>
                ))}
              </ul>
              {createdSessions.length > 0 && (
                <div className="flex flex-col gap-1 border-t border-destructive/20 pt-2 text-xs text-foreground">
                  <span className="font-medium">Open started sessions:</span>
                  <ul className="ml-5 list-disc space-y-0.5">
                    {createdSessions.map((session) => (
                      <li key={session.id}>
                        <Link
                          to={`/c/${session.id}`}
                          onClick={() => onOpenChange(false)}
                          className="underline underline-offset-2 hover:text-primary"
                        >
                          {session.title || session.id}
                        </Link>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}

          <DialogFooter className="border-t-0 bg-transparent px-0 pb-0">
            <Button
              type="button"
              variant="outline"
              disabled={submitting}
              onClick={() => onOpenChange(false)}
            >
              Cancel
            </Button>
            <Button type="submit" data-testid="race-submit" disabled={!canSubmit}>
              {submitting && <Loader2Icon className="size-4 animate-spin" aria-hidden="true" />}
              {submitting ? "Starting race…" : `Start race (${selectedAgents.length})`}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
