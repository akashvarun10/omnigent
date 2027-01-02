import { type FormEvent, useEffect, useMemo, useState } from "react";
import {
  Background,
  type Edge,
  Handle,
  MarkerType,
  type Node,
  type NodeProps,
  type NodeTypes,
  Position,
  ReactFlow,
} from "@xyflow/react";
import {
  AlertTriangleIcon,
  CheckCircle2Icon,
  ClockIcon,
  Loader2Icon,
  PlayIcon,
  RefreshCwIcon,
  RotateCcwIcon,
  ShieldAlertIcon,
  SquareIcon,
  WorkflowIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  useApproveSwarmNode,
  useCancelSwarmRun,
  useCreateSwarmRun,
  useResolveSwarmConflict,
  useResolveSwarmNode,
  useRetrySwarmNode,
  useSwarmRun,
  useSwarmRuns,
  useTickSwarmRun,
} from "@/hooks/useSwarms";
import type { SwarmNodeRun, SwarmNodeStatus, SwarmRun, SwarmRunStatus } from "@/lib/swarmApi";
import { cn } from "@/lib/utils";

import "@xyflow/react/dist/style.css";

const TERMINAL_STATUSES = new Set<SwarmRunStatus>([
  "completed",
  "partially_completed",
  "failed",
  "cancelled",
]);

const RUN_STATUS_LABEL: Record<SwarmRunStatus, string> = {
  queued: "Queued",
  running: "Running",
  waiting_for_approval: "Waiting for approval",
  needs_resolution: "Needs resolution",
  completed: "Completed",
  partially_completed: "Partially completed",
  failed: "Failed",
  cancelled: "Cancelled",
};

const NODE_STATUS_LABEL: Record<SwarmNodeStatus, string> = {
  pending: "Pending",
  waiting_for_approval: "Needs approval",
  running: "Running",
  completed: "Completed",
  failed: "Failed",
  timed_out: "Timed out",
  cancelled: "Cancelled",
  blocked: "Blocked",
};

const NODE_STATUS_CLASS: Record<SwarmNodeStatus, string> = {
  pending: "border-border-strong bg-card",
  waiting_for_approval: "border-warning/60 bg-warning/10",
  running: "border-session-active/60 bg-session-active/[0.06]",
  completed: "border-success/60 bg-success/[0.06]",
  failed: "border-destructive/60 bg-destructive/[0.06]",
  timed_out: "border-destructive/60 bg-destructive/[0.06]",
  cancelled: "border-dashed border-status-gray bg-card",
  blocked: "border-dashed border-destructive/50 bg-card",
};

const RUN_STATUS_CLASS: Record<SwarmRunStatus, string> = {
  queued: "border-border-strong bg-muted text-muted-foreground",
  running: "border-session-active/50 bg-session-active/10 text-foreground",
  waiting_for_approval: "border-warning/50 bg-warning/10 text-foreground",
  needs_resolution: "border-warning/50 bg-warning/10 text-foreground",
  completed: "border-success/50 bg-success/10 text-foreground",
  partially_completed: "border-warning/50 bg-warning/10 text-foreground",
  failed: "border-destructive/50 bg-destructive/10 text-destructive",
  cancelled: "border-dashed border-status-gray bg-muted text-muted-foreground",
};

interface SwarmFlowNodeData extends Record<string, unknown> {
  node: SwarmNodeRun;
}

type SwarmFlowNode = Node<SwarmFlowNodeData, "swarm">;

