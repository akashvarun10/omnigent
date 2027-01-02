import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  createBot,
  deleteBot,
  deleteBotMemory,
  ensureBotSession,
  exportBotMemory,
  getBot,
  getBotMemoryMetrics,
  getBotProjectContext,
  handoffBotSession,
  importBotMemory,
  listBotDreamRuns,
  listBotExchanges,
  listBotMemory,
  listBots,
  listBotTemplates,
  messageBot,
  patchBotMemory,
  pinBotMemory,
  putBotCoreMemory,
  putBotMemory,
  putSharedBotProfile,
  recallBotMemory,
  refreshBotSnapshot,
  reviewBotPlaybook,
  setBotSessionNoMemory,
  suggestBotPlaybooks,
  switchBotRuntime,
  triggerBotDream,
  undoBotDreamRun,
  undoBotMemory,
  updateBot,
  type BotDetail,
  type BotDreamRunRecord,
  type BotExchangeRecord,
  type BotMemoryEntry,
  type BotMemoryMetrics,
  type BotProjectContextResponse,
  type BotSummary,
  type BotTemplate,
  type CreateBotPayload,
  type EnsureBotSessionPayload,
  type HandoffBotSessionPayload,
  type MessageBotPayload,
  type PatchBotMemoryPayload,
  type PutBotMemoryPayload,
  type ReviewBotPlaybookPayload,
  type PutCuratedMemoryPayload,
  type SwitchBotRuntimePayload,
  type UpdateBotPayload,
} from "@/lib/botsApi";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isRetryableRequestError } from "@/lib/queryRetry";

export const BOTS_QUERY_KEY = ["bots"] as const;
export const BOT_TEMPLATES_QUERY_KEY = ["bot-templates"] as const;

export function botQueryKey(botId: string): readonly [string, string] {
  return ["bot", botId];
}

export function useBotsEnabled(): boolean {
  const info = useServerInfo();
  return info !== "loading" && info.bots === true;
}

export function useBots(options?: { enabled?: boolean }) {
  const botsEnabled = useBotsEnabled();
  return useQuery<BotSummary[]>({
    queryKey: BOTS_QUERY_KEY,
    queryFn: ({ signal }) => listBots(signal),
    enabled: botsEnabled && (options?.enabled ?? true),
    retry: isRetryableRequestError,
    staleTime: 15_000,
  });
}

export function useBot(botId: string | null | undefined) {
  const botsEnabled = useBotsEnabled();
  return useQuery<BotDetail>({
    queryKey: ["bot", botId ?? ""],
    queryFn: ({ signal }) => getBot(botId!, signal),
    enabled: botsEnabled && Boolean(botId),
    retry: isRetryableRequestError,
    staleTime: 10_000,
    // A bot can change its own defaults during a chat turn.
    refetchInterval: 15_000,
  });
}

export function useBotTemplates(enabled = true) {
  const botsEnabled = useBotsEnabled();
  return useQuery<BotTemplate[]>({
    queryKey: BOT_TEMPLATES_QUERY_KEY,
    queryFn: ({ signal }) => listBotTemplates(signal),
    enabled: botsEnabled && enabled,
    retry: isRetryableRequestError,
    staleTime: 5 * 60_000,
  });
}

export function useBotExchanges(botId: string | null | undefined, scope?: string, limit?: number) {
  const botsEnabled = useBotsEnabled();
  return useQuery<BotExchangeRecord[]>({
    queryKey: ["bot", botId ?? "", "exchanges", scope ?? "self", limit ?? 50],
    queryFn: ({ signal }) => listBotExchanges(botId!, scope, limit, signal),
    enabled: botsEnabled && Boolean(botId),
    retry: isRetryableRequestError,
    staleTime: 10_000,
  });
}

export function useBotMemory(botId: string | null | undefined, enabled = true) {
  const botsEnabled = useBotsEnabled();
  return useQuery<BotMemoryEntry[]>({
    queryKey: ["bot", botId ?? "", "memory"],
    queryFn: ({ signal }) => listBotMemory(botId!, signal),
    enabled: botsEnabled && Boolean(botId) && enabled,
    retry: isRetryableRequestError,
    staleTime: 15_000,
  });
}

