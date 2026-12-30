import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import type * as RoutingModule from "@/lib/routing";
import type { Session } from "@/lib/types";
import {
  RACE_GROUP_LABEL,
  RaceHarnessesDialog,
  selectDefaultRaceAgentIds,
} from "./RaceHarnessesDialog";

const navigateMock = vi.fn();
const createSessionMock = vi.fn();
const postEventMock = vi.fn();
const insertCreatedRowIntoCachesMock = vi.fn();

const MOCK_AGENTS: AvailableAgent[] = [
  {
    id: "ag_other",
    name: "custom-helper",
    display_name: "Custom Helper",
    description: null,
    harness: "custom",
    skills: [],
  },
  {
    id: "ag_claude",
    name: "claude-native-ui",
    display_name: "Claude Code",
    description: null,
    harness: "claude-native",
    skills: [],
  },
  {
    id: "ag_codex",
    name: "codex-native-ui",
    display_name: "Codex",
    description: null,
    harness: "codex-native",
    skills: [],
  },
  {
    id: "ag_antigravity",
    name: "antigravity",
    display_name: "Antigravity",
    description: null,
    harness: "antigravity",
    skills: [],
  },
];

let availableAgentsState: {
  data: AvailableAgent[];
  isLoading: boolean;
  isError: boolean;
  refetch: ReturnType<typeof vi.fn>;
};

vi.mock("@/lib/routing", async () => {
  const actual = await vi.importActual<typeof RoutingModule>("@/lib/routing");
  return {
    ...actual,
    useNavigate: () => navigateMock,
  };
});

vi.mock("@/hooks/useAvailableAgents", () => ({
  useAvailableAgents: () => availableAgentsState,
}));

vi.mock("@/lib/sessionsApi", () => ({
  createSession: (...args: unknown[]) => createSessionMock(...args),
  postEvent: (...args: unknown[]) => postEventMock(...args),
}));

vi.mock("@/lib/sessionListCache", () => ({
  conversationRowFromSession: (session: Session) => ({
    id: session.id,
    title: session.title,
    labels: session.labels ?? {},
    agent_id: session.agentId,
  }),
  insertCreatedRowIntoCaches: (...args: unknown[]) => insertCreatedRowIntoCachesMock(...args),
}));

function makeSession(id: string, agentId: string, labels: Record<string, string>): Session {
  return {
    id,
    agentId,
    agentName: agentId,
    status: "idle",
    createdAt: 1700000000,
    updatedAt: 1700000000,
    title: `Race · ${agentId}`,
    labels,
    items: [],
    permissionLevel: null,
    parentSessionId: null,
    subAgentName: null,
    kind: "default",
  };
}

function renderDialog(onOpenChange = vi.fn()) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const utils = render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <RaceHarnessesDialog open onOpenChange={onOpenChange} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...utils, queryClient, onOpenChange };
}

describe("selectDefaultRaceAgentIds", () => {
  it("pre-selects Codex, Claude Code, and Antigravity when available", () => {
    expect(selectDefaultRaceAgentIds(MOCK_AGENTS)).toEqual([
      "ag_codex",
      "ag_claude",
      "ag_antigravity",
    ]);
  });

  it("falls back to first available harnesses when fewer than 2 preferred match", () => {
    const fallbackAgents: AvailableAgent[] = [
      {
        id: "ag_1",
        name: "alpha",
        display_name: "Alpha",
        description: null,
        harness: null,
        skills: [],
      },
      {
        id: "ag_2",
        name: "beta",
        display_name: "Beta",
        description: null,
        harness: null,
        skills: [],
      },
      {
        id: "ag_3",
        name: "gamma",
        display_name: "Gamma",
        description: null,
        harness: null,
        skills: [],
      },
      {
        id: "ag_4",
        name: "delta",
        display_name: "Delta",
        description: null,
        harness: null,
        skills: [],
      },
    ];
    expect(selectDefaultRaceAgentIds(fallbackAgents)).toEqual(["ag_1", "ag_2", "ag_3"]);
  });
});

import { USER_SESSION_TITLE_MAX_CHARS } from "@/lib/sessionTitles";

