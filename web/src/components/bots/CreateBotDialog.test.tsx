import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { CreateBotDialog } from "./CreateBotDialog";
import type * as RoutingModule from "@/lib/routing";
import type { BotSummary, BotTemplate } from "@/lib/botsApi";

const navigateMock = vi.fn();
vi.mock("@/lib/routing", async (importOriginal) => {
  const actual = await importOriginal<typeof RoutingModule>();
  return { ...actual, useNavigate: () => navigateMock };
});

const createBotMock = vi.fn();
const templatesMock: BotTemplate[] = [
  {
    id: "code-reviewer",
    name: "Code Reviewer",
    title: "Staff Code Reviewer",
    avatar_seed: "lens",
    description: "Reviews diffs for correctness and regressions.",
    instructions: "Review diffs carefully.",
  },
];

vi.mock("@/hooks/useBots", () => ({
  useBots: () => ({
    data: [
      {
        id: "source",
        name: "Editor",
        instructions: "Review text",
        title: "Editor",
        avatar_seed: "lens",
        execution_mode: "local",
        max_hop_depth: 2,
        default_agent_id: "agent-claude",
        default_model: "opus",
        home_session_id: "sensitive",
        mcp_registry_services: ["mail"],
      },
    ],
  }),
  useBotTemplates: () => ({ data: templatesMock, isLoading: false }),
  useCreateBot: () => ({
    mutateAsync: createBotMock,
    isPending: false,
  }),
}));

vi.mock("@/hooks/useAvailableAgents", () => ({
  useAvailableAgents: () => ({
    data: [
      {
        id: "agent-claude",
        name: "claude-native",
        display_name: "Claude Code",
        harness: "claude-native",
        description: null,
        source: "server",
      },
      {
        id: "agent-codex",
        name: "codex-native",
        display_name: "Codex",
        harness: "codex-native",
        description: null,
        source: "server",
      },
    ],
  }),
}));

vi.mock("@/hooks/useProjects", () => ({
  useProjects: () => ({ data: [] }),
}));

function renderDialog(onOpenChange = vi.fn()) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, bots: true }}>
        <TooltipProvider>
          <MemoryRouter>
            <CreateBotDialog open onOpenChange={onOpenChange} />
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  navigateMock.mockReset();
  createBotMock.mockReset();
});

afterEach(() => {
  cleanup();
});

describe("CreateBotDialog", () => {
  it("copies an existing role without copying access or sessions", async () => {
    createBotMock.mockResolvedValue({ id: "bot_copy" });
    renderDialog();
    fireEvent.change(screen.getByLabelText("Copy role from bot"), { target: { value: "source" } });
    fireEvent.click(screen.getByRole("button", { name: "Create bot" }));
    await waitFor(() => expect(createBotMock).toHaveBeenCalled());
    const payload = createBotMock.mock.calls[0][0];
    expect(payload).toMatchObject({
      name: "Editor copy",
      instructions: "Review text",
      default_model: "opus",
    });
    expect(payload).not.toHaveProperty("home_session_id");
    expect(payload).not.toHaveProperty("mcp_registry_services");
  });
  it("prefills fields from a template and creates a bot navigating to its page", async () => {
    const created: BotSummary = {
      id: "bot_reviewer",
      slug: "code-reviewer",
      name: "Code Reviewer",
      title: "Staff Code Reviewer",
      avatar_seed: "lens",
      instructions: "Review diffs carefully.",
      is_primary: false,
      default_agent_id: null,
      default_harness: null,
      default_model: null,
      default_reasoning_effort: null,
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
      resolved_harness: null,
      resolved_model: null,
      resolved_reasoning_effort: null,
      active_thread_count: 0,
      last_activity_at: 1,
      home_session_title: null,
    };
    createBotMock.mockResolvedValue(created);
    const onOpenChange = vi.fn();

    renderDialog(onOpenChange);

    fireEvent.click(screen.getByTestId("create-bot-template-code-reviewer"));
    expect(screen.getByTestId("create-bot-name-input")).toHaveValue("Code Reviewer");
    expect(screen.getByTestId("create-bot-title-input")).toHaveValue("Staff Code Reviewer");
    expect(screen.getByTestId("create-bot-instructions-input")).toHaveValue(
      "Review diffs carefully.",
    );

    fireEvent.click(screen.getByTestId("create-bot-submit"));

    await waitFor(() => {
      expect(createBotMock).toHaveBeenCalledTimes(1);
    });
    expect(createBotMock).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "Code Reviewer",
        title: "Staff Code Reviewer",
        template_id: "code-reviewer",
        instructions: "Review diffs carefully.",
        execution_mode: "local",
      }),
    );
    await waitFor(() => {
      expect(onOpenChange).toHaveBeenCalledWith(false);
    });
    expect(navigateMock).toHaveBeenCalledWith("/bots/bot_reviewer");
  });

  it("shows validation error when submitting with an empty name", async () => {
    renderDialog();
    fireEvent.click(screen.getByTestId("create-bot-submit"));
    await waitFor(() => {
      expect(screen.getByTestId("create-bot-error")).toBeInTheDocument();
    });
    expect(createBotMock).not.toHaveBeenCalled();
  });
});