export function useBotProjectContext(
  botId: string | null | undefined,
  projectId: string | null | undefined,
  enabled = true,
) {
  const botsEnabled = useBotsEnabled();
  return useQuery<BotProjectContextResponse>({
    queryKey: ["bot", botId ?? "", "project-context", projectId ?? ""],
    queryFn: ({ signal }) => getBotProjectContext(botId!, projectId!, signal),
    enabled: botsEnabled && Boolean(botId) && Boolean(projectId) && enabled,
    retry: isRetryableRequestError,
    staleTime: 30_000,
  });
}

export function useCreateBot() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: CreateBotPayload) => createBot(payload),
    onSuccess: (created) => {
      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: botQueryKey(created.id) });
    },
  });
}

export function useUpdateBot() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ botId, payload }: { botId: string; payload: UpdateBotPayload }) =>
      updateBot(botId, payload),
    onSuccess: (_updated, { botId }) => {
      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
    },
  });
}

export function useDeleteBot() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (botId: string) => deleteBot(botId),
    onSuccess: (_data, botId) => {
      queryClient.removeQueries({ queryKey: botQueryKey(botId) });
      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
    },
  });
}

export function useEnsureBotSession() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ botId, payload }: { botId: string; payload?: EnsureBotSessionPayload }) =>
      ensureBotSession(botId, payload),
    onSuccess: (_result, { botId }) => {
      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
    },
  });
}

export function useSwitchBotRuntime() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ botId, payload }: { botId: string; payload: SwitchBotRuntimePayload }) =>
      switchBotRuntime(botId, payload),
    onSuccess: (_result, { botId }) => {
      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
    },
  });
}

export function useMessageBot() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      targetBotId,
      payload,
    }: {
      targetBotId: string;
      payload: MessageBotPayload;
      sourceBotId?: string;
    }) => messageBot(targetBotId, payload),
    onSuccess: (_result, { targetBotId, sourceBotId }) => {
      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: botQueryKey(targetBotId) });
      if (sourceBotId) {
        void queryClient.invalidateQueries({ queryKey: botQueryKey(sourceBotId) });
      }
    },
  });
}

export function useHandoffBotSession() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ botId, payload }: { botId: string; payload: HandoffBotSessionPayload }) =>
      handoffBotSession(botId, payload),
    onSuccess: (_result, { botId }) => {
      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
    },
  });
}

export function usePutBotMemory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ botId, payload }: { botId: string; payload: PutBotMemoryPayload }) =>
      putBotMemory(botId, payload),
    onSuccess: (_entry, { botId }) => {
      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
      void queryClient.invalidateQueries({ queryKey: ["bot", botId, "memory"] });
    },
  });
}

export function useDeleteBotMemory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ botId, path }: { botId: string; path: string }) => deleteBotMemory(botId, path),
    onSuccess: (_data, { botId }) => {
      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
      void queryClient.invalidateQueries({ queryKey: ["bot", botId, "memory"] });
    },
  });
}

export function usePutBotCoreMemory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ botId, payload }: { botId: string; payload: PutCuratedMemoryPayload }) =>
      putBotCoreMemory(botId, payload),
    onSuccess: (_state, { botId }) => {
      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
    },
  });
}

export function usePutSharedBotProfile() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: PutCuratedMemoryPayload) => putSharedBotProfile(payload),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: ["bot"] });
    },
  });
}

export function useRefreshBotSnapshot() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ botId, sessionId }: { botId: string; sessionId?: string | null }) =>
      refreshBotSnapshot(botId, sessionId),
    onSuccess: (_state, { botId }) => {
      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
    },
  });
}

export function usePatchBotMemory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ botId, payload }: { botId: string; payload: PatchBotMemoryPayload }) =>
      patchBotMemory(botId, payload),
    onSuccess: (_res, { botId }) => {
      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
    },
  });
}

export function useRecallBotMemory() {
  return useMutation({
    mutationFn: ({
      botId,
      query,
      include_projects,
      limit,
    }: {
      botId: string;
      query: string;
      include_projects?: boolean;
      limit?: number;
    }) => recallBotMemory(botId, { query, include_projects, limit }),
  });
}

