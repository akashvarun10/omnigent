import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { HarnessUsageDashboard } from "./HarnessUsageDashboard";
import type { HarnessUsageResponse } from "@/lib/harnessUsageApi";

const mockFetchHarnessUsage = vi.fn<() => Promise<HarnessUsageResponse>>();
const mockSetSessionTimer = vi.fn();
const mockCancelSessionTimer = vi.fn();

vi.mock("@/lib/harnessUsageApi", () => ({
  fetchHarnessUsage: () => mockFetchHarnessUsage(),
}));

vi.mock("@/lib/sessionTimersApi", () => ({
  setSessionTimer: (...args: unknown[]) => mockSetSessionTimer(...args),
  cancelSessionTimer: (...args: unknown[]) => mockCancelSessionTimer(...args),
}));

const SAMPLE_RESPONSE: HarnessUsageResponse = {
  generated_at: 1_780_000_000,
  harnesses: [
    {
      harness: "codex",
      display_name: "Codex",
      native_harness: "codex-native",
      active_sessions: 1,
      concurrency_limit: 4,
      total_sessions: 12,
      sessions_5h: 5,
      sessions_7d: 10,
      failed_sessions_5h: 0,
      rate_limited_sessions_5h: 0,
      tokens_5h: 24_500,
      tokens_7d: 89_000,
      total_tokens: 120_000,
      cost_5h_usd: 0.42,
      cost_7d_usd: 1.85,
      total_cost_usd: 2.3,
      window_5h: {
        window_hours: 5,
        label: "5-hour rolling window",
        sessions_used: 5,
        session_limit: 25,
        utilization_pct: 20,
        tokens_used: 24_500,
        cost_usd: 0.42,
        resets_at: 1_780_003_600,
        reset_note: "Plus & Business Standard enforce a 5-hour rolling primary window.",
      },
      window_7d: {
        window_hours: 168,
        label: "7-day weekly window",
        sessions_used: 10,
        session_limit: 120,
        utilization_pct: 8.3,
        tokens_used: 89_000,
        cost_usd: 1.85,
        resets_at: 1_780_432_000,
        reset_note: "Shared weekly allowance across ChatGPT & Codex.",
      },
      rate_limit_status: "ok",
      rate_limit_mechanism: "x-codex-primary-used-percent / account/rateLimits/read",
      plan_tiers_summary: "Plus ($20): 5h + weekly · Pro 100/200/500: weekly only",
      source_notes: ["Note 1", "Note 2"],
    },
    {
      harness: "claude",
      display_name: "Claude Code",
      native_harness: "claude-native",
      active_sessions: 4,
      concurrency_limit: 4,
      total_sessions: 30,
      sessions_5h: 20,
      sessions_7d: 60,
      failed_sessions_5h: 0,
      rate_limited_sessions_5h: 0,
      tokens_5h: 95_000,
      tokens_7d: 310_000,
      total_tokens: 450_000,
      cost_5h_usd: 2.1,
      cost_7d_usd: 7.5,
      total_cost_usd: 11.2,
      window_5h: {
        window_hours: 5,
        label: "5-hour rolling window",
        sessions_used: 20,
        session_limit: 25,
        utilization_pct: 80,
        tokens_used: 95_000,
        cost_usd: 2.1,
        resets_at: 1_780_007_200,
        reset_note: "Pro, Max (5x) & Team share a 5-hour rolling session cap.",
      },
      window_7d: {
        window_hours: 168,
        label: "7-day weekly window",
        sessions_used: 60,
        session_limit: 120,
        utilization_pct: 50,
        tokens_used: 310_000,
        cost_usd: 7.5,
        resets_at: 1_780_432_000,
        reset_note: "7-day weekly cap shared across Claude chat & Claude Code.",
      },
      rate_limit_status: "approaching",
      rate_limit_mechanism: "anthropic-ratelimit-unified-5h / -7d headers & /usage",
      plan_tiers_summary: "Pro / Max (5x): 5h + weekly · Ultra (10x): weekly only",
      source_notes: ["Note 1", "Note 2"],
    },
    {
      harness: "antigravity",
      display_name: "Antigravity",
      native_harness: "antigravity-native",
      active_sessions: 2,
      concurrency_limit: 4,
      total_sessions: 8,
      sessions_5h: 25,
      sessions_7d: 25,
      failed_sessions_5h: 1,
      rate_limited_sessions_5h: 1,
      tokens_5h: 50_000,
      tokens_7d: 50_000,
      total_tokens: 50_000,
      cost_5h_usd: 0,
      cost_7d_usd: 0,
      total_cost_usd: 0,
      window_5h: {
        window_hours: 5,
        label: "5-hour rolling window",
        sessions_used: 25,
        session_limit: 25,
        utilization_pct: 100,
        tokens_used: 50_000,
        cost_usd: 0,
        resets_at: 1_780_001_800,
        reset_note: "Paid AI Pro/Ultra & Team refresh every 5h; Free/Plus weekly only.",
      },
      window_7d: {
        window_hours: 168,
        label: "7-day weekly window",
        sessions_used: 25,
        session_limit: 120,
        utilization_pct: 20.8,
        tokens_used: 50_000,
        cost_usd: 0,
        resets_at: 1_780_432_000,
        reset_note: "Shared Gemini pool across Neon, Carbon, Helium & Hydrogen.",
      },
      rate_limit_status: "rate_limited",
      rate_limit_mechanism: "Settings > Models & Usage & CLI /usage",
      plan_tiers_summary: "Free/AI Plus: weekly · Pro/Ultra: 5h + weekly · PAYG: per-token",
      source_notes: ["Note 1", "Note 2"],
    },
    {
      harness: "pi",
      display_name: "Pi",
      native_harness: "pi-native",
      active_sessions: 0,
      concurrency_limit: 6,
      total_sessions: 4,
      sessions_5h: 1,
      sessions_7d: 4,
      failed_sessions_5h: 0,
      rate_limited_sessions_5h: 0,
      tokens_5h: 3_200,
      tokens_7d: 14_000,
      total_tokens: 14_000,
      cost_5h_usd: 0.08,
      cost_7d_usd: 0.35,
      total_cost_usd: 0.35,
      window_5h: {
        window_hours: 5,
        label: "5-hour pacing window",
        sessions_used: 1,
        session_limit: 30,
        utilization_pct: 3.3,
        tokens_used: 3_200,
        cost_usd: 0.08,
        resets_at: 1_780_010_000,
        reset_note: "Provider-agnostic BYOK/OAuth RPM & TPM limits.",
      },
      window_7d: {
        window_hours: 168,
        label: "7-day pacing window",
        sessions_used: 4,
        session_limit: 150,
        utilization_pct: 2.7,
        tokens_used: 14_000,
        cost_usd: 0.35,
        resets_at: 1_780_432_000,
        reset_note: "Tracks per-session tokens & USD cost locally.",
      },
      rate_limit_status: "ok",
      rate_limit_mechanism: "Upstream provider RPM/TPM & OpenRouter key-budget limits",
      plan_tiers_summary: "MIT open-source · No Pi meter · Upstream BYOK/OAuth/local",
      source_notes: ["Note 1", "Note 2"],
    },
  ],
};

