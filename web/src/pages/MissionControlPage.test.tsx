import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import type { MissionControlBotActivity } from "@/lib/missionControlApi";
import { MissionControlPage } from "./MissionControlPage";

const refreshMock = vi.fn();
const fetchNextPageMock = vi.fn();

let hookState: ReturnType<typeof makeActivityState>;

function makeRow(overrides: Partial<MissionControlBotActivity>): MissionControlBotActivity {
  return {
    bot_id: "bot_jarvis",
    slug: "jarvis",
    name: "Jarvis",
    title: "Chief of Staff",
    role: "Chief of Staff",
    avatar_seed: "otto",
    is_primary: true,
    state: "working",
    status: "working",
    active_thread: {
      id: "conv_child",
      title: "Audit release notes",
      task: "Audit release notes",
      is_nested: true,
      parent_thread_id: "conv_parent",
    },
    active_thread_id: "conv_child",
    active_thread_title: "Audit release notes",
    task: "Audit release notes",
    runtime: {
      role: "Chief of Staff",
      harness: "claude-native",
      model: "claude-sonnet-4",
      host_id: "host_1",
      host_name: "Mac",
    },
    harness: "claude-native",
    active_model: "claude-sonnet-4",
    host_id: "host_1",
    host_name: "Mac",
    host_online: true,
    last_event: { type: "session.status", at: 1_700_000_000, summary: "running" },
    last_event_at: 1_700_000_000,
    blocked_reason: null,
    pending_approval_count: 0,
    approval: null,
    approval_link: null,
    failed_run: false,
    failed_run_link: null,
    thread_link: "/c/conv_child",
    links: { thread: "/c/conv_child", approval: null, failed_run: null },
    progress: { completed: 1, total: 2, in_progress: 1, pending: 0 },
    progress_completed: 1,
    progress_total: 2,
    cost_usd: null,
    cost_known: false,
    total_cost_usd: null,
    tokens: null,
    usage_updated_at: null,
    updated_at: 1_700_000_000,
    ...overrides,
  };
}

function makeActivityState(overrides: Partial<ReturnType<typeof baseActivityState>> = {}) {
  return { ...baseActivityState(), ...overrides };
}

function baseActivityState() {
  const rows = [
    makeRow({}),
    makeRow({
      bot_id: "bot_ops",
      slug: "release-manager",
      name: "Release Manager",
      title: "Release Manager",
      role: "Release Manager",
      is_primary: false,
      state: "needs_attention",
      status: "waiting",
      active_thread: {
        id: "conv_ops",
        title: "Production deploy",
        task: "Production deploy",
      },
      active_thread_id: "conv_ops",
      active_thread_title: "Production deploy",
      task: "Production deploy",
      harness: "claude-native",
      active_model: "claude-opus-4",
      last_event: {
        type: "response.elicitation_request",
        at: 1_700_000_100,
        summary: "Approve the production deploy?",
      },
      last_event_at: 1_700_000_100,
      blocked_reason: "Approval required",
      pending_approval_count: 1,
      approval: {
        pending_count: 1,
        elicitation_id: "elicit_1",
        session_id: "conv_ops",
        prompt: "Approve the production deploy?",
        link: "/approve/conv_ops/elicit_1",
      },
      approval_link: "/approve/conv_ops/elicit_1",
      thread_link: "/c/conv_ops",
      links: {
        thread: "/c/conv_ops",
        approval: "/approve/conv_ops/elicit_1",
        failed_run: null,
      },
      progress: null,
      progress_completed: null,
      progress_total: null,
      updated_at: 1_700_000_100,
      runtime: {
        role: "Release Manager",
        harness: "claude-native",
        model: "claude-opus-4",
        host_id: null,
        host_name: null,
      },
    }),
  ];
  return {
    rows,
    counts: { needs_attention: 1, working: 1, offline: 0, idle: 0 },
    asOf: 1_700_000_200,
    stale: false,
    isLoading: false,
    isFetching: false,
    isError: false,
    error: null,
    hasNextPage: false,
    isFetchingNextPage: false,
    fetchNextPage: fetchNextPageMock,
    refresh: refreshMock,
    lastUpdatedAt: Date.now(),
  };
}

vi.mock("@/hooks/useMissionControl", () => ({
  useMissionControlActivity: () => hookState,
}));

