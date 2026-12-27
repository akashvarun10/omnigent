import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { Conversation } from "@/hooks/useConversations";
import type * as LastAssistantText from "@/lib/lastAssistantText";
import { writeProjectKanbanNestedCards } from "@/lib/projectKanbanPreferences";
import { ProjectKanbanBoard } from "./ProjectKanbanBoard";

vi.mock("@/lib/lastAssistantText", async (importOriginal) => ({
  ...(await importOriginal<typeof LastAssistantText>()),
  fetchPreviousAssistantMessage: vi.fn(async () => null),
}));

afterEach(() => {
  cleanup();
  writeProjectKanbanNestedCards(false);
});

const family = { id: "family", representative_id: "head", pinned: false };
const session = (
  id: string,
  title: string,
  status: Conversation["status"],
  extra: Partial<Conversation> = {},
) =>
  ({
    id,
    title,
    status,
    created_at: 1,
    updated_at: 1,
    project_id: "project",
    family,
    ...extra,
  }) as Conversation;

/** The board with its project and sessions already in the query cache, so nothing is fetched. */
function renderBoard(
  sessions: Conversation[] = [
    session("head", "Review open PRs", "idle"),
    session("failed", "Review PR 101", "failed"),
    session("running", "Review PR 102", "running"),
  ],
  searchQuery = "",
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, retry: false } },
  });
  queryClient.setQueryData(["projects"], [{ id: "project", name: "Review PRs" }]);
  queryClient.setQueryData(["project-sessions", "Review PRs", "updated_at", false], {
    pages: [
      {
        data: sessions,
        has_more: false,
      },
    ],
    pageParams: [undefined],
  });
  queryClient.setQueryData(["hosts", { includeSandbox: true }], []);
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <TooltipProvider>
          <ProjectKanbanBoard projectName="Review PRs" searchQuery={searchQuery} />
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

// Each card's title, the first line of its body.
const titlesIn = (column: string) =>
  within(screen.getByTestId(`kanban-column-${column}`))
    .queryAllByTestId("kanban-card")
    .map((card) => card.querySelector("span.font-medium")?.textContent);

describe("ProjectKanbanBoard", () => {
  it("regroups a mounted board when the nested-cards switch changes", () => {
    renderBoard();
    expect(titlesIn("Needs attention")).toEqual(["Review open PRs"]);
    expect(titlesIn("Working")).toEqual([]);
    // Single-harness board hides the harness filter toolbar.
    expect(screen.queryByTestId("kanban-harness-filter")).toBeNull();

    act(() => writeProjectKanbanNestedCards(true));
    expect(titlesIn("Needs attention")).toEqual(["Review PR 101"]);
    expect(titlesIn("Working")).toEqual(["Review PR 102"]);
    expect(titlesIn("Done")).toEqual(["Review open PRs"]);

    act(() => writeProjectKanbanNestedCards(false));
    expect(titlesIn("Needs attention")).toEqual(["Review open PRs"]);
    expect(titlesIn("Done")).toEqual([]);
  });

  it("filters cards by harness and composes cleanly with searchQuery", () => {
    const sessions = [
      session("orch", "Plan auth rollout", "idle", {
        family: undefined,
        labels: {
          "omnigent.wrapper": "claude-code-native-ui",
          "omnigent.role": "orchestrator",
        },
      }),
      session("coder", "Implement auth middleware", "running", {
        family: undefined,
        harness: "codex-native",
        labels: {
          "omnigent.wrapper": "codex-native-ui",
          "omnigent.role": "coder",
          "omnigent.orchestrated_by": "orch",
        },
      }),
      session("reviewer", "Audit auth diff", "idle", {
        family: undefined,
        harness: "cursor",
        labels: {
          "omnigent.role": "reviewer",
          "omnigent.orchestrated_by": "orch",
        },
      }),
    ];

    renderBoard(sessions, "auth");
    const toolbar = screen.getByTestId("kanban-harness-filter");
    expect(within(toolbar).getByTestId("kanban-harness-filter-all")).toHaveTextContent("All3");
    expect(
      within(toolbar).getByTestId("kanban-harness-filter-option-Claude Code"),
    ).toHaveTextContent("Claude Code1");
    expect(within(toolbar).getByTestId("kanban-harness-filter-option-Codex")).toHaveTextContent(
      "Codex1",
    );
    expect(within(toolbar).getByTestId("kanban-harness-filter-option-Cursor")).toHaveTextContent(
      "Cursor1",
    );

    // Orchestrated cards resolve the orchestrator's title from the loaded board rows.
    const orchestratedBadges = screen.getAllByTestId("kanban-card-orchestrated");
    expect(orchestratedBadges).toHaveLength(2);
    for (const badge of orchestratedBadges) {
      expect(badge).toHaveAttribute("title", "Orchestrated by Plan auth rollout");
    }

    fireEvent.click(within(toolbar).getByTestId("kanban-harness-filter-option-Codex"));
    expect(titlesIn("Working")).toEqual(["Implement auth middleware"]);
    expect(titlesIn("Done")).toEqual([]);
    expect(within(screen.getByTestId("kanban-column-Done")).getByText("No matching sessions")).toBeVisible();

    // Clicking the active harness pill again resets to All.
    fireEvent.click(within(toolbar).getByTestId("kanban-harness-filter-option-Codex"));
    expect(titlesIn("Working")).toEqual(["Implement auth middleware"]);
    expect(titlesIn("Done")).toEqual(["Plan auth rollout", "Audit auth diff"]);
  });

  it("keeps family cards visible when filtering by a nested member's harness", () => {
    const sessions = [
      session("head", "Claude parent", "idle", {
        labels: { "omnigent.wrapper": "claude-code-native-ui" },
      }),
      session("child", "Codex child", "running", {
        harness: "codex-native",
        labels: { "omnigent.wrapper": "codex-native-ui" },
      }),
      session("lone", "Solo Pi task", "idle", {
        family: undefined,
        harness: "pi",
      }),
    ];

    renderBoard(sessions);
    const toolbar = screen.getByTestId("kanban-harness-filter");
    fireEvent.click(within(toolbar).getByTestId("kanban-harness-filter-option-Codex"));
    expect(titlesIn("Working")).toEqual(["Claude parent"]);
    expect(titlesIn("Done")).toEqual([]);
  });
});
