import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { BotDetail, BotSummary } from "@/lib/botsApi";
import { BotInspectorPanel } from "./BotInspectorPanel";

const updateBotMutateMock = vi.fn();
const putCoreMutateMock = vi.fn();
const putProfileMutateMock = vi.fn();
const refreshSnapshotMutateMock = vi.fn();
const putMemoryMutateMock = vi.fn();
const deleteMemoryMutateMock = vi.fn();
const recallMutateMock = vi.fn();
const reviewPlaybookMutateMock = vi.fn();
const suggestPlaybookMutateMock = vi.fn();
const pinMemoryMutateMock = vi.fn();
const undoMemoryMutateMock = vi.fn();
const triggerDreamMutateMock = vi.fn();
const undoDreamMutateMock = vi.fn();
const exportMemoryMutateMock = vi.fn();
const importMemoryMutateMock = vi.fn();

const memoryMetricsFixture = {
  bot_id: "bot_jarvis",
  core_memory: { count: 1, char_count: 35, char_limit: 2200, usage_percent: 2 },
  shared_profile: { enabled: true, count: 1, char_count: 22, char_limit: 1400, usage_percent: 2 },
  entries: { total: 1, active: 1, staged: 0, archived: 0, pinned: 0, playbooks: 0, working: 0 },
  snapshot: { session_id: "sess_home_1", frozen_at: 1700000000, stale: false, prefix_cached: true },
  dream: {
    enabled: true,
    total_runs: 1,
    total_mutations: 1,
    total_undos: 0,
    last_run_at: 1700000002,
  },
  provider: {
    provider: "local" as const,
    hindsight_available: false,
    recall_mode: "off" as const,
    bank_id: "omnigent-w0-bot_local_bot_jarvis-1234567890",
  },
};

const dreamRunsFixture = [
  {
    id: "drm_1",
    bot_id: "bot_jarvis",
    trigger: "manual" as const,
    started_at: 1700000000,
    finished_at: 1700000002,
    entries_checked: 3,
    entries_changed: 1,
    mutations: [
      {
        path: "topics/consolidated.md",
        action: "folded" as const,
        summary: "Folded 1 working note(s)",
        before_content: null,
        after_content: "- Prefer concise diffs.",
        before_status: null,
        after_status: "active",
      },
    ],
    undone_at: null,
  },
];

vi.mock("@/hooks/useBots", () => ({
  useBots: () => ({ data: [], isLoading: false, error: null }),
  useUpdateBot: () => ({ mutateAsync: updateBotMutateMock, isPending: false }),
  useDeleteBot: () => ({ mutateAsync: vi.fn(), isPending: false }),
  usePutBotMemory: () => ({ mutateAsync: putMemoryMutateMock, isPending: false }),
  useDeleteBotMemory: () => ({ mutateAsync: deleteMemoryMutateMock, isPending: false }),
  usePutBotCoreMemory: () => ({ mutateAsync: putCoreMutateMock, isPending: false }),
  usePutSharedBotProfile: () => ({ mutateAsync: putProfileMutateMock, isPending: false }),
  useRefreshBotSnapshot: () => ({ mutateAsync: refreshSnapshotMutateMock, isPending: false }),
  useRecallBotMemory: () => ({ mutateAsync: recallMutateMock, isPending: false }),
  useReviewBotPlaybook: () => ({ mutateAsync: reviewPlaybookMutateMock, isPending: false }),
  useSuggestBotPlaybooks: () => ({ mutateAsync: suggestPlaybookMutateMock, isPending: false }),
  usePinBotMemory: () => ({ mutateAsync: pinMemoryMutateMock, isPending: false }),
  useUndoBotMemory: () => ({ mutateAsync: undoMemoryMutateMock, isPending: false }),
  useBotDreamRuns: () => ({ data: dreamRunsFixture, isLoading: false }),
  useTriggerBotDream: () => ({ mutateAsync: triggerDreamMutateMock, isPending: false }),
  useUndoBotDreamRun: () => ({ mutateAsync: undoDreamMutateMock, isPending: false }),
  useBotMemoryMetrics: () => ({ data: memoryMetricsFixture, isLoading: false }),
  useExportBotMemory: () => ({ mutateAsync: exportMemoryMutateMock, isPending: false }),
  useImportBotMemory: () => ({ mutateAsync: importMemoryMutateMock, isPending: false }),
}));

