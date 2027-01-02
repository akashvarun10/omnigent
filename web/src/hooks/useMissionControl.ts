import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useInfiniteQuery, useQueryClient } from "@tanstack/react-query";
import {
  listMissionControlActivity,
  type MissionControlBotActivity,
  type MissionControlResponse,
} from "@/lib/missionControlApi";
import { sessionUpdatesSocket } from "@/lib/sessionUpdatesSocket";
import { isRetryableRequestError } from "@/lib/queryRetry";

export const MISSION_CONTROL_QUERY_KEY = ["mission-control", "activity"] as const;

const REFRESH_DEBOUNCE_MS = 350;

export interface MissionControlActivityState {
  rows: MissionControlBotActivity[];
  counts: MissionControlResponse["counts"];
  asOf: number | null;
  stale: boolean;
  isLoading: boolean;
  isFetching: boolean;
  isError: boolean;
  error: unknown;
  hasNextPage: boolean;
  isFetchingNextPage: boolean;
  fetchNextPage: () => Promise<unknown>;
  refresh: () => Promise<unknown>;
  lastUpdatedAt: number;
}

/**
 * One batched activity query for the whole page. Refreshes changed rows when
 * session events arrive, resyncs after a reconnect, and marks the loaded rows
 * stale while the push stream or network is down.
 */
export function useMissionControlActivity(): MissionControlActivityState {
  const queryClient = useQueryClient();
  const query = useInfiniteQuery<MissionControlResponse>({
    queryKey: MISSION_CONTROL_QUERY_KEY,
    queryFn: ({ signal, pageParam }) =>
      listMissionControlActivity({
        limit: 50,
        after: typeof pageParam === "string" ? pageParam : null,
        signal,
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (lastPage) => (lastPage.has_more ? lastPage.next_cursor : undefined),
    retry: isRetryableRequestError,
    staleTime: 5_000,
    // The push stream refreshes watched changes; this low-rate reconcile folds
    // in in-memory host/runner liveness changes the stream does not carry.
    refetchInterval: 15_000,
  });

  const [streamDown, setStreamDown] = useState(
    () => typeof navigator !== "undefined" && navigator.onLine === false,
  );
  const [offline, setOffline] = useState(
    () => typeof navigator !== "undefined" && navigator.onLine === false,
  );
  const wasConnectedRef = useRef<boolean | null>(null);
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const refetchRef = useRef(query.refetch);
  refetchRef.current = query.refetch;

  const resync = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: MISSION_CONTROL_QUERY_KEY });
  }, [queryClient]);

  useEffect(() => {
    const scheduleRefresh = () => {
      if (debounceRef.current !== null) clearTimeout(debounceRef.current);
      debounceRef.current = setTimeout(() => {
        debounceRef.current = null;
        refetchRef.current();
      }, REFRESH_DEBOUNCE_MS);
    };

    const unsubscribeFrames = sessionUpdatesSocket.subscribe((frame) => {
      if (frame.type === "changed" || frame.type === "snapshot" || frame.type === "removed") {
        scheduleRefresh();
      }
    });
    const unsubscribeStatus = sessionUpdatesSocket.subscribeStatus(() => {
      const connected = sessionUpdatesSocket.isConnected();
      const wasConnected = wasConnectedRef.current;
      wasConnectedRef.current = connected;
      if (!connected) {
        if (wasConnected === true) setStreamDown(true);
        return;
      }
      setStreamDown(false);
      if (wasConnected === false) resync();
    });

    const onOnline = () => {
      setOffline(false);
      resync();
    };
    const onOffline = () => setOffline(true);
    const onVisibility = () => {
      if (document.visibilityState === "visible" && typeof navigator !== "undefined") {
        if (navigator.onLine !== false) resync();
      }
    };
    window.addEventListener("online", onOnline);
    window.addEventListener("offline", onOffline);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      if (debounceRef.current !== null) clearTimeout(debounceRef.current);
      unsubscribeFrames();
      unsubscribeStatus();
      window.removeEventListener("online", onOnline);
      window.removeEventListener("offline", onOffline);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [resync]);

  const pages = useMemo(() => query.data?.pages ?? [], [query.data?.pages]);
  const rows = useMemo(() => pages.flatMap((page) => page.items ?? []), [pages]);
  const latest = pages.at(-1);
  const counts = latest?.counts ?? {
    needs_attention: 0,
    working: 0,
    offline: 0,
    idle: 0,
  };
  const asOf = latest?.as_of ?? null;

  // Stale means the rows on screen may no longer match the server: the push
  // stream dropped, the browser is offline, or the last refetch failed.
  const stale = streamDown || offline || (query.isError && query.data !== undefined);

  return {
    rows,
    counts,
    asOf,
    stale,
    isLoading: query.isLoading,
    isFetching: query.isFetching,
    isError: query.isError,
    error: query.error,
    hasNextPage: query.hasNextPage,
    isFetchingNextPage: query.isFetchingNextPage,
    fetchNextPage: () => query.fetchNextPage(),
    refresh: () => query.refetch(),
    lastUpdatedAt: query.dataUpdatedAt,
  };
}