function SwarmFlowNodeBox({ data }: NodeProps<SwarmFlowNode>) {
  const { node } = data;
  return (
    <>
      <Handle
        type="target"
        position={Position.Top}
        className="!h-1.5 !w-1.5 !border-0 !bg-muted-foreground/40"
      />
      <div
        className={cn(
          "w-[220px] rounded-lg border px-3 py-2 text-left shadow-sm",
          NODE_STATUS_CLASS[node.status],
        )}
        data-testid="swarm-node"
        data-node-id={node.spec.id}
        data-state={node.status}
      >
        <div className="flex items-center justify-between gap-2">
          <span className="truncate text-sm font-medium">{node.spec.name || node.spec.id}</span>
          <span className="shrink-0 rounded-full border bg-card/70 px-1.5 py-0.5 text-[10px] uppercase tracking-wide text-muted-foreground">
            {node.spec.role}
          </span>
        </div>
        <div className="mt-1 flex items-center gap-1.5 text-xs text-muted-foreground">
          {node.status === "running" ? (
            <Loader2Icon aria-hidden="true" className="size-3 animate-spin" />
          ) : node.status === "completed" ? (
            <CheckCircle2Icon aria-hidden="true" className="size-3 text-success" />
          ) : node.status === "waiting_for_approval" ? (
            <ShieldAlertIcon aria-hidden="true" className="size-3 text-warning" />
          ) : (
            <ClockIcon aria-hidden="true" className="size-3" />
          )}
          <span>{NODE_STATUS_LABEL[node.status]}</span>
          {node.attempt > 0 && <span>· attempt {node.attempt}</span>}
        </div>
        {node.spec.writes_workspace && (
          <p className="mt-1 truncate text-[11px] text-muted-foreground">
            {node.isolated_workspace ? "Isolated worktree" : "Write task"}
          </p>
        )}
      </div>
      <Handle
        type="source"
        position={Position.Bottom}
        className="!h-1.5 !w-1.5 !border-0 !bg-muted-foreground/40"
      />
    </>
  );
}

const nodeTypes: NodeTypes = { swarm: SwarmFlowNodeBox };

function layoutSwarmGraph(run: SwarmRun): {
  nodes: SwarmFlowNode[];
  edges: Edge[];
} {
  const levels = new Map<number, string[]>();
  for (const nodeId of run.node_order) {
    const depth = run.depths[nodeId] ?? 0;
    levels.set(depth, [...(levels.get(depth) ?? []), nodeId]);
  }
  const widestLevel = Math.max(1, ...Array.from(levels.values(), (level) => level.length));
  const nodes: SwarmFlowNode[] = run.node_order.map((nodeId) => {
    const depth = run.depths[nodeId] ?? 0;
    const level = levels.get(depth) ?? [];
    const index = level.indexOf(nodeId);
    const rowOffset = ((widestLevel - level.length) * 250) / 2;
    return {
      id: nodeId,
      type: "swarm",
      position: { x: rowOffset + index * 250, y: depth * 150 },
      data: { node: run.nodes[nodeId]! },
    };
  });
  const edges: Edge[] = [];
  for (const nodeId of run.node_order) {
    const node = run.nodes[nodeId]!;
    for (const dependency of node.spec.depends_on) {
      edges.push({
        id: `${dependency}->${nodeId}`,
        source: dependency,
        target: nodeId,
        animated: node.status === "running",
        markerEnd: { type: MarkerType.ArrowClosed },
      });
    }
  }
  return { nodes, edges };
}

function buildDefaultTeam(goal: string, maxParallelism: number, maxSpendUsd: number) {
  const trimmedGoal = goal.trim();
  return {
    name: trimmedGoal.slice(0, 80),
    goal: trimmedGoal,
    max_parallelism: maxParallelism,
    max_spend_usd: maxSpendUsd,
    allowed_permissions: ["read", "artifacts", "write_isolated"],
    nodes: [
      {
        id: "planner",
        role: "planner" as const,
        name: "Planner",
        task: `Plan how to accomplish the goal: ${trimmedGoal}`,
        expected_artifacts: ["plan.md"],
        acceptance_checks: ["The plan names concrete steps and artifacts for both workers."],
        permissions: ["read", "artifacts"],
      },
      {
        id: "worker-a",
        role: "worker" as const,
        name: "Worker A",
        task: `Implement the first part of the plan for: ${trimmedGoal}`,
        depends_on: ["planner"],
        inputs: ["plan.md"],
        writes_workspace: true,
        expected_artifacts: ["implementation.patch"],
        acceptance_checks: ["Implementation covers the planner's scope."],
        permissions: ["read", "artifacts", "write_isolated"],
      },
      {
        id: "worker-b",
        role: "worker" as const,
        name: "Worker B",
        task: `Implement the second part and tests for: ${trimmedGoal}`,
        depends_on: ["planner"],
        inputs: ["plan.md"],
        writes_workspace: true,
        expected_artifacts: ["tests.patch"],
        acceptance_checks: ["Tests cover the implementation and edge cases."],
        permissions: ["read", "artifacts", "write_isolated"],
      },
      {
        id: "reviewer",
        role: "reviewer" as const,
        name: "Reviewer",
        task: "Review every artifact against the acceptance checks and report findings.",
        depends_on: ["worker-a", "worker-b"],
        expected_artifacts: ["review.md"],
        acceptance_checks: ["The review cites each artifact and acceptance check."],
        permissions: ["read", "artifacts"],
      },
    ],
  };
}