vi.mock("@/hooks/useAvailableAgents", () => ({
  useAvailableAgents: () => ({ data: [] }),
}));
vi.mock("@/hooks/useConversations", () => ({
  useProjects: () => ({ data: [] }),
}));
vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({ data: [] }),
}));

const baseBot: BotSummary = {
  id: "bot_jarvis",
  slug: "jarvis",
  name: "Jarvis",
  title: "Chief of Staff",
  avatar_seed: "otto",
  instructions: "Coordinate work.",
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
  home_session_id: "sess_home_1",
  thread_session_ids: [],
  linked_project_ids: [],
  allowed_peer_bot_ids: null,
  max_hop_depth: 2,
  use_shared_profile: true,
  created_by_bot_id: null,
  created_at: 1,
  updated_at: 1,
  status: "idle",
  resolved_harness: "claude-native",
  resolved_model: "claude-sonnet-4",
  resolved_reasoning_effort: "medium",
  active_thread_count: 0,
  last_activity_at: 1,
  home_session_title: "Jarvis Home",
};

const baseDetail: BotDetail = {
  bot: baseBot,
  home_session: null,
  threads: [],
  memory: [
    {
      path: "topics/releases.md",
      description: "Release checklist",
      content: "Run tests before merging.",
      updated_at: 10,
    },
  ],
  core_memory: {
    entries: ["Always verify tests before merging"],
    char_count: 35,
    char_limit: 2200,
    usage_percent: 2,
    updated_at: 10,
    bot_id: "bot_jarvis",
  },
  shared_profile: {
    entries: ["Prefer concise answers"],
    char_count: 22,
    char_limit: 1400,
    usage_percent: 2,
    updated_at: 10,
  },
  snapshot: {
    session_id: "sess_home_1",
    frozen_at: 100,
    stale: true,
  },
  linked_projects: [],
  recent_exchanges: [],
  routines: [],
};

function renderInspector(detail: BotDetail = baseDetail) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <TooltipProvider>
        <MemoryRouter>
          <BotInspectorPanel detail={detail} />
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
}

