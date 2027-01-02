import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MissionControlResponse } from "@/lib/missionControlApi";

const listActivityMock = vi.fn();

vi.mock("@/lib/missionControlApi", () => ({
  listMissionControlActivity: (...args: unknown[]) => listActivityMock(...args),
}));

type StatusListener = () => void;
type FrameListener = (frame: { type: string }) => void;
let statusListeners: StatusListener[] = [];
let frameListeners: FrameListener[] = [];
let connected = false;

vi.mock("@/lib/sessionUpdatesSocket", () => ({
  sessionUpdatesSocket: {
    subscribe: (listener: FrameListener) => {
      frameListeners.push(listener);
      return () => {
        frameListeners = frameListeners.filter((entry) => entry !== listener);
      };
    },
    subscribeStatus: (listener: StatusListener) => {
      statusListeners.push(listener);
      return () => {
        statusListeners = statusListeners.filter((entry) => entry !== listener);
      };
    },
    isConnected: () => connected,
  },
}));

import { useMissionControlActivity } from "./useMissionControl";

function response(): MissionControlResponse {
  return {
    items: [
      {
        bot_id: "bot_jarvis",
        slug: "jarvis",
        name: "Jarvis",
        title: "Chief of Staff",
        role: "Chief of Staff",
        avatar_seed: "otto",
        is_primary: true,
        state: "working",
        status: "working",
        active_thread: null,
        active_thread_id: null,
        active_thread_title: null,
        task: null,
        runtime: {
          role: "Chief of Staff",
          harness: "claude-native",
          model: null,
          host_id: null,
          host_name: null,
        },
        harness: "claude-native",
        active_model: null,
        host_id: null,
        host_name: null,
        host_online: null,
        last_event: null,
        last_event_at: null,
        blocked_reason: null,
        pending_approval_count: 0,
        approval: null,
        approval_link: null,
        failed_run: false,
        failed_run_link: null,
        thread_link: null,
        links: { thread: null, approval: null, failed_run: null },
        progress: null,
        progress_completed: null,
        progress_total: null,
        cost_usd: null,
        cost_known: false,
        total_cost_usd: null,
        tokens: null,
        usage_updated_at: null,
        updated_at: 1,
      },
    ],
    next_cursor: null,
    has_more: false,
    total: 1,
    counts: { needs_attention: 0, working: 1, offline: 0, idle: 0 },
    as_of: 1,
  };
}

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  listActivityMock.mockReset();
  listActivityMock.mockResolvedValue(response());
  statusListeners = [];
  frameListeners = [];
  connected = false;
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("useMissionControlActivity", () => {
  it("refreshes on session event frames and clears stale status after reconnect", async () => {
    const { result } = renderHook(() => useMissionControlActivity(), { wrapper });
    await waitFor(() => expect(result.current.rows).toHaveLength(1));
    expect(listActivityMock).toHaveBeenCalledTimes(1);
    expect(result.current.stale).toBe(false);

    act(() => {
      connected = true;
      for (const listener of statusListeners) listener();
    });
    await waitFor(() => expect(listActivityMock).toHaveBeenCalledTimes(1));

    act(() => {
      for (const listener of frameListeners) listener({ type: "changed" });
    });
    await waitFor(() => expect(listActivityMock.mock.calls.length).toBeGreaterThan(1), {
      timeout: 1500,
    });

    act(() => {
      connected = false;
      for (const listener of statusListeners) listener();
    });
    await waitFor(() => expect(result.current.stale).toBe(true));
    // The last loaded snapshot stays visible while stale.
    expect(result.current.rows).toHaveLength(1);

    const callsBeforeReconnect = listActivityMock.mock.calls.length;
    act(() => {
      connected = true;
      for (const listener of statusListeners) listener();
    });
    await waitFor(() => expect(result.current.stale).toBe(false));
    await waitFor(() =>
      expect(listActivityMock.mock.calls.length).toBeGreaterThan(callsBeforeReconnect),
    );
  });
});
