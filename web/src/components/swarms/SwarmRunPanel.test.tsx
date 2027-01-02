import type { ComponentType, ReactNode } from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { SwarmNodeRun, SwarmRun } from "@/lib/swarmApi";

const createRunMutate = vi.fn();
const tickRunMutate = vi.fn();
const cancelRunMutate = vi.fn();
const retryNodeMutate = vi.fn();
const approveNodeMutate = vi.fn();
const resolveNodeMutate = vi.fn();
const resolveConflictMutate = vi.fn();

vi.mock("@/hooks/useBots", () => ({
  useBots: () => ({
    data: [
      { id: "j", name: "Jarvis", is_primary: true },
      { id: "s", name: "Scout" },
    ],
  }),
}));
vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({ data: [{ host_id: "h", name: "Local", status: "online" }] }),
}));
vi.mock("@/hooks/useConversations", () => ({
  useProjects: () => ({
    data: [
      { id: "p", name: "Demo" },
      { id: "empty", name: "Empty" },
    ],
  }),
  useProjectConfig: (id: string | null) => ({
    data: id === "p" ? { host_id: "h", workspace: "/repo" } : undefined,
  }),
}));

vi.mock("@/hooks/useSwarms", () => ({
  useSwarmRuns: () => ({ data: [], isPending: false }),
  useSwarmRun: () => ({ data: undefined }),
  useCreateSwarmRun: () => ({ mutateAsync: createRunMutate, isPending: false }),
  useTickSwarmRun: () => ({ mutateAsync: tickRunMutate, isPending: false }),
  useCancelSwarmRun: () => ({ mutateAsync: cancelRunMutate, isPending: false }),
  useRetrySwarmNode: () => ({ mutateAsync: retryNodeMutate, isPending: false }),
  useApproveSwarmNode: () => ({ mutateAsync: approveNodeMutate, isPending: false }),
  useResolveSwarmNode: () => ({ mutateAsync: resolveNodeMutate, isPending: false }),
  useResolveSwarmConflict: () => ({ mutateAsync: resolveConflictMutate, isPending: false }),
}));

vi.mock("@xyflow/react", () => ({
  ReactFlow: ({
    nodes,
    nodeTypes,
    children,
  }: {
    nodes: { id: string; type: string; data: unknown }[];
    nodeTypes: Record<string, ComponentType<{ id: string; data: unknown }>>;
    children: ReactNode;
  }) => (
    <div data-testid="react-flow">
      {nodes.map((flowNode) => {
        const FlowNode = nodeTypes[flowNode.type]!;
        return <FlowNode key={flowNode.id} id={flowNode.id} data={flowNode.data} />;
      })}
      {children}
    </div>
  ),
  Background: () => null,
  Handle: () => null,
  MarkerType: { ArrowClosed: "arrowclosed" },
  Position: { Top: "top", Bottom: "bottom" },
}));

import { SwarmRunPanel } from "./SwarmRunPanel";

afterEach(cleanup);

function node(
  input: Partial<SwarmNodeRun["spec"]> & {
    id: string;
    status?: SwarmNodeRun["status"];
    error?: string | null;
  },
): SwarmNodeRun {
  const { status = "completed", error = null, ...spec } = input;
  return {
    spec: {
      id: spec.id,
      role: spec.role ?? "worker",
      name: spec.name ?? spec.id,
      task: spec.task ?? "Do work",
      bot_id: null,
      depends_on: spec.depends_on ?? [],
      inputs: [],
      expected_artifacts: [],
      acceptance_checks: [],
      permissions: [],
      writes_workspace: false,
      timeout_seconds: 600,
      max_retries: 0,
      requires_approval: false,
      workspace: null,
      host_id: null,
    },
    status,
    attempt: 1,
    session_id: `conv_${spec.id}`,
    exchange_id: null,
    workspace: null,
    isolated_workspace: false,
    started_at: 1,
    deadline_at: 2,
    finished_at: 2,
    heartbeat_at: 2,
    output: `${spec.id} output`,
    artifacts: [
      {
        id: `sart_${spec.id}`,
        path: `${spec.id}.md`,
        fingerprint: "abcdef1234567890",
        content: `${spec.id} artifact`,
        patch: null,
        uri: null,
        storage_key: null,
        branch: null,
        node_id: spec.id,
        role: spec.role ?? "worker",
        session_id: `conv_${spec.id}`,
        attempt: 1,
        created_at: 2,
      },
    ],
    checks: [],
    uncertain: false,
    uncertainty_resolved: false,
    uncertainty_note: null,
    accepted: null,
    review_resolved: false,
    review_note: null,
    error,
    spend_usd: 0.1,
    approved: false,
    approved_by: null,
    approved_at: null,
    approval_note: null,
    review_context: null,
    callback_ids: [],
  };
}