describe("BotInspectorPanel Phase 0 Memory UI", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    putCoreMutateMock.mockResolvedValue(baseDetail.core_memory);
    putProfileMutateMock.mockResolvedValue(baseDetail.shared_profile);
    refreshSnapshotMutateMock.mockResolvedValue({
      session_id: "sess_home_1",
      frozen_at: 200,
      stale: false,
    });
    updateBotMutateMock.mockResolvedValue(baseBot);
    putMemoryMutateMock.mockResolvedValue(baseDetail.memory[0]);
    deleteMemoryMutateMock.mockResolvedValue({ deleted: true });
  });

  afterEach(() => {
    cleanup();
  });

  it("renders stale snapshot banner, refreshes snapshot, and manages core memory with guard errors", async () => {
    const user = userEvent.setup();
    renderInspector();

    await user.click(screen.getByRole("tab", { name: /memory/i }));

    expect(screen.getByText(/memory updated since session start/i)).toBeInTheDocument();
    expect(screen.getByTestId("bot-core-budget-meter")).toHaveTextContent("2% — 35 / 2,200 chars");
    expect(screen.getByTestId("bot-core-entry-0")).toHaveTextContent(
      "Always verify tests before merging",
    );

    await user.click(screen.getByTestId("bot-snapshot-refresh"));
    await waitFor(() => {
      expect(refreshSnapshotMutateMock).toHaveBeenCalledWith({
        botId: "bot_jarvis",
        sessionId: "sess_home_1",
      });
    });

    // Save a new core fact
    fireEvent.change(screen.getByTestId("bot-core-input"), {
      target: { value: "Delegate security audits to Security Auditor" },
    });
    await user.click(screen.getByTestId("bot-core-save"));
    await waitFor(() => {
      expect(putCoreMutateMock).toHaveBeenCalledWith({
        botId: "bot_jarvis",
        payload: {
          entries: [
            "Always verify tests before merging",
            "Delegate security audits to Security Auditor",
          ],
        },
      });
    });

    // Surface guard rejection cleanly in role="alert"
    putCoreMutateMock.mockRejectedValueOnce(
      new Error("Memory write blocked: credentials and secrets must not be stored in bot memory"),
    );
    fireEvent.change(screen.getByTestId("bot-core-input"), {
      target: { value: "my sk-proj-secret" },
    });
    await user.click(screen.getByTestId("bot-core-save"));
    expect(await screen.findByRole("alert")).toHaveTextContent(/credentials and secrets/i);
  });

  it("toggles shared profile inheritance and preserves Topics memory CRUD", async () => {
    const user = userEvent.setup();
    renderInspector();

    await user.click(screen.getByRole("tab", { name: /memory/i }));
    await user.click(screen.getByTestId("bot-memory-subtab-profile"));

    expect(screen.getByTestId("bot-profile-budget-meter")).toHaveTextContent(
      "2% — 22 / 1,400 chars",
    );
    await user.click(screen.getByTestId("bot-shared-profile-toggle"));
    await waitFor(() => {
      expect(updateBotMutateMock).toHaveBeenCalledWith({
        botId: "bot_jarvis",
        payload: { use_shared_profile: false },
      });
    });

    await user.click(screen.getByTestId("bot-memory-subtab-topics"));
    expect(screen.getByTestId("bot-memory-path-input")).toBeInTheDocument();
    expect(screen.getByText("topics/releases.md")).toBeInTheDocument();
    fireEvent.change(screen.getByTestId("bot-memory-path-input"), {
      target: { value: "topics/conventions.md" },
    });
    fireEvent.change(screen.getByTestId("bot-memory-content-input"), {
      target: { value: "Use strict TypeScript." },
    });
    await user.click(screen.getByTestId("bot-memory-save"));
    await waitFor(() => {
      expect(putMemoryMutateMock).toHaveBeenCalledWith({
        botId: "bot_jarvis",
        payload: {
          path: "topics/conventions.md",
          content: "Use strict TypeScript.",
          description: "",
        },
      });
    });

    // Episodic recall search
    recallMutateMock.mockResolvedValueOnce({
      query: "zephyr",
      searched_session_count: 2,
      matches: [
        {
          session_id: "sess_home_1",
          session_title: "Jarvis Home",
          item_id: "item_1",
          role: "user",
          snippet: "We chose zephyr protocol for telemetry streaming.",
          created_at: 100,
          scope: "bot",
        },
      ],
    });
    fireEvent.change(screen.getByTestId("bot-recall-input"), {
      target: { value: "zephyr" },
    });
    await user.click(screen.getByTestId("bot-recall-submit"));
    expect(await screen.findByTestId("bot-recall-results")).toHaveTextContent(/zephyr protocol/i);
  });

  it("renders staged playbook queue and approves staged playbooks", async () => {
    const user = userEvent.setup();
    reviewPlaybookMutateMock.mockResolvedValueOnce({
      path: "playbooks/pr-release.md",
      description: "PR release gates",
      content: "## When to Use\nPRs\n## Procedure\nTest\n## Pitfalls\nNone\n## Verification\nGreen",
      updated_at: 20,
      kind: "playbook",
      status: "active",
      source_kind: "bot",
    });
    const withPlaybook: BotDetail = {
      ...baseDetail,
      memory: [
        ...baseDetail.memory,
        {
          path: "playbooks/pr-release.md",
          description: "PR release gates",
          content:
            "## When to Use\nPRs\n## Procedure\nTest\n## Pitfalls\nNone\n## Verification\nGreen",
          updated_at: 15,
          kind: "playbook",
          status: "staged",
          source_kind: "bot",
        },
      ],
    };
    renderInspector(withPlaybook);
    await user.click(screen.getByRole("tab", { name: /memory/i }));
    await user.click(screen.getByTestId("bot-memory-subtab-playbooks"));

    expect(screen.getByTestId("bot-playbook-card-playbooks/pr-release.md")).toBeInTheDocument();
    await user.click(screen.getByTestId("bot-playbook-approve-playbooks/pr-release.md"));
    await waitFor(() => {
      expect(reviewPlaybookMutateMock).toHaveBeenCalledWith({
        botId: "bot_jarvis",
        path: "playbooks/pr-release.md",
        decision: "approve",
      });
    });
  });

  it("suggests drafts from runs, edits a draft, and shares an approved playbook", async () => {
    const user = userEvent.setup();
    suggestPlaybookMutateMock.mockResolvedValueOnce({
      bot_id: "bot_jarvis",
      scanned_runs: 2,
      eligible_groups: 1,
      created: 1,
      updated: 0,
      drafts: [],
    });
    reviewPlaybookMutateMock.mockResolvedValue({
      path: "playbooks/pr-release.md",
      description: "PR release gates",
      content: "## When to Use\nPRs\n## Procedure\nTest\n## Pitfalls\nNone\n## Verification\nGreen",
      updated_at: 20,
      kind: "playbook",
      status: "active",
      source_kind: "bot",
      version: 2,
      revisions: [
        {
          version: 1,
          content:
            "## When to Use\nPRs\n## Procedure\nTest\n## Pitfalls\nNone\n## Verification\nGreen",
          description: "PR release gates",
          inputs: [],
          steps: [],
          required_tools: [],
          success_criteria: [],
          source_refs: [],
          confidence: 0.7,
          created_at: 1,
        },
      ],
    });
    const withPlaybooks: BotDetail = {
      ...baseDetail,
      memory: [
        ...baseDetail.memory,
        {
          path: "playbooks/pr-release.md",
          description: "PR release gates",
          content:
            "## When to Use\nPRs\n## Procedure\nTest\n## Pitfalls\nNone\n## Verification\nGreen",
          updated_at: 15,
          kind: "playbook",
          status: "staged",
          source_kind: "capture",
          version: 2,
          target_path: "playbooks/release.md",
          proposed_diff: "@@ -1 +1 @@\n+notify_price",
          required_tools: ["search_prices", "notify_price"],
          source_refs: [
            {
              session_id: "sess_1",
              turn_index: 0,
              item_ids: [],
              goal: "check price",
              observed_at: 1,
              tool_sequence: ["search_prices"],
            },
          ],
          confidence: 0.67,
        },
        {
          path: "playbooks/active.md",
          description: "Approved workflow",
          content:
            "## When to Use\nPRs\n## Procedure\nTest\n## Pitfalls\nNone\n## Verification\nGreen",
          updated_at: 16,
          kind: "playbook",
          status: "active",
          source_kind: "capture",
          version: 2,
          revisions: [
            {
              version: 1,
              content:
                "## When to Use\nPRs\n## Procedure\nTest\n## Pitfalls\nNone\n## Verification\nGreen",
              description: "Approved workflow",
              inputs: [],
              steps: [],
              required_tools: [],
              success_criteria: [],
              source_refs: [],
              confidence: 0.7,
              created_at: 1,
            },
          ],
        },
      ],
    };
    renderInspector(withPlaybooks);
    await user.click(screen.getByRole("tab", { name: /memory/i }));
    await user.click(screen.getByTestId("bot-memory-subtab-playbooks"));

    await user.click(screen.getByTestId("bot-playbook-suggest"));
    await waitFor(() => {
      expect(suggestPlaybookMutateMock).toHaveBeenCalledWith({ botId: "bot_jarvis" });
    });
    expect(screen.getByTestId("bot-playbook-diff-playbooks/pr-release.md")).toHaveTextContent(
      "notify_price",
    );

    await user.click(screen.getByTestId("bot-playbook-edit-playbooks/pr-release.md"));
    fireEvent.change(screen.getByTestId("bot-playbook-edit-content-playbooks/pr-release.md"), {
      target: {
        value:
          "## When to Use\nUpdated\n## Procedure\nTest\n## Pitfalls\nNone\n## Verification\nGreen",
      },
    });
    await user.click(screen.getByTestId("bot-playbook-edit-save-playbooks/pr-release.md"));
    await waitFor(() => {
      expect(reviewPlaybookMutateMock).toHaveBeenCalledWith(
        expect.objectContaining({
          botId: "bot_jarvis",
          path: "playbooks/pr-release.md",
          decision: "edit",
        }),
      );
    });

    await user.click(screen.getByTestId("bot-playbook-rollback-playbooks/active.md"));
    await waitFor(() => {
      expect(reviewPlaybookMutateMock).toHaveBeenCalledWith({
        botId: "bot_jarvis",
        path: "playbooks/active.md",
        decision: "rollback",
      });
    });
  });

  it("renders offline /dream audit log, triggers Dream now, and supports 1-click Undo", async () => {
    const user = userEvent.setup();
    triggerDreamMutateMock.mockResolvedValueOnce(dreamRunsFixture[0]);
    undoDreamMutateMock.mockResolvedValueOnce({ ...dreamRunsFixture[0], undone_at: 1700000010 });

    renderInspector(baseDetail);
    await user.click(screen.getByRole("tab", { name: /memory/i }));
    await user.click(screen.getByTestId("bot-memory-subtab-dream"));

    expect(screen.getByTestId("bot-memory-dream-log")).toBeInTheDocument();
    expect(screen.getByTestId("bot-dream-run-drm_1")).toHaveTextContent("1 changed / 3 checked");

    await user.click(screen.getByTestId("bot-dream-now"));
    await waitFor(() => {
      expect(triggerDreamMutateMock).toHaveBeenCalledWith({
        botId: "bot_jarvis",
        trigger: "manual",
      });
    });

    await user.click(screen.getByTestId("bot-dream-undo-drm_1"));
    await waitFor(() => {
      expect(undoDreamMutateMock).toHaveBeenCalledWith({
        botId: "bot_jarvis",
        runId: "drm_1",
      });
    });
  });

  it("renders memory observability metrics and triggers JSON export", async () => {
    const user = userEvent.setup();
    exportMemoryMutateMock.mockResolvedValueOnce({
      format: "json",
      filename: "jarvis-memory.json",
      bundle: { version: "bots.memory.v2" },
    });
    const createObjectURLSpy = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:test");
    const revokeObjectURLSpy = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});

    renderInspector(baseDetail);
    await user.click(screen.getByRole("tab", { name: /memory/i }));

    expect(screen.getByTestId("bot-memory-observability-card")).toBeInTheDocument();
    expect(screen.getByTestId("bot-memory-metrics-grid")).toHaveTextContent("Prefix cached");
    expect(screen.getByTestId("bot-memory-provider-badge")).toHaveTextContent("Local SQLite");

    await user.click(screen.getByTestId("bot-memory-export-json"));
    await waitFor(() => {
      expect(exportMemoryMutateMock).toHaveBeenCalledWith({
        botId: "bot_jarvis",
        format: "json",
      });
    });

    createObjectURLSpy.mockRestore();
    revokeObjectURLSpy.mockRestore();
  });
});
