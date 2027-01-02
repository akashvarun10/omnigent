import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  approveSwarmNode,
  cancelSwarmRun,
  createSwarmRun,
  getSwarmRun,
  listSwarmRuns,
  resolveSwarmConflict,
  resolveSwarmNode,
  retrySwarmNode,
  tickSwarmRun,
  type CreateSwarmRunPayload,
  type SwarmRun,
} from "@/lib/swarmApi";
import { isRetryableRequestError } from "@/lib/queryRetry";

export const SWARM_RUNS_QUERY_KEY = ["swarm-runs"] as const;

export function swarmRunQueryKey(runId: string | null | undefined) {
  return ["swarm-run", runId ?? ""] as const;
}

const ACTIVE_STATUSES = new Set(["queued", "running", "waiting_for_approval", "needs_resolution"]);

export function useSwarmRuns(enabled = true) {
  return useQuery<SwarmRun[]>({
    queryKey: SWARM_RUNS_QUERY_KEY,
    queryFn: ({ signal }) => listSwarmRuns(signal),
    enabled,
    retry: isRetryableRequestError,
    staleTime: 5_000,
    refetchInterval: 5_000,
  });
}

export function useSwarmRun(runId: string | null | undefined, enabled = true) {
  return useQuery<SwarmRun>({
    queryKey: swarmRunQueryKey(runId),
    queryFn: ({ signal }) => getSwarmRun(runId!, signal),
    enabled: enabled && Boolean(runId),
    retry: isRetryableRequestError,
    staleTime: 2_000,
    refetchInterval: (query) => {
      const run = query.state.data;
      return run && ACTIVE_STATUSES.has(run.status) ? 2_000 : false;
    },
  });
}

function useSwarmMutation<TArgs>(
  mutationFn: (args: TArgs) => Promise<SwarmRun>,
  runIdFromArgs: (args: TArgs) => string | null,
) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn,
    onSuccess: (run, args) => {
      void queryClient.invalidateQueries({ queryKey: SWARM_RUNS_QUERY_KEY });
      const runId = runIdFromArgs(args);
      if (runId) {
        queryClient.setQueryData(swarmRunQueryKey(runId), run);
      }
      queryClient.setQueryData(swarmRunQueryKey(run.id), run);
    },
  });
}

export function useCreateSwarmRun(workflowId?: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: CreateSwarmRunPayload) =>
      createSwarmRun({ ...payload, workflow_id: workflowId ?? payload.workflow_id ?? null }),
    onSuccess: (run) => {
      queryClient.setQueryData(swarmRunQueryKey(run.id), run);
      void queryClient.invalidateQueries({ queryKey: SWARM_RUNS_QUERY_KEY });
    },
  });
}

export function useTickSwarmRun() {
  return useSwarmMutation<{ runId: string }>(
    ({ runId }) => tickSwarmRun(runId),
    ({ runId }) => runId,
  );
}

export function useCancelSwarmRun() {
  return useSwarmMutation<{ runId: string; reason?: string }>(
    ({ runId, reason }) => cancelSwarmRun(runId, reason),
    ({ runId }) => runId,
  );
}

export function useRetrySwarmNode() {
  return useSwarmMutation<{ runId: string; nodeId: string }>(
    ({ runId, nodeId }) => retrySwarmNode(runId, nodeId),
    ({ runId }) => runId,
  );
}

export function useApproveSwarmNode() {
  return useSwarmMutation<{ runId: string; nodeId: string; note?: string }>(
    ({ runId, nodeId, note }) => approveSwarmNode(runId, nodeId, note),
    ({ runId }) => runId,
  );
}

export function useResolveSwarmNode() {
  return useSwarmMutation<{ runId: string; nodeId: string; accepted: boolean; note?: string }>(
    ({ runId, nodeId, accepted, note }) => resolveSwarmNode(runId, nodeId, accepted, note),
    ({ runId }) => runId,
  );
}

export function useResolveSwarmConflict() {
  return useSwarmMutation<{ runId: string; conflictId: string; artifactId: string; note?: string }>(
    ({ runId, conflictId, artifactId, note }) =>
      resolveSwarmConflict(runId, conflictId, artifactId, note),
    ({ runId }) => runId,
  );
}
