import { useState, type FormEvent } from "react";
import { FolderGit2, ListTree, Hammer, ScanEye, Play } from "lucide-react";
import { BotAvatar } from "@/components/bots/BotAvatar";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { useBots } from "@/hooks/useBots";
import { useProjects, useProjectConfig } from "@/hooks/useConversations";
import { useHosts } from "@/hooks/useHosts";
import type { CreateSwarmRunPayload, SwarmNodeSpecInput } from "@/lib/swarmApi";

const selectStyle =
  "h-9 w-full min-w-0 rounded-md border border-input bg-background px-2 text-sm text-foreground";
const field = "flex min-w-0 flex-col gap-1.5 text-xs font-medium";
const letters = ["A", "B", "C", "D"];

export function SwarmComposer({
  enabled,
  busy,
  onStart,
}: {
  enabled: boolean;
  busy: boolean;
  onStart: (payload: CreateSwarmRunPayload) => Promise<void>;
}) {
  const [goal, setGoal] = useState("");
  const [project, setProject] = useState("");
  const [host, setHost] = useState("");
  const [path, setPath] = useState("");
  const [count, setCount] = useState(2);
  const [parallel, setParallel] = useState(2);
  const [approval, setApproval] = useState(false);
  const [assignments, setAssignments] = useState<Record<string, string>>({});
  const [error, setError] = useState("");
  const projects = useProjects({ enabled });
  const config = useProjectConfig(project || null);
  const bots = useBots({ enabled });
  const hosts = useHosts({ enabled: enabled && !!project });
  const online = (hosts.data ?? []).filter((h) => h.status === "online");
  const hostId = config.data?.host_id || host || (online.length === 1 ? online[0]?.host_id : "");
  const workspace = config.data?.workspace || path.trim();
  const roster = bots.data ?? [];
  const fallback = roster.find((b) => b.is_primary)?.id;
  const workers = letters
    .slice(0, count)
    .map((letter) => ({ id: "worker-" + letter.toLowerCase(), label: "Worker " + letter }));
  const team = [
    { id: "planner", label: "Planner" },
    ...workers,
    { id: "reviewer", label: "Reviewer" },
  ];
  function assigned(id: string) {
    const role = id.startsWith("worker-") ? "worker" : id;
    return assignments[id] ?? roster.find((bot) => bot.slug === role)?.id ?? fallback ?? "";
  }
  const unavailable = team.some(({ id }) => !roster.some((bot) => bot.id === assigned(id)));
  const targetError = !project
    ? ""
    : config.isError || !projects.data?.some((p) => p.id === project)
      ? "Project unavailable. Choose another project."
      : config.isLoading
        ? "Loading project…"
        : config.data?.host_type === "managed"
          ? "Choose a connected-host project for isolated worktrees."
          : !online.some((h) => h.host_id === hostId)
            ? "Choose an online host or reconnect the project host."
            : !workspace || !/^(?:\/|[a-z]:[\\/]|\\\\)/i.test(workspace)
              ? "Enter the absolute path to a Git repository."
              : "";
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || targetError || unavailable || !goal.trim()) return;
    const form = new FormData(event.currentTarget);
    const shared = {
      timeout_seconds: Number(form.get("minutes")) * 60,
      max_retries: Number(form.get("retries")),
      permissions: ["read", "artifacts"],
      ...(project ? { host_id: hostId, workspace } : {}),
    };
    const task = goal.trim();
    const nodes: SwarmNodeSpecInput[] = [
      {
        ...shared,
        id: "planner",
        role: "planner",
        name: "Planner",
        bot_id: assigned("planner"),
        task: `Divide this goal into ${count} non-overlapping assignments for ${workers.map((w) => w.label).join(", ")}. Include tests and acceptance criteria. Goal: ${task}`,
        expected_artifacts: ["plan.md"],
        acceptance_checks: ["Each worker has a distinct assignment."],
      },
      ...workers.map(({ id, label }) => ({
        ...shared,
        id,
        name: label,
        role: "worker" as const,
        bot_id: assigned(id),
        task: `Complete only the assignment for ${label} in plan.md for: ${task}`,
        depends_on: ["planner"],
        inputs: ["plan.md"],
        writes_workspace: true,
        requires_approval: approval,
        permissions: [...shared.permissions, "write_isolated"],
        expected_artifacts: [id + ".patch"],
        acceptance_checks: ["Patch covers the assigned scope and checks."],
      })),
      {
        ...shared,
        id: "reviewer",
        role: "reviewer",
        name: "Reviewer",
        bot_id: assigned("reviewer"),
        task: "Review all worker patches against the plan and report findings.",
        depends_on: workers.map((w) => w.id),
        inputs: workers.map((w) => w.id + ".patch"),
        expected_artifacts: ["review.md"],
        acceptance_checks: ["Review cites each patch and acceptance check."],
      },
    ];
    setError("");
    try {
      await onStart({
        goal: task,
        name: task.slice(0, 80),
        project_id: project || null,
        nodes,
        max_parallelism: parallel,
        max_spend_usd: Number(form.get("budget")),
        allowed_permissions: ["read", "artifacts", "write_isolated"],
      });
      setGoal("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not start the swarm.");
    }
  }
  return (
    <form
      onSubmit={(e) => void submit(e)}
      className="@container rounded-xl border border-border bg-card"
    >
      <fieldset disabled={busy} className="min-w-0 space-y-5 p-4 @[620px]:p-5">
        <div className="grid gap-4 @[620px]:grid-cols-[1fr_1.5fr]">
          <label className={field}>
            <span className="flex items-center gap-1.5">
              <FolderGit2 className="size-4 text-primary" />
              Project
            </span>
            <select
              className={selectStyle}
              value={project}
              onChange={(e) => {
                setProject(e.target.value);
                setHost("");
                setPath("");
              }}
            >
              <option value="">Use bot defaults</option>
              {projects.data?.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
            </select>
            {projects.isError && <span>Projects unavailable</span>}
          </label>
          {project ? (
            <label className={field}>
              Host
              <select
                className={selectStyle}
                disabled={!!config.data?.host_id}
                value={hostId}
                onChange={(e) => {
                  setHost(e.target.value);
                  setPath("");
                }}
              >
                <option value="">Choose host</option>
                {online.map((h) => (
                  <option key={h.host_id} value={h.host_id}>
                    {h.name}
                  </option>
                ))}
              </select>
            </label>
          ) : (
            <p className="self-end text-xs leading-5 text-muted-foreground">
              Each bot uses its own workspace. Select a project to keep the team in one repository.
            </p>
          )}
          {project && (
            <label className={field + " col-span-full"}>
              Git workspace
              <Input
                value={config.data?.workspace || path}
                readOnly={!!config.data?.workspace}
                placeholder="/path/to/repository"
                onChange={(e) => setPath(e.target.value)}
              />
            </label>
          )}
        </div>
        {targetError && (
          <p role="status" className="text-xs text-muted-foreground">
            {targetError}
          </p>
        )}
        <label className={field}>
          Goal
          <Textarea
            data-testid="swarm-goal-input"
            rows={3}
            required
            maxLength={7600}
            value={goal}
            onChange={(e) => setGoal(e.target.value)}
            placeholder="What should the team deliver? Include any constraints and how to verify the result."
          />
        </label>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="font-semibold text-sm">Team</h3>
          <div className="flex items-center gap-1 text-xs">
            <span className="mr-2 text-muted-foreground">Workers</span>
            {letters.map((letter, i) => (
              <Button
                type="button"
                key={letter}
                size="sm"
                className="size-7 p-0"
                variant={count === i + 1 ? "default" : "outline"}
                aria-pressed={count === i + 1}
                aria-label={i === 0 ? "1 worker" : `${i + 1} workers`}
                onClick={() => {
                  setCount(i + 1);
                  setParallel(Math.min(parallel, i + 1));
                }}
              >
                {i + 1}
              </Button>
            ))}
          </div>
        </div>
        <div className="grid gap-3 @[620px]:grid-cols-3">
          {[[team[0]!], workers, [team[team.length - 1]!]].map((group, index) => {
            const Icon = [ListTree, Hammer, ScanEye][index]!;
            return (
              <div
                className="min-w-0 space-y-3 rounded-lg border border-border bg-background/50 p-3"
                key={group[0]!.id}
              >
                <div className="flex items-center gap-2 text-sm font-medium">
                  <Icon className="size-4 text-primary" />
                  {["Plan", "Implement", "Review"][index]}
                </div>
                {group.map(({ id, label }) => {
                  const bot = roster.find((b) => b.id === assigned(id));
                  return (
                    <label key={id} className={field}>
                      <span className="text-muted-foreground">{label}</span>
                      <div className="flex items-center gap-2">
                        {bot && (
                          <span aria-hidden="true" className="shrink-0">
                            <BotAvatar
                              seed={bot.avatar_seed || bot.id}
                              name={bot.name}
                              size={28}
                              showStatusDot={false}
                              showHarnessBadge={false}
                            />
                          </span>
                        )}
                        <select
                          aria-label={label}
                          className={selectStyle}
                          value={assigned(id)}
                          onChange={(e) => setAssignments({ ...assignments, [id]: e.target.value })}
                        >
                          <option disabled value="">
                            Choose bot
                          </option>
                          {roster.map((b) => (
                            <option value={b.id} key={b.id}>
                              {b.name}
                            </option>
                          ))}
                        </select>
                      </div>
                      {bot?.resolved_model && (
                        <span
                          className="truncate text-[11px] font-normal text-muted-foreground"
                          title={bot.resolved_model}
                        >
                          {bot.resolved_model.split("/").pop()}
                        </span>
                      )}
                    </label>
                  );
                })}
              </div>
            );
          })}
        </div>
        {unavailable && (
          <p className="text-xs text-muted-foreground">
            Assign an available bot to every role before starting.
          </p>
        )}
        <div className="grid grid-cols-2 gap-3 @[620px]:grid-cols-4">
          <label className={field}>
            Parallel workers
            <select
              data-testid="swarm-max-parallel-input"
              className={selectStyle}
              value={parallel}
              onChange={(e) => setParallel(Number(e.target.value))}
            >
              {workers.map((w, i) => (
                <option key={w.id}>{i + 1}</option>
              ))}
            </select>
          </label>
          <label className={field}>
            Spend cap ($)
            <Input
              data-testid="swarm-max-spend-input"
              name="budget"
              type="number"
              min={0.01}
              max={100}
              step={0.01}
              required
              defaultValue="5"
            />
          </label>
          <label className={field}>
            Minutes per task
            <Input name="minutes" type="number" min={1} max={1440} required defaultValue="10" />
          </label>
          <label className={field}>
            Retries per task
            <Input name="retries" type="number" min={0} max={4} required defaultValue="1" />
          </label>
        </div>
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            className="size-4 accent-primary"
            checked={approval}
            onChange={(e) => setApproval(e.target.checked)}
          />
          Require approval before each worker starts
        </label>
        {error && (
          <p className="text-sm text-destructive" role="alert">
            {error}
          </p>
        )}
        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border pt-4">
          <span className="text-xs text-muted-foreground">
            {count + 2} tasks · {parallel} at a time · Isolated Git worktrees for workers
          </span>
          <Button
            type="submit"
            disabled={busy || !goal.trim() || !!targetError || unavailable}
            data-testid="swarm-start-run"
          >
            <Play className="size-4" />
            Start swarm
          </Button>
        </div>
      </fieldset>
    </form>
  );
}
