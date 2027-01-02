import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import type * as MonitorsApiModule from "@/lib/monitorsApi";
import {
  getMonitorHistory,
  listMonitors,
  pauseMonitor,
  testMonitor,
  type Monitor,
} from "@/lib/monitorsApi";
import { MonitorsPanel } from "./MonitorsPanel";

vi.mock("@/lib/monitorsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof MonitorsApiModule>()),
  listMonitors: vi.fn(),
  pauseMonitor: vi.fn(),
  resumeMonitor: vi.fn(),
  testMonitor: vi.fn(),
  getMonitorHistory: vi.fn(),
  createMonitor: vi.fn(),
}));

const MONITOR: Monitor = {
  id: "monitor-1",
  name: "Price Scout",
  source_type: "price",
  source_config: { url: "https://example.com/item" },
  extraction: {},
  comparison: "below",
  threshold: 45,
  quiet_hours: null,
  timezone: "UTC",
  cooldown_seconds: 0,
  delivery: { destination: "inbox" },
  schedule_rrule: "FREQ=HOURLY",
  next_check_at: 3700,
  state: "active",
  created_at: 1000,
  updated_at: 1000,
  last_check_at: 1200,
  last_status: "unavailable",
  last_error: "page unavailable",
  last_value: 44,
  last_value_text: null,
  last_successful_at: 1100,
  condition_active: false,
  armed: true,
  last_alerted_at: 1100,
  webhook_configured: false,
  webhook_path: "/v1/monitors/monitor-1/webhook",
};

function renderPanel() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, monitors_available: true }}>
        <MonitorsPanel />
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

describe("MonitorsPanel", () => {
  it("shows monitor state, visible failed checks, pause and test controls", async () => {
    vi.mocked(listMonitors).mockResolvedValue([MONITOR]);
    vi.mocked(pauseMonitor).mockResolvedValue({ ...MONITOR, state: "paused" });
    vi.mocked(testMonitor).mockResolvedValue({
      status: "ok",
      value: 44,
      value_text: null,
      would_alert: true,
      summary: "Price Scout: $44.00 (below $45.00)",
      quiet_hours: false,
      events: [],
    });
    renderPanel();

    expect(await screen.findByText("Price Scout")).toBeInTheDocument();
    expect(screen.getByTestId("monitor-failed-check")).toHaveTextContent(
      "Last check unavailable: page unavailable",
    );
    fireEvent.click(screen.getByTestId("monitor-pause-monitor-1"));
    await waitFor(() => expect(pauseMonitor).toHaveBeenCalledWith("monitor-1"));

    fireEvent.change(screen.getByLabelText("Test value for Price Scout"), {
      target: { value: "44" },
    });
    fireEvent.click(screen.getByTestId("monitor-test-monitor-1"));
    expect(await screen.findByTestId("monitor-test-result")).toHaveTextContent(
      "Would alert: Price Scout: $44.00",
    );
  });

  it("loads observation and event history on demand", async () => {
    vi.mocked(listMonitors).mockResolvedValue([MONITOR]);
    vi.mocked(getMonitorHistory).mockResolvedValue({
      monitor: MONITOR,
      observations: [
        {
          id: "obs-1",
          monitor_id: MONITOR.id,
          observed_at: 1200,
          status: "unavailable",
          value: null,
          value_text: null,
          source_url: "https://example.com/item",
          evidence: null,
          error: "page unavailable",
          created_at: 1200,
        },
      ],
      events: [
        {
          id: "evt-1",
          monitor_id: MONITOR.id,
          event_key: "breach:1",
          kind: "threshold_breach",
          observed_at: 1100,
          previous_value: 55,
          new_value: 44,
          threshold: 45,
          summary: "Price Scout: $55.00 -> $44.00 (below $45.00)",
          source_url: "https://example.com/item",
          observation_id: "obs-0",
          delivery_status: "delivered",
          delivered_at: 1100,
          deliver_after: 1100,
          inbox_item_id: "item-1",
          delivery_error: null,
          created_at: 1100,
        },
      ],
    });
    renderPanel();

    await screen.findByText("Price Scout");
    fireEvent.click(screen.getByTestId("monitor-history-monitor-1"));
    const history = await screen.findByTestId("monitor-history-list");
    await waitFor(() => expect(history).toHaveTextContent("unavailable"));
    expect(history).toHaveTextContent("threshold_breach");
    expect(history).toHaveTextContent("Price Scout: $55.00 -> $44.00");
  });
});