beforeEach(() => {
  mockFetchHarnessUsage.mockReset();
  mockSetSessionTimer.mockReset();
  mockCancelSessionTimer.mockReset();
  window.localStorage.clear();
});

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  vi.useRealTimers();
});

describe("HarnessUsageDashboard", () => {
  it("renders a loading skeleton while fetching", () => {
    mockFetchHarnessUsage.mockReturnValue(new Promise(() => {}));
    render(<HarnessUsageDashboard />);

    expect(screen.getByTestId("harness-usage-loading")).toBeInTheDocument();
    expect(screen.getByTestId("harness-usage-refresh")).toBeDisabled();
  });

  it("renders all 4 harnesses with brand icons, rolling window bars, concurrency, and status pills", async () => {
    mockFetchHarnessUsage.mockResolvedValueOnce(SAMPLE_RESPONSE);
    render(<HarnessUsageDashboard />);

    const codexCard = await screen.findByTestId("harness-usage-card-codex");
    const claudeCard = screen.getByTestId("harness-usage-card-claude");
    const agyCard = screen.getByTestId("harness-usage-card-antigravity");
    const piCard = screen.getByTestId("harness-usage-card-pi");

    // Brand icons
    expect(codexCard.querySelector('[data-harness-icon="codex"]')).toBeInTheDocument();
    expect(claudeCard.querySelector('[data-harness-icon="claude"]')).toBeInTheDocument();
    expect(piCard.querySelector('[data-harness-icon="pi"]')).toBeInTheDocument();
    expect(agyCard.querySelector("svg")).toBeInTheDocument();

    // Status pills
    expect(screen.getByTestId("harness-status-pill-codex")).toHaveTextContent("Healthy");
    expect(screen.getByTestId("harness-status-pill-claude")).toHaveTextContent("Near limit");
    expect(screen.getByTestId("harness-status-pill-antigravity")).toHaveTextContent("Rate limited");
    expect(screen.getByTestId("harness-status-pill-pi")).toHaveTextContent("Healthy");

    // Concurrency & totals
    expect(screen.getByTestId("harness-concurrency-codex")).toHaveTextContent("1 / 4 active");
    expect(screen.getByTestId("harness-concurrency-claude")).toHaveTextContent("4 / 4 active");
    expect(screen.getByTestId("harness-usage-total-active")).toHaveTextContent("7 active");

    // Rolling window progressbars
    const claude5h = within(claudeCard).getByRole("progressbar", {
      name: "Claude Code 5-hour rolling window",
    });
    expect(claude5h).toHaveAttribute("aria-valuenow", "80");

    const agy7d = within(agyCard).getByRole("progressbar", {
      name: "Antigravity 7-day weekly window",
    });
    expect(agy7d).toHaveAttribute("aria-valuenow", "21");

    // Rate-limited warning line on Antigravity
    expect(within(agyCard).getByText(/1 rate-limited session in the last 5h/)).toBeInTheDocument();
  });

  it("refreshes usage when clicking Refresh", async () => {
    mockFetchHarnessUsage.mockResolvedValueOnce(SAMPLE_RESPONSE);
    render(<HarnessUsageDashboard />);

    await screen.findByTestId("harness-usage-card-codex");
    expect(mockFetchHarnessUsage).toHaveBeenCalledTimes(1);

    const updated: HarnessUsageResponse = {
      ...SAMPLE_RESPONSE,
      harnesses: SAMPLE_RESPONSE.harnesses.map((item) =>
        item.harness === "codex" ? { ...item, active_sessions: 3 } : item,
      ),
    };
    mockFetchHarnessUsage.mockResolvedValueOnce(updated);

    fireEvent.click(screen.getByTestId("harness-usage-refresh"));

    await waitFor(() => {
      expect(screen.getByTestId("harness-concurrency-codex")).toHaveTextContent("3 / 4 active");
    });
    expect(mockFetchHarnessUsage).toHaveBeenCalledTimes(2);
  });

  it("renders error state with Retry and recovers on retry", async () => {
    mockFetchHarnessUsage.mockRejectedValueOnce(new Error("Server unavailable"));
    render(<HarnessUsageDashboard />);

    const alert = await screen.findByTestId("harness-usage-error");
    expect(alert).toHaveTextContent("Server unavailable");

    mockFetchHarnessUsage.mockResolvedValueOnce(SAMPLE_RESPONSE);
    fireEvent.click(screen.getByTestId("harness-usage-retry"));

    expect(await screen.findByTestId("harness-usage-card-codex")).toBeInTheDocument();
    expect(screen.queryByTestId("harness-usage-error")).toBeNull();
  });

  it("renders zero-activity notice when all harnesses have 0 sessions and empty state when list is empty", async () => {
    mockFetchHarnessUsage.mockResolvedValueOnce({
      generated_at: 1_780_000_000,
      harnesses: SAMPLE_RESPONSE.harnesses.map((item) => ({
        ...item,
        active_sessions: 0,
        total_sessions: 0,
        sessions_5h: 0,
        sessions_7d: 0,
        rate_limited_sessions_5h: 0,
        rate_limit_status: "ok",
        window_5h: { ...item.window_5h, sessions_used: 0, utilization_pct: 0, resets_at: null },
        window_7d: { ...item.window_7d, sessions_used: 0, utilization_pct: 0, resets_at: null },
      })),
    });
    render(<HarnessUsageDashboard />);

    expect(await screen.findByTestId("harness-usage-zero-notice")).toBeInTheDocument();
    expect(screen.getByTestId("harness-usage-card-codex")).toBeInTheDocument();

    mockFetchHarnessUsage.mockResolvedValueOnce({
      generated_at: 1_780_000_000,
      harnesses: [],
    });
    fireEvent.click(screen.getByTestId("harness-usage-refresh"));

    expect(await screen.findByTestId("harness-usage-empty")).toBeInTheDocument();
  });

  it("schedules auto-continue on quota reset, shows live countdown, and cancels in one click", async () => {
    vi.setSystemTime(new Date(1_780_000_000 * 1000));
    mockFetchHarnessUsage.mockResolvedValueOnce(SAMPLE_RESPONSE);
    render(<HarnessUsageDashboard />);

    await screen.findByTestId("harness-usage-card-codex");

    // Idle state shows Schedule auto-continue on every harness card
    for (const harness of ["codex", "claude", "antigravity", "pi"]) {
      expect(screen.getByTestId(`quota-autocontinue-row-${harness}`)).toHaveTextContent(
        "Auto-continue on quota reset",
      );
      expect(screen.getByTestId(`quota-autocontinue-schedule-${harness}`)).toHaveTextContent(
        "Schedule auto-continue",
      );
    }

    // Claude resets at 1_780_007_200 (+2h from 1_780_000_000)
    fireEvent.click(screen.getByTestId("quota-autocontinue-schedule-claude"));

    expect(screen.getByTestId("quota-autocontinue-countdown-claude")).toHaveTextContent(
      "Resumes in 2h",
    );
    expect(screen.getByTestId("quota-autocontinue-cancel-claude")).toBeInTheDocument();
    expect(screen.queryByTestId("quota-autocontinue-schedule-claude")).toBeNull();

    // One-click cancel restores idle state
    fireEvent.click(screen.getByTestId("quota-autocontinue-cancel-claude"));
    expect(screen.queryByTestId("quota-autocontinue-countdown-claude")).toBeNull();
    expect(screen.getByTestId("quota-autocontinue-schedule-claude")).toBeInTheDocument();
  });

  it("renders bot budget totals, task breakdown, reset, warnings, and overrides", async () => {
    vi.setSystemTime(new Date(1_780_000_000 * 1000));
    mockFetchHarnessUsage.mockResolvedValueOnce({
      ...SAMPLE_RESPONSE,
      bot_budgets: [
        {
          bot_id: "bot_jarvis",
          name: "Jarvis",
          slug: "jarvis",
          config: {
            daily_cost_limit_usd: 5,
            daily_token_limit: 100_000,
            reset_timezone: "UTC",
            warning_thresholds_pct: [80],
            mode: "enforce",
            fallback: { action: "suggest_cheaper", allowed_models: ["claude-haiku"] },
          },
          effective_mode: "enforce",
          effective_daily_cost_limit_usd: 5,
          effective_daily_token_limit: 100_000,
          active_override_id: "ovr_1",
          period_day: "2026-05-28",
          reset_timezone: "UTC",
          resets_at: 1_780_027_200,
          daily_cost_usd: 4.25,
          daily_tokens: 82_000,
          reserved_cost_usd: 0.1,
          reserved_tokens: 100,
          value_totals: {
            billed_cost_usd: 3,
            estimated_cost_usd: 1.25,
            unknown_cost_count: 1,
            billed_tokens: 60_000,
            estimated_tokens: 22_000,
            unknown_tokens: 0,
            unknown_token_count: 1,
            entry_count: 4,
          },
          cost_utilization_pct: 85,
          token_utilization_pct: 82,
          would_block: false,
          task_breakdown: [
            {
              task_id: "task_nightly",
              cost_usd: 3.5,
              tokens: 70_000,
              billed_cost_usd: 3,
              estimated_cost_usd: 0.5,
              unknown_cost_count: 0,
              entry_count: 3,
            },
          ],
          warning_history: [
            {
              id: "warn_1",
              bot_id: "bot_jarvis",
              task_id: "task_nightly",
              day_key: "2026-05-28",
              metric: "cost",
              threshold_value: 4,
              observed_value: 4.25,
              resets_at: 1_780_027_200,
              created_at: 1_780_000_000,
            },
          ],
          overrides: [
            {
              id: "ovr_1",
              bot_id: "bot_jarvis",
              task_id: "task_nightly",
              daily_cost_limit_usd: 7,
              daily_token_limit: null,
              reason: "launch day",
              created_at: 1_779_999_000,
              expires_at: null,
            },
          ],
        },
      ],
    });
    render(<HarnessUsageDashboard />);

    const card = await screen.findByTestId("bot-budget-card-bot_jarvis");
    expect(within(card).getByText("Jarvis")).toBeInTheDocument();
    expect(within(card).getByText(/Daily spend/)).toBeInTheDocument();
    expect(screen.getByTestId("bot-budget-task-bot_jarvis-task_nightly")).toHaveTextContent(
      "task_nightly",
    );
    expect(screen.getByTestId("bot-budget-warning-bot_jarvis")).toHaveTextContent(/crossed/);
    expect(screen.getByTestId("bot-budget-override-bot_jarvis")).toHaveTextContent("launch day");
  });

  it("falls back to +1h when window_5h reset timestamp is absent", async () => {
    vi.setSystemTime(new Date(1_780_000_000 * 1000));
    mockFetchHarnessUsage.mockResolvedValueOnce({
      ...SAMPLE_RESPONSE,
      harnesses: SAMPLE_RESPONSE.harnesses.map((item) =>
        item.harness === "codex"
          ? { ...item, window_5h: { ...item.window_5h, resets_at: null } }
          : item,
      ),
    });
    render(<HarnessUsageDashboard />);

    await screen.findByTestId("harness-usage-card-codex");
    fireEvent.click(screen.getByTestId("quota-autocontinue-schedule-codex"));

    expect(screen.getByTestId("quota-autocontinue-countdown-codex")).toHaveTextContent(
      "Resumes in 1h",
    );
  });
});