function sampleRun(): SwarmRun {
  const nodes: Record<string, SwarmNodeRun> = {
    planner: node({ id: "planner", role: "planner", name: "Planner" }),
    "worker-a": node({
      id: "worker-a",
      role: "worker",
      name: "Worker A",
      depends_on: ["planner"],
    }),
    "worker-b": node({
      id: "worker-b",
      role: "worker",
      name: "Worker B",
      depends_on: ["planner"],
      status: "failed",
      error: "runner unavailable",
    }),
    reviewer: node({
      id: "reviewer",
      role: "reviewer",
      name: "Reviewer",
      depends_on: ["worker-a"],
    }),
  };
  return {
    id: "swm_" + "a".repeat(32),
    user_id: "alice@example.com",
    workflow_id: null,
    name: "Feature swarm",
    goal: "Implement and review the change",
    status: "needs_resolution",
    created_at: 1,
    updated_at: 2,
    heartbeat_at: 2,
    max_parallelism: 2,
    max_delegation_depth: 4,
    max_spend_usd: 2,
    allowed_permissions: ["read", "artifacts"],
    delegation_depth: 0,
    parent_run_id: null,
    parent_session_id: null,
    nodes,
    node_order: ["planner", "worker-a", "worker-b", "reviewer"],
    depths: { planner: 0, "worker-a": 1, "worker-b": 1, reviewer: 2 },
    conflicts: [
      {
        id: "sconf_1",
        path: "shared.txt",
        node_ids: ["worker-a", "worker-b"],
        artifact_ids: ["sart_worker-a", "sart_worker-b"],
        fingerprints: {},
        description: "Conflicting outputs for shared.txt from worker-a, worker-b",
        status: "open",
        created_at: 2,
        resolved_at: null,
        resolved_by: null,
        resolution: null,
        chosen_artifact_id: null,
        resolution_note: null,
        merged_content: null,
      },
    ],
    report: {
      status: "needs_resolution",
      goal: "Implement and review the change",
      summary: "3/4 nodes completed; 1 incomplete, 1 open conflicts.",
      outputs: [],
      artifacts: [nodes.planner!.artifacts[0]!, nodes["worker-a"]!.artifacts[0]!],
      acceptance_checks: [
        {
          node_id: "worker-a",
          role: "worker",
          check: "implementation is complete",
          passed: true,
          evidence: "",
          uncertain: false,
        },
      ],
      review: null,
      incomplete_work: [
        {
          node_id: "worker-b",
          role: "worker",
          status: "failed",
          error: "runner unavailable",
          reason: "runner unavailable",
        },
      ],
      conflicts: [],
      spend: {
        total_usd: 0.4,
        cap_usd: 2,
        cap_exceeded: false,
        by_node: { planner: 0.1, "worker-a": 0.1, "worker-b": 0.1, reviewer: 0.1 },
      },
      completed_nodes: 3,
      total_nodes: 4,
      generated_at: 2,
    },
    cancelled_at: null,
    cancel_reason: null,
    last_error: null,
    version: 1,
  };
}

describe("SwarmRunPanel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    createRunMutate.mockResolvedValue(sampleRun());
  });

  it("shows the default team form and starts a planner/workers/reviewer run", async () => {
    render(<SwarmRunPanel />);
    fireEvent.change(screen.getByTestId("swarm-goal-input"), {
      target: { value: "Ship the feature" },
    });
    fireEvent.click(screen.getByTestId("swarm-start-run"));
    await waitFor(() => expect(createRunMutate).toHaveBeenCalled());
    const payload = createRunMutate.mock.calls[0]![0] as {
      goal: string;
      nodes: { id: string; writes_workspace?: boolean }[];
    };
    expect(payload.goal).toBe("Ship the feature");
    expect(payload.nodes.map((item) => item.id)).toEqual([
      "planner",
      "worker-a",
      "worker-b",
      "reviewer",
    ]);
    expect(payload.nodes.filter((item) => item.writes_workspace)).toHaveLength(2);
  });

  it("pins the project and assigns each task with its own limits", async () => {
    render(<SwarmRunPanel />);
    const change = (label: string, value: string) =>
      fireEvent.change(screen.getByLabelText(label), { target: { value } });
    change("Goal", "Ship the feature");
    change("Project", "empty");
    expect(screen.getByTestId("swarm-start-run")).toBeDisabled();
    change("Git workspace", "/tmp/repo");
    expect(screen.getByTestId("swarm-start-run")).toBeEnabled();
    change("Project", "p");
    expect(screen.getByLabelText("Git workspace")).toHaveValue("/repo");
    fireEvent.click(screen.getByRole("button", { name: "3 workers" }));
    change("Worker C", "s");
    change("Parallel workers", "1");
    change("Minutes per task", "15");
    change("Retries per task", "0");
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByTestId("swarm-start-run"));
    await waitFor(() => expect(createRunMutate).toHaveBeenCalledOnce());
    const payload = createRunMutate.mock.calls[0]![0];
    expect(payload).toMatchObject({ project_id: "p", max_parallelism: 1 });
    expect(payload.nodes).toHaveLength(5);
    for (const spec of payload.nodes)
      expect(spec).toMatchObject({
        host_id: "h",
        workspace: "/repo",
        timeout_seconds: 900,
        max_retries: 0,
      });
    expect(payload.nodes[3]).toMatchObject({
      bot_id: "s",
      requires_approval: true,
      writes_workspace: true,
    });
    expect(payload.nodes[4]).toMatchObject({
      bot_id: "j",
      depends_on: ["worker-a", "worker-b", "worker-c"],
    });
  });

  it("renders the graph, per-agent output, conflicts, incomplete work and spend", () => {
    const run = sampleRun();
    render(<SwarmRunPanel previewRun={run} />);
    expect(screen.getByTestId("swarm-run-graph")).toBeInTheDocument();
    expect(screen.getAllByTestId("swarm-node")).toHaveLength(4);
    expect(screen.getByTestId("swarm-run-status")).toHaveTextContent("Needs resolution");
    expect(screen.getByTestId("swarm-combined-report")).toHaveTextContent("$0.40 / $2.00");
    expect(screen.getByTestId("swarm-incomplete-work")).toHaveTextContent("worker-b");
    expect(screen.getByTestId("swarm-conflicts")).toHaveTextContent("shared.txt");
    expect(screen.getByTestId("swarm-node-output-planner")).toHaveTextContent("planner output");
    expect(screen.getByTestId("swarm-node-output-reviewer")).toBeInTheDocument();
  });
});
