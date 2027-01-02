import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import type * as RoutingModule from "@/lib/routing";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import * as botsApi from "@/lib/botsApi";
import type { BotDetail, BotSummary } from "@/lib/botsApi";
import { BotsPage } from "./BotsPage";

const navigateMock = vi.fn();
vi.mock("@/lib/routing", async (importOriginal) => {
  const actual = await importOriginal<typeof RoutingModule>();
  return { ...actual, useNavigate: () => navigateMock };
});

const jarvisBot: BotSummary = {
  id: "bot_jarvis",
  slug: "jarvis",
  name: "Jarvis",
  title: "Chief of Staff",
  avatar_seed: "otto",
  instructions: "Coordinate bots and projects.",
  is_primary: true,
  default_agent_id: null,
  default_harness: "claude-native",
  default_model: "claude-sonnet-4",
  default_reasoning_effort: "medium",
  execution_mode: "local",
  default_host_id: null,
  default_host_type: "external",
  default_sandbox_provider: null,
  default_workspace: null,
  home_session_id: null,
  thread_session_ids: [],
  linked_project_ids: [],
  allowed_peer_bot_ids: null,
  max_hop_depth: 2,
  created_by_bot_id: null,
  created_at: 1,
  updated_at: 1,
  status: "idle",
  resolved_harness: "claude-native",
  resolved_model: "claude-sonnet-4",
  resolved_reasoning_effort: "medium",
  active_thread_count: 0,
  last_activity_at: 1,
  home_session_title: null,
};

const jarvisDetail: BotDetail = {
  bot: jarvisBot,
  home_session: null,
  threads: [],
  memory: [],
  linked_projects: [],
  recent_exchanges: [],
  routines: [],
};

const switchRuntime = vi.fn();
const ensureSessionMock = vi.fn();
const postEventMock = vi.fn();

vi.mock("@/hooks/useBots", () => ({
  useBotsEnabled: () => true,
  useBots: () => ({ data: [jarvisBot], isLoading: false, error: null }),
  useBot: () => ({ data: jarvisDetail, isLoading: false, error: null }),
  useBotTemplates: () => ({ data: [], isLoading: false }),
  useEnsureBotSession: () => ({ mutateAsync: ensureSessionMock, isPending: false }),
  useCreateBot: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useUpdateBot: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useDeleteBot: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useSwitchBotRuntime: () => ({ mutateAsync: switchRuntime, isPending: false }),
  useMessageBot: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useHandoffBotSession: () => ({ mutateAsync: vi.fn(), isPending: false }),
  usePutBotMemory: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useDeleteBotMemory: () => ({ mutateAsync: vi.fn(), isPending: false }),
  usePutBotCoreMemory: () => ({ mutateAsync: vi.fn(), isPending: false }),
  usePutSharedBotProfile: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useRefreshBotSnapshot: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useRecallBotMemory: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useSetBotSessionNoMemory: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useReviewBotPlaybook: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useSuggestBotPlaybooks: () => ({ mutateAsync: vi.fn(), isPending: false }),
  usePinBotMemory: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useUndoBotMemory: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useBotDreamRuns: () => ({ data: [], isLoading: false }),
  useTriggerBotDream: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useUndoBotDreamRun: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useBotMemoryMetrics: () => ({ data: undefined, isLoading: false }),
  useExportBotMemory: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useImportBotMemory: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock("@/hooks/useAvailableAgents", () => ({
  useAvailableAgents: () => ({
    data: [
      {
        id: "claude",
        name: "claude-native",
        harness: "claude-native",
        display_name: "Claude Code",
      },
      { id: "pi", name: "pi-native", harness: "pi-native", display_name: "Pi" },
    ],
  }),
}));
vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({ data: [{ host_id: "mac", status: "online", name: "Mac" }] }),
  useHostModelOptions: (host: string, harness: string, enabled: boolean) => ({
    data:
      enabled && host === "mac" && harness === "pi-native"
        ? [
            { id: "provider/alpha", displayName: "Alpha" },
            { id: "provider/beta", displayName: "Beta" },
          ]
        : undefined,
  }),
}));

vi.mock("@/hooks/useProjects", () => ({
  useProjects: () => ({ data: [] }),
}));
vi.mock("@/hooks/usePermissions", () => ({
  useCanEdit: () => true,
}));
vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionRunnerOnline: () => true,
}));
vi.mock("@/hooks/useSession", () => ({
  useSession: () => ({ session: null, isLoading: false, error: null }),
}));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  launchRunner: vi.fn().mockResolvedValue(undefined),
  postEvent: (...args: unknown[]) => postEventMock(...args),
}));
vi.mock("@/components/chat/FullSessionChat", () => ({
  FullSessionChat: ({ sessionId }: { sessionId: string }) => (
    <div data-testid="mock-full-session-chat">Session {sessionId}</div>
  ),
}));

function renderPage(initialEntry = "/bots", nativeRouting = false) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, bots: true, native_provider_routing: nativeRouting }}
      >
        <TooltipProvider>
          <MemoryRouter initialEntries={[initialEntry]}>
            <Routes>
              <Route path="/bots" element={<BotsPage />} />
              <Route path="/bots/:botId" element={<BotsPage />} />
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  switchRuntime.mockReset();
  navigateMock.mockReset();
  ensureSessionMock.mockReset();
  postEventMock.mockReset();
});

afterEach(() => {
  cleanup();
});