export function useSetBotSessionNoMemory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      botId,
      sessionId,
      enabled,
    }: {
      botId: string;
      sessionId: string;
      enabled: boolean;
    }) => setBotSessionNoMemory(botId, sessionId, enabled),
    onSuccess: (_res, { botId }) => {
      void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
    },
  });
}

export function useReviewBotPlaybook() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      botId,
      path,
      decision,
      content,
      description,
      version,
      shared_with_bot_ids,
    }: { botId: string } & ReviewBotPlaybookPayload) =>
      reviewBotPlaybook(botId, {
        path,
        decision,
        content,
        description,
        version,
        shared_with_bot_ids,
      }),
    onSuccess: (_entry, { botId }) => {
      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
    },
  });
}

export function useSuggestBotPlaybooks() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      botId,
      session_ids,
      min_runs,
    }: {
      botId: string;
      session_ids?: string[];
      min_runs?: number;
    }) => suggestBotPlaybooks(botId, { session_ids, min_runs }),
    onSuccess: (_result, { botId }) => {
      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
    },
  });
}

export function usePinBotMemory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ botId, path, pinned }: { botId: string; path: string; pinned: boolean }) =>
      pinBotMemory(botId, { path, pinned }),
    onSuccess: (_entry, { botId }) => {
      void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
    },
  });
}

export function useUndoBotMemory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ botId, path }: { botId: string; path: string }) => undoBotMemory(botId, path),
    onSuccess: (_entry, { botId }) => {
      void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
    },
  });
}

export function botDreamRunsQueryKey(botId: string) {
  return ["bots", botId, "dream-runs"] as const;
}

export function useBotDreamRuns(botId: string | undefined, enabled = true) {
  const botsEnabled = useBotsEnabled();
  return useQuery<BotDreamRunRecord[]>({
    queryKey: botDreamRunsQueryKey(botId ?? ""),
    queryFn: ({ signal }) => listBotDreamRuns(botId!, 20, signal),
    enabled: botsEnabled && Boolean(botId) && enabled,
    staleTime: 10_000,
    retry: (failureCount, error) => failureCount < 2 && isRetryableRequestError(error),
  });
}

export function useTriggerBotDream() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ botId, trigger }: { botId: string; trigger?: "manual" | "scheduled" }) =>
      triggerBotDream(botId, trigger ?? "manual"),
    onSuccess: (_run, { botId }) => {
      void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
      void queryClient.invalidateQueries({ queryKey: botDreamRunsQueryKey(botId) });
    },
  });
}

export function useUndoBotDreamRun() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ botId, runId }: { botId: string; runId: string }) =>
      undoBotDreamRun(botId, runId),
    onSuccess: (_run, { botId }) => {
      void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
      void queryClient.invalidateQueries({ queryKey: botDreamRunsQueryKey(botId) });
    },
  });
}

export function botMemoryMetricsQueryKey(botId: string) {
  return ["bots", botId, "memory-metrics"] as const;
}

export function useBotMemoryMetrics(botId: string | undefined, enabled = true) {
  const botsEnabled = useBotsEnabled();
  return useQuery<BotMemoryMetrics>({
    queryKey: botMemoryMetricsQueryKey(botId ?? ""),
    queryFn: ({ signal }) => getBotMemoryMetrics(botId!, signal),
    enabled: botsEnabled && Boolean(botId) && enabled,
    staleTime: 10_000,
    retry: (failureCount, error) => failureCount < 2 && isRetryableRequestError(error),
  });
}

export function useExportBotMemory() {
  return useMutation({
    mutationFn: ({ botId, format }: { botId: string; format: "json" | "markdown" }) =>
      exportBotMemory(botId, format),
  });
}

export function useImportBotMemory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      botId,
      bundle,
      replaceExisting,
    }: {
      botId: string;
      bundle: Record<string, unknown>;
      replaceExisting?: boolean;
    }) => importBotMemory(botId, { bundle, replace_existing: replaceExisting ?? false }),
    onSuccess: (_res, { botId }) => {
      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
      void queryClient.invalidateQueries({ queryKey: botMemoryMetricsQueryKey(botId) });
    },
  });
}