function renderPage() {
  return render(
    <MemoryRouter initialEntries={["/mission-control"]}>
      <MissionControlPage />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  hookState = makeActivityState();
  refreshMock.mockReset();
  fetchNextPageMock.mockReset();
});

afterEach(() => {
  cleanup();
});

describe("MissionControlPage", () => {
  it("shows bots with separate role/model, known progress, unknown cost and action links", () => {
    renderPage();

    expect(screen.getByTestId("mission-control-page")).toBeInTheDocument();
    expect(screen.getByTestId("mission-control-bot-jarvis")).toBeInTheDocument();
    expect(screen.getByTestId("mission-control-bot-release-manager")).toBeInTheDocument();

    const jarvis = screen.getByTestId("mission-control-bot-jarvis");
    expect(within(jarvis).getByTestId("mission-control-role-jarvis")).toHaveTextContent(
      "Chief of Staff",
    );
    expect(within(jarvis).getByTestId("mission-control-model-jarvis")).toHaveTextContent(
      "claude-sonnet-4",
    );
    expect(within(jarvis).getByTestId("mission-control-progress-jarvis")).toHaveTextContent(
      "1/2 steps",
    );
    expect(within(jarvis).getByTestId("mission-control-cost-jarvis")).toHaveTextContent("Unknown");
    expect(within(jarvis).getByTestId("mission-control-cost-jarvis")).not.toHaveTextContent("$0");
    expect(within(jarvis).getByTestId("mission-control-thread-link-jarvis")).toHaveAttribute(
      "href",
      "/c/conv_child",
    );
    expect(within(jarvis).getByText("Nested task")).toBeInTheDocument();

    const waiting = screen.getByTestId("mission-control-bot-release-manager");
    expect(within(waiting).getByTestId("mission-control-model-release-manager")).toHaveTextContent(
      "claude-opus-4",
    );
    expect(within(waiting).queryByTestId("mission-control-progress-release-manager")).toBeNull();
    expect(
      within(waiting).getByTestId("mission-control-approval-link-release-manager"),
    ).toHaveAttribute("href", "/approve/conv_ops/elicit_1");
    expect(
      within(waiting).getByTestId("mission-control-blocked-reason-release-manager"),
    ).toHaveTextContent("Approval required");
  });

  it("filters by needs attention and jumps to the next blocker from the keyboard", () => {
    renderPage();

    fireEvent.click(screen.getByTestId("mission-control-filter-needs_attention"));
    expect(screen.getByTestId("mission-control-bot-release-manager")).toBeInTheDocument();
    expect(screen.queryByTestId("mission-control-bot-jarvis")).toBeNull();

    fireEvent.click(screen.getByTestId("mission-control-filter-all"));
    fireEvent.keyDown(window, { key: "b" });
    expect(screen.getByTestId("mission-control-bot-release-manager")).toHaveAttribute(
      "data-focused",
      "true",
    );

    // A second jump cycles back to the only blocker after wrapping.
    fireEvent.keyDown(window, { key: "b" });
    expect(screen.getByTestId("mission-control-bot-release-manager")).toHaveAttribute(
      "data-focused",
      "true",
    );
  });

  it("marks stale data, keeps the last snapshot, and clears the marker when fresh", () => {
    hookState = makeActivityState({ stale: true, isFetching: true });
    const { rerender } = renderPage();
    expect(screen.getByTestId("mission-control-stale")).toBeInTheDocument();
    expect(screen.getByTestId("mission-control-bot-jarvis")).toHaveAttribute("data-stale", "true");

    hookState = makeActivityState({ stale: false, isFetching: false });
    rerender(
      <MemoryRouter initialEntries={["/mission-control"]}>
        <MissionControlPage />
      </MemoryRouter>,
    );
    expect(screen.queryByTestId("mission-control-stale")).toBeNull();
    expect(screen.getByTestId("mission-control-bot-jarvis")).not.toHaveAttribute("data-stale");
  });

  it("loads another page of bot rows on demand", () => {
    hookState = makeActivityState({ hasNextPage: true, isFetchingNextPage: false });
    renderPage();
    fireEvent.click(screen.getByTestId("mission-control-load-more"));
    expect(fetchNextPageMock).toHaveBeenCalledTimes(1);
  });
});