describe("BotsPage", () => {
  it("selects Jarvis by default and shows Chief of Staff badge, runtime pill, and welcome canvas", () => {
    renderPage("/bots");

    expect(screen.getByTestId("bots-page")).toBeInTheDocument();
    expect(screen.getByTestId("bot-chief-of-staff-badge")).toBeInTheDocument();
    expect(screen.getByTestId("bot-header-create-bot")).toBeInTheDocument();
    expect(screen.getByTestId("bot-runtime-pill")).toHaveTextContent("claude-native");
    expect(screen.getByTestId("bot-welcome-canvas")).toBeInTheDocument();
  });

  it("ensures a session and sends the opening prompt from the welcome composer", async () => {
    ensureSessionMock.mockResolvedValue({
      bot: jarvisBot,
      session: { id: "conv_jarvis_1", host_id: null },
      session_id: "conv_jarvis_1",
      created: true,
    });
    postEventMock.mockResolvedValue({});

    renderPage("/bots");

    fireEvent.change(screen.getByTestId("bot-welcome-composer"), {
      target: { value: "Summarize my active projects" },
    });
    fireEvent.click(screen.getByTestId("bot-welcome-send"));

    await waitFor(() => {
      expect(ensureSessionMock).toHaveBeenCalledWith({
        botId: "bot_jarvis",
        payload: { create_topic_thread: false },
      });
    });
    await waitFor(() => {
      expect(postEventMock).toHaveBeenCalledWith(
        "conv_jarvis_1",
        {
          type: "message",
          data: {
            role: "user",
            content: [{ type: "input_text", text: "Summarize my active projects" }],
          },
        },
        { holdWhenHostOffline: true },
      );
    });
  });

  it("previews a routing decision without switching on Enter", async () => {
    const route = vi.spyOn(botsApi, "recommendBotRuntime").mockResolvedValue({
      harness: "pi-native",
      model: "provider/beta",
      rationale: "Fast for a price check.",
    });
    try {
      renderPage("/bots", true);
      fireEvent.click(screen.getByTestId("bot-switch-runtime-button"));
      const input = screen.getByPlaceholderText("Describe the task");
      fireEvent.change(input, { target: { value: "Check price" } });
      fireEvent.keyDown(input, { key: "Enter" });
      expect(await screen.findByText("Fast for a price check.")).toBeInTheDocument();
      expect(route).toHaveBeenCalledWith("bot_jarvis", "mac", "Check price");
      fireEvent.click(screen.getByText("Use suggestion"));
      expect(screen.getByTestId("bot-runtime-switch-model-select")).toHaveTextContent("Beta");
      expect(switchRuntime).not.toHaveBeenCalled();
    } finally {
      route.mockRestore();
    }
  });

  it("reviews the saved Pi model while the current home still runs Claude", async () => {
    jarvisDetail.home_session = {
      id: "home",
      title: null,
      agent_id: "claude",
      harness: "claude-native",
      host_id: "mac",
    };
    jarvisDetail.bot = {
      ...jarvisBot,
      default_agent_id: "pi",
      default_model: "provider/beta",
      default_reasoning_effort: "low",
    };
    try {
      renderPage();
      fireEvent.click(screen.getByRole("button", { name: "Review switch" }));
      expect(screen.getByTestId("bot-runtime-switch-harness-select")).toHaveTextContent("Pi");
      expect(screen.getByTestId("bot-runtime-switch-model-select")).toHaveTextContent("Beta");
      expect(switchRuntime).not.toHaveBeenCalled();
    } finally {
      jarvisDetail.home_session = null;
      jarvisDetail.bot = jarvisBot;
    }
  });

  it("clears the prior override and submits a searched Pi model by ID", async () => {
    switchRuntime.mockResolvedValue({ switched_in_place: false, session_id: "pi-session" });
    renderPage();
    fireEvent.click(screen.getByTestId("bot-switch-runtime-button"));
    const trigger = screen.getByTestId("bot-runtime-switch-harness-select");
    fireEvent.pointerDown(trigger, new MouseEvent("pointerdown", { bubbles: true, button: 0 }));
    fireEvent.click(trigger);
    fireEvent.click(await screen.findByRole("option", { name: /Pi/ }));
    const picker = screen.getByTestId("bot-runtime-switch-model-select");
    expect(picker.textContent).toBe("Harness default");
    fireEvent.click(picker);
    expect(screen.getByText("Alpha")).toBeTruthy();
    fireEvent.change(screen.getByPlaceholderText("Search models or enter an ID…"), {
      target: { value: "beta" },
    });
    expect(screen.queryByText("Alpha")).toBeNull();
    fireEvent.click(screen.getByText("Beta"));
    fireEvent.click(screen.getByTestId("bot-runtime-switch-submit"));
    expect(switchRuntime).toHaveBeenCalledWith({
      botId: jarvisBot.id,
      payload: expect.objectContaining({
        agent_id: "pi",
        host_id: "mac",
        model_override: "provider/beta",
        reasoning_effort: null,
      }),
    });
  });

  it("opens create bot, runtime switch, delegate, and inspector controls", () => {
    renderPage("/bots");

    fireEvent.click(screen.getByTestId("bot-header-create-bot"));
    expect(screen.getByTestId("create-bot-dialog")).toBeInTheDocument();
    fireEvent.keyDown(document, { key: "Escape" });

    fireEvent.click(screen.getByTestId("bot-switch-runtime-button"));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    fireEvent.keyDown(document, { key: "Escape" });

    fireEvent.click(screen.getByTestId("bot-delegate-button"));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    fireEvent.keyDown(document, { key: "Escape" });

    fireEvent.click(screen.getByTestId("bot-inspector-toggle"));
    expect(screen.getByTestId("bot-inspector-toggle")).toHaveAttribute("aria-pressed", "true");
  });
});