export interface SwarmRunPanelProps {
  workflowId?: string | null;
  enabled?: boolean;
  initialRunId?: string;
  previewRun?: SwarmRun;
}

export function SwarmRunPanel({
  workflowId = null,
  enabled = true,
  initialRunId,
  previewRun,
}: SwarmRunPanelProps) {
  const preview = previewRun ?? null;
  const runsQuery = useSwarmRuns(enabled && !preview);
  const createRun = useCreateSwarmRun(workflowId);
  const tickRun = useTickSwarmRun();
  const cancelRun = useCancelSwarmRun();
  const retryNode = useRetrySwarmNode();
  const approveNode = useApproveSwarmNode();
  const resolveNode = useResolveSwarmNode();
  const resolveConflict = useResolveSwarmConflict();

  const [goal, setGoal] = useState("");
  const [maxParallelism, setMaxParallelism] = useState(2);
  const [maxSpendUsd, setMaxSpendUsd] = useState(5);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(
    initialRunId ?? preview?.id ?? null,
  );
  const [error, setError] = useState<string | null>(null);

  const runs = useMemo(
    () => (preview ? [preview] : (runsQuery.data ?? [])),
    [preview, runsQuery.data],
  );
  useEffect(() => {
    if (preview || selectedRunId) return;
    const first = runs[0];
    if (first) setSelectedRunId(first.id);
  }, [preview, runs, selectedRunId]);

  const runQuery = useSwarmRun(
    preview ? null : selectedRunId,
    enabled && !preview && Boolean(selectedRunId),
  );
  const run =
    preview ?? runQuery.data ?? runs.find((candidate) => candidate.id === selectedRunId) ?? null;
  const graph = useMemo(() => (run ? layoutSwarmGraph(run) : null), [run]);
  const busy =
    createRun.isPending ||
    tickRun.isPending ||
    cancelRun.isPending ||
    retryNode.isPending ||
    approveNode.isPending ||
    resolveNode.isPending ||
    resolveConflict.isPending;

  function reportError(err: unknown) {
    const message = err instanceof Error ? err.message : "Something went wrong.";
    setError(message);
  }

  async function handleCreate(event: FormEvent) {
    event.preventDefault();
    setError(null);
    if (!goal.trim()) {
      setError("Describe the goal for the swarm.");
      return;
    }
    try {
      const created = await createRun.mutateAsync(
        buildDefaultTeam(goal, maxParallelism, maxSpendUsd),
      );
      setSelectedRunId(created.id);
      setGoal("");
    } catch (err) {
      reportError(err);
    }
  }

  async function handleTick() {
    if (!run) return;
    setError(null);
    try {
      await tickRun.mutateAsync({ runId: run.id });
    } catch (err) {
      reportError(err);
    }
  }

  async function handleCancel() {
    if (!run) return;
    setError(null);
    try {
      await cancelRun.mutateAsync({ runId: run.id });
    } catch (err) {
      reportError(err);
    }
  }

  return (
    <div className="flex flex-col gap-3" data-testid="swarm-run-panel">
      {!preview && (
        <div className="rounded-lg border border-border bg-card/50 p-3">
          <div className="mb-2 flex items-center gap-2">
            <WorkflowIcon aria-hidden="true" className="size-4 text-muted-foreground" />
            <h3 className="text-sm font-semibold">Agent swarm</h3>
            <span className="ml-auto text-[11px] text-muted-foreground">
              Fixed small team · capped parallelism and spend
            </span>
          </div>
          <form onSubmit={(event) => void handleCreate(event)} className="flex flex-col gap-2">
            <label className="flex flex-col gap-1.5">
              <span className="text-xs font-medium text-muted-foreground">Goal</span>
              <Textarea
                value={goal}
                onChange={(event) => setGoal(event.target.value)}
                rows={2}
                placeholder="What should Jarvis divide among the planner, two workers and reviewer?"
                data-testid="swarm-goal-input"
              />
            </label>
            <div className="grid gap-2 sm:grid-cols-2">
              <label className="flex flex-col gap-1.5">
                <span className="text-xs font-medium text-muted-foreground">
                  Max parallel workers
                </span>
                <Input
                  type="number"
                  min={1}
                  max={8}
                  value={maxParallelism}
                  onChange={(event) =>
                    setMaxParallelism(Math.max(1, Math.min(8, Number(event.target.value) || 1)))
                  }
                  data-testid="swarm-max-parallel-input"
                />
              </label>
              <label className="flex flex-col gap-1.5">
                <span className="text-xs font-medium text-muted-foreground">Spend cap (USD)</span>
                <Input
                  type="number"
                  min={0.01}
                  max={100}
                  step={0.01}
                  value={maxSpendUsd}
                  onChange={(event) =>
                    setMaxSpendUsd(
                      Math.max(0.01, Math.min(100, Number(event.target.value) || 0.01)),
                    )
                  }
                  data-testid="swarm-max-spend-input"
                />
              </label>
            </div>
            <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted-foreground">
              <span className="rounded-md border bg-card px-1.5 py-0.5">Planner</span>
              <span>→</span>
              <span className="rounded-md border bg-card px-1.5 py-0.5">Worker A</span>
              <span>+</span>
              <span className="rounded-md border bg-card px-1.5 py-0.5">Worker B</span>
              <span>→</span>
              <span className="rounded-md border bg-card px-1.5 py-0.5">Reviewer</span>
            </div>
            <Button
              type="submit"
              size="sm"
              disabled={busy || !goal.trim()}
              data-testid="swarm-start-run"
            >
              {createRun.isPending ? (
                <Loader2Icon aria-hidden="true" className="size-3.5 animate-spin" />
              ) : (
                <PlayIcon aria-hidden="true" className="size-3.5" />
              )}
              Run planner + two workers + reviewer
            </Button>
          </form>
        </div>
      )}

      {error && (
        <p
          role="alert"
          className="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
        >
          {error}
        </p>
      )}

      {!preview && runs.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5">
          {runs.slice(0, 6).map((candidate) => (
            <Button
              key={candidate.id}
              type="button"
              size="sm"
              variant={candidate.id === selectedRunId ? "secondary" : "ghost"}
              className="h-7 max-w-[180px] truncate px-2 text-xs"
              onClick={() => setSelectedRunId(candidate.id)}
              data-testid={`swarm-run-${candidate.id}`}
            >
              {candidate.name || candidate.goal.slice(0, 32)}
            </Button>
          ))}
        </div>
      )}

      {run && (
        <div className="flex flex-col gap-3" data-testid="swarm-run-details">
          <div className="flex flex-wrap items-start justify-between gap-2 rounded-lg border border-border bg-card p-3">
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <span
                  className={cn(
                    "rounded-full border px-2 py-0.5 text-[11px] font-medium",
                    RUN_STATUS_CLASS[run.status],
                  )}
                  data-testid="swarm-run-status"
                >
                  {RUN_STATUS_LABEL[run.status]}
                </span>
                <span className="truncate text-xs text-muted-foreground">{run.id}</span>
              </div>
              <p className="mt-1 text-sm font-medium">{run.goal}</p>
              <p className="mt-0.5 text-xs text-muted-foreground">
                Spend ${run.report?.spend.total_usd.toFixed(2) ?? "0.00"} / $
                {run.max_spend_usd.toFixed(2)} · {run.report?.completed_nodes ?? 0}/
                {run.report?.total_nodes ?? run.node_order.length} agents complete · max{" "}
                {run.max_parallelism} parallel
              </p>
              {run.last_error && <p className="mt-1 text-xs text-destructive">{run.last_error}</p>}
            </div>
            <div className="flex items-center gap-1.5">
              {!TERMINAL_STATUSES.has(run.status) && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={busy}
                  onClick={() => void handleTick()}
                  data-testid="swarm-tick-run"
                >
                  <RefreshCwIcon aria-hidden="true" className="size-3.5" />
                  Tick
                </Button>
              )}
              {!TERMINAL_STATUSES.has(run.status) && run.status !== "cancelled" && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={busy}
                  onClick={() => void handleCancel()}
                  data-testid="swarm-cancel-run"
                >
                  <SquareIcon aria-hidden="true" className="size-3.5" />
                  Cancel
                </Button>
              )}
            </div>
          </div>

          {graph && (
            <div
              className="relative overflow-hidden rounded-xl border border-border bg-card"
              style={{
                height: Math.max(
                  320,
                  (Math.max(0, ...Object.values(run.depths ?? {})) + 1) * 150 + 50,
                ),
              }}
              data-testid="swarm-run-graph"
            >
              <ReactFlow
                nodes={graph.nodes}
                edges={graph.edges}
                nodeTypes={nodeTypes}
                fitView
                panOnDrag
                zoomOnScroll={false}
                nodesDraggable={false}
                nodesConnectable={false}
                elementsSelectable={false}
                proOptions={{ hideAttribution: true }}
                minZoom={0.3}
                maxZoom={1.5}
              >
                <Background bgColor="var(--card)" />
              </ReactFlow>
            </div>
          )}

          {run.conflicts.filter((conflict) => conflict.status === "open").length > 0 && (
            <div
              className="rounded-lg border border-warning/40 bg-warning/10 p-3"
              data-testid="swarm-conflicts"
            >
              <div className="mb-2 flex items-center gap-1.5 text-xs font-semibold">
                <AlertTriangleIcon aria-hidden="true" className="size-3.5 text-warning" />
                Resolve conflicts before consolidation
              </div>
              {run.conflicts
                .filter((conflict) => conflict.status === "open")
                .map((conflict) => (
                  <div key={conflict.id} className="mb-2 rounded-md border bg-card p-2 text-xs">
                    <p className="font-medium">{conflict.path}</p>
                    <p className="mb-1.5 text-muted-foreground">{conflict.description}</p>
                    <div className="flex flex-wrap gap-1.5">
                      {conflict.artifact_ids.map((artifactId) => {
                        const artifact = run.report?.artifacts.find(
                          (candidate) => candidate.id === artifactId,
                        );
                        if (!artifact) return null;
                        return (
                          <Button
                            key={artifactId}
                            type="button"
                            size="sm"
                            variant="outline"
                            disabled={busy}
                            onClick={() => {
                              setError(null);
                              void resolveConflict
                                .mutateAsync({
                                  runId: run.id,
                                  conflictId: conflict.id,
                                  artifactId,
                                  note: `kept ${artifact.node_id}`,
                                })
                                .catch(reportError);
                            }}
                            data-testid={`swarm-keep-${artifactId}`}
                          >
                            Keep {artifact.node_id}
                          </Button>
                        );
                      })}
                    </div>
                  </div>
                ))}
            </div>
          )}

          {run.report && run.report.incomplete_work.length > 0 && (
            <div
              className="rounded-lg border border-warning/40 bg-warning/5 p-3"
              data-testid="swarm-incomplete-work"
            >
              <div className="mb-1.5 flex items-center gap-1.5 text-xs font-semibold">
                <AlertTriangleIcon aria-hidden="true" className="size-3.5 text-warning" />
                Incomplete work
              </div>
              <ul className="space-y-1 text-xs text-muted-foreground">
                {run.report.incomplete_work.map((item) => (
                  <li key={item.node_id}>
                    <span className="font-medium text-foreground">{item.node_id}</span> ·{" "}
                    {NODE_STATUS_LABEL[item.status as SwarmNodeStatus] ?? item.status}
                    {item.error ? ` — ${item.error}` : ""}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {run.report && (
            <div
              className="rounded-lg border border-border bg-card p-3"
              data-testid="swarm-combined-report"
            >
              <h4 className="text-sm font-semibold">Combined report</h4>
              <p className="mt-1 text-xs text-muted-foreground">{run.report.summary}</p>
              <div className="mt-2 grid gap-2 sm:grid-cols-3">
                <div className="rounded-md border bg-background/50 p-2 text-xs">
                  <span className="text-muted-foreground">Spend</span>
                  <p className="font-medium">
                    ${run.report.spend.total_usd.toFixed(2)} / $
                    {run.report.spend.cap_usd.toFixed(2)}
                  </p>
                </div>
                <div className="rounded-md border bg-background/50 p-2 text-xs">
                  <span className="text-muted-foreground">Artifacts</span>
                  <p className="font-medium">{run.report.artifacts.length}</p>
                </div>
                <div className="rounded-md border bg-background/50 p-2 text-xs">
                  <span className="text-muted-foreground">Checks</span>
                  <p className="font-medium">
                    {run.report.acceptance_checks.filter((check) => check.passed).length}/
                    {run.report.acceptance_checks.length} passing
                  </p>
                </div>
              </div>
            </div>
          )}

          <div className="flex flex-col gap-2" data-testid="swarm-agent-outputs">
            <h4 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
              Per-agent output
            </h4>
            {run.node_order.map((nodeId) => {
              const node = run.nodes[nodeId]!;
              const needsApproval = node.status === "waiting_for_approval";
              const canRetry =
                run.cancelled_at === null &&
                ["failed", "timed_out", "blocked", "cancelled"].includes(node.status);
              const needsResolution =
                (node.uncertain && !node.uncertainty_resolved) ||
                (node.spec.role === "reviewer" &&
                  (node.accepted === false || node.checks.some((check) => !check.passed)) &&
                  !node.review_resolved);
              return (
                <div
                  key={nodeId}
                  className="rounded-lg border border-border bg-card p-2.5"
                  data-testid={`swarm-node-output-${nodeId}`}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <span className="text-sm font-medium">{node.spec.name || node.spec.id}</span>
                      <span className="rounded-full border bg-background/60 px-1.5 py-0.5 text-[10px] uppercase text-muted-foreground">
                        {node.spec.role}
                      </span>
                      <span
                        className={cn(
                          "rounded-full border px-1.5 py-0.5 text-[10px]",
                          NODE_STATUS_CLASS[node.status],
                        )}
                      >
                        {NODE_STATUS_LABEL[node.status]}
                      </span>
                    </div>
                    <div className="flex items-center gap-1.5">
                      {needsApproval && (
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={busy}
                          onClick={() => {
                            setError(null);
                            void approveNode
                              .mutateAsync({ runId: run.id, nodeId, note: "approved in swarm UI" })
                              .catch(reportError);
                          }}
                          data-testid={`swarm-approve-${nodeId}`}
                        >
                          Approve
                        </Button>
                      )}
                      {canRetry && (
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={busy}
                          onClick={() => {
                            setError(null);
                            void retryNode
                              .mutateAsync({ runId: run.id, nodeId })
                              .catch(reportError);
                          }}
                          data-testid={`swarm-retry-${nodeId}`}
                        >
                          <RotateCcwIcon aria-hidden="true" className="size-3.5" />
                          Retry
                        </Button>
                      )}
                      {needsResolution && (
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={busy}
                          onClick={() => {
                            setError(null);
                            void resolveNode
                              .mutateAsync({
                                runId: run.id,
                                nodeId,
                                accepted: true,
                                note: "accepted in swarm UI",
                              })
                              .catch(reportError);
                          }}
                          data-testid={`swarm-resolve-${nodeId}`}
                        >
                          Accept result
                        </Button>
                      )}
                    </div>
                  </div>
                  {node.error && <p className="mt-1 text-xs text-destructive">{node.error}</p>}
                  {node.output && (
                    <p className="mt-1.5 whitespace-pre-wrap text-xs">{node.output}</p>
                  )}
                  {node.artifacts.length > 0 && (
                    <ul className="mt-1.5 space-y-1 text-xs text-muted-foreground">
                      {node.artifacts.map((artifact) => (
                        <li key={artifact.id} className="flex flex-wrap items-center gap-1.5">
                          <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-[10px] text-foreground">
                            {artifact.path}
                          </span>
                          <span className="font-mono text-[10px]">
                            {artifact.fingerprint.slice(0, 10)}
                          </span>
                          {artifact.branch && (
                            <span className="text-[10px]">branch {artifact.branch}</span>
                          )}
                          {artifact.content && (
                            <span className="truncate text-[10px]">
                              {artifact.content.slice(0, 80)}
                            </span>
                          )}
                        </li>
                      ))}
                    </ul>
                  )}
                  {node.checks.length > 0 && (
                    <ul className="mt-1.5 space-y-0.5 text-xs">
                      {node.checks.map((check) => (
                        <li
                          key={`${check.check}-${check.evidence}-${check.passed ? "pass" : "fail"}`}
                        >
                          <span className={check.passed ? "text-success" : "text-warning"}>
                            {check.passed ? "✓" : "!"}
                          </span>{" "}
                          {check.check}
                        </li>
                      ))}
                    </ul>
                  )}
                  <p className="mt-1.5 text-[11px] text-muted-foreground">
                    Spend ${node.spend_usd.toFixed(2)} · attempt {node.attempt}
                    {node.session_id ? ` · session ${node.session_id}` : ""}
                    {node.isolated_workspace && node.workspace
                      ? ` · worktree ${node.workspace}`
                      : ""}
                  </p>
                </div>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