describe("RaceHarnessesDialog", () => {
  beforeEach(() => {
    navigateMock.mockReset();
    createSessionMock.mockReset();
    postEventMock.mockReset();
    insertCreatedRowIntoCachesMock.mockReset();
    availableAgentsState = {
      data: MOCK_AGENTS,
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
    };
  });

  afterEach(() => {
    cleanup();
  });

  it("renders title, description, pre-selects 3 harnesses, and gates submit", () => {
    renderDialog();

    expect(screen.getByRole("heading", { name: "Race agents" })).toBeTruthy();
    expect(
      screen.getByText(
        "Run the same prompt in parallel across multiple harnesses. Sessions open as top-level runs labeled with a shared race group.",
      ),
    ).toBeTruthy();

    const submit = screen.getByTestId("race-submit") as HTMLButtonElement;
    expect(submit.textContent).toContain("Start race (3)");
    expect(submit.disabled).toBe(true);

    // Entering a prompt enables submission with 3 selected harnesses.
    fireEvent.change(screen.getByTestId("race-prompt-input"), {
      target: { value: "Implement binary search with tests" },
    });
    expect(submit.disabled).toBe(false);

    // Deselect down to 1 harness: submit must disable again.
    fireEvent.click(screen.getByLabelText("Codex"));
    fireEvent.click(screen.getByLabelText("Antigravity"));
    expect(submit.textContent).toContain("Start race (1)");
    expect(submit.disabled).toBe(true);
  });

  it("filters out hidden agents so they do not appear or get auto-selected", () => {
    availableAgentsState = {
      data: [
        {
          id: "ag_hidden",
          name: "nessie",
          display_name: "Nessie Internal",
          description: null,
          harness: "internal",
          skills: [],
        },
        ...MOCK_AGENTS.slice(0, 2),
      ],
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
    };

    renderDialog();

    expect(screen.queryByTestId("race-agent-ag_hidden")).toBeNull();
    expect(screen.getByTestId("race-agent-ag_other")).toBeTruthy();
    expect(screen.getByTestId("race-agent-ag_claude")).toBeTruthy();
    expect((screen.getByTestId("race-submit") as HTMLButtonElement).textContent).toContain(
      "Start race (2)",
    );
  });

  it("clamps generated session titles to USER_SESSION_TITLE_MAX_CHARS", async () => {
    const longDisplayName = `Very Long Harness ${"X".repeat(USER_SESSION_TITLE_MAX_CHARS)}`;
    availableAgentsState = {
      data: [
        {
          id: "ag_long",
          name: "long-agent",
          display_name: longDisplayName,
          description: null,
          harness: "custom",
          skills: [],
        },
        MOCK_AGENTS[1]!,
      ],
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
    };
    createSessionMock.mockImplementation(
      async (agentId: string, _items: unknown[], opts?: { labels?: Record<string, string> }) =>
        makeSession(`conv_${agentId}`, agentId, opts?.labels ?? {}),
    );
    postEventMock.mockResolvedValue({ queued: true });

    renderDialog();

    fireEvent.change(screen.getByTestId("race-prompt-input"), {
      target: { value: "A".repeat(120) },
    });
    fireEvent.click(screen.getByTestId("race-submit"));

    await waitFor(() => {
      expect(createSessionMock).toHaveBeenCalledTimes(2);
    });

    for (const call of createSessionMock.mock.calls) {
      const title = (call[2] as { title?: string })?.title ?? "";
      expect(title.length).toBeLessThanOrEqual(USER_SESSION_TITLE_MAX_CHARS);
    }
  });

  it("creates sessions sharing omnigent.race_group, posts prompt, updates cache, and navigates", async () => {
    createSessionMock.mockImplementation(
      async (agentId: string, _items: unknown[], opts?: { labels?: Record<string, string> }) =>
        makeSession(`conv_${agentId}`, agentId, opts?.labels ?? {}),
    );
    postEventMock.mockResolvedValue({ queued: true });

    const { onOpenChange } = renderDialog();

    fireEvent.change(screen.getByTestId("race-prompt-input"), {
      target: { value: "Fix flaky integration test" },
    });
    fireEvent.change(screen.getByTestId("race-workspace-input"), {
      target: { value: "/workspace/omnigent" },
    });
    fireEvent.click(screen.getByTestId("race-submit"));

    await waitFor(() => {
      expect(onOpenChange).toHaveBeenCalledWith(false);
    });

    expect(createSessionMock).toHaveBeenCalledTimes(3);
    const raceGroups = createSessionMock.mock.calls.map(
      (call) => (call[2] as { labels?: Record<string, string> })?.labels?.[RACE_GROUP_LABEL],
    );
    expect(raceGroups[0]).toBeTruthy();
    expect(new Set(raceGroups).size).toBe(1);

    for (const call of createSessionMock.mock.calls) {
      expect((call[2] as { workspace?: string })?.workspace).toBe("/workspace/omnigent");
    }

    expect(insertCreatedRowIntoCachesMock).toHaveBeenCalledTimes(3);
    expect(postEventMock).toHaveBeenCalledTimes(3);
    for (const call of postEventMock.mock.calls) {
      expect(call[1]).toEqual({
        type: "message",
        data: {
          role: "user",
          content: [{ type: "input_text", text: "Fix flaky integration test" }],
        },
      });
    }

    // Navigates to the first created session (order matches sorted selectable agents).
    expect(navigateMock).toHaveBeenCalledTimes(1);
    const createdFirst = createSessionMock.mock.calls[0]![0] as string;
    expect(navigateMock).toHaveBeenCalledWith(`/c/conv_${createdFirst}`);
  });

  it("keeps dialog open with clickable links and does not auto-navigate on partial failure", async () => {
    createSessionMock.mockImplementation(
      async (agentId: string, _items: unknown[], opts?: { labels?: Record<string, string> }) => {
        if (agentId === "ag_codex") {
          throw new Error("Codex runner unavailable");
        }
        return makeSession(`conv_${agentId}`, agentId, opts?.labels ?? {});
      },
    );
    postEventMock.mockResolvedValue({ queued: true });

    const { onOpenChange } = renderDialog();

    fireEvent.change(screen.getByTestId("race-prompt-input"), {
      target: { value: "Refactor router middleware" },
    });
    fireEvent.click(screen.getByTestId("race-submit"));

    const failureAlert = await screen.findByTestId("race-failures");
    expect(failureAlert.textContent).toContain("Started 2 sessions, but 1 failed:");
    expect(failureAlert.textContent).toContain("Codex:");
    expect(failureAlert.textContent).toContain("Codex runner unavailable");

    expect(insertCreatedRowIntoCachesMock).toHaveBeenCalledTimes(2);
    expect(postEventMock).toHaveBeenCalledTimes(2);
    expect(navigateMock).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalledWith(false);

    const claudeLink = screen.getByRole("link", { name: "Race · ag_claude" });
    expect(claudeLink).toHaveAttribute("href", "/c/conv_ag_claude");
    const antigravityLink = screen.getByRole("link", { name: "Race · ag_antigravity" });
    expect(antigravityLink).toHaveAttribute("href", "/c/conv_ag_antigravity");
  });
});
