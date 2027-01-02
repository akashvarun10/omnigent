import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as RoutingModule from "@/lib/routing";

const mocks = vi.hoisted(() => ({
  hosts: [] as Record<string, unknown>[],
  sessions: [] as Record<string, unknown>[],
  terminals: [] as Record<string, unknown>[],
  health: vi.fn(),
  disconnect: vi.fn(),
  revoke: vi.fn(),
  reconnect: vi.fn(),
  preflight: vi.fn(),
  fetchTerminals: vi.fn(),
  navigate: vi.fn(),
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
}));

vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({ data: mocks.hosts, isLoading: false }),
  fetchHostDiagnostics: mocks.health,
  disconnectHost: mocks.disconnect,
  revokeHost: mocks.revoke,
  reconnectHostSession: mocks.reconnect,
  preflightHostHandoff: mocks.preflight,
}));

vi.mock("@/hooks/useConversations", () => ({
  useConversations: () => ({ data: { pages: [{ data: mocks.sessions }] } }),
}));

vi.mock("@/hooks/useTerminals", () => ({
  fetchTerminals: mocks.fetchTerminals,
  findAgentTerminal: (terminals: { id: string }[]) =>
    terminals.find((terminal) =>
      ["terminal_tui_main", "terminal_claude_main", "terminal_codex_main"].includes(terminal.id),
    ) ?? null,
  terminalTabKey: (terminal: { id: string }) => `terminal:${terminal.id}`,
}));

vi.mock("@/lib/routing", async (importOriginal) => {
  const actual = await importOriginal<typeof RoutingModule>();
  return { ...actual, useNavigate: () => mocks.navigate };
});

vi.mock("@/lib/analytics", () => ({
  useOmnigentPageView: () => {},
  useOmnigentAnalytics: () => ({
    trackClick: vi.fn(),
    trackValueChange: vi.fn(),
  }),
}));

vi.mock("@/shell/WorkspacePathField", () => ({
  WorkspacePathField: ({ value }: { value: string }) => (
    <div data-testid="workspace-field">{value}</div>
  ),
}));

vi.mock("@/shell/WorkspacePickerDialog", () => ({
  WorkspacePickerDialog: () => null,
}));

vi.mock("sonner", () => ({
  toast: { success: mocks.toastSuccess, error: mocks.toastError },
}));

import { MachinesPage } from "./MachinesPage";
import { resetMachinesPreferencesForTests } from "@/lib/machinesPreferences";
import { readSessionWorkspaceState } from "@/lib/sessionWorkspaceState";

const macHost = {
  host_id: "host_mac",
  name: "studio-mac",
  machine_label: "Studio Mac",
  owner: "alice",
  status: "online",
  platform: "darwin",
  host_kind: "mac",
  capabilities: ["long_session_messages", "clone_repository"],
  last_heartbeat_age_s: 12,
  available_runtimes: ["claude-native", "codex-native"],
  session_counts: { total: 1, active: 1, running: 1, waiting: 0, idle: 0, failed: 0 },
  configured_harnesses: { "claude-native": true },
};

const vpsHost = {
  host_id: "host_vps",
  name: "build-vps",
  machine_label: "Build VPS",
  owner: "alice",
  status: "online",
  platform: "linux",
  host_kind: "vps",
  capabilities: [],
  last_heartbeat_age_s: 30,
  available_runtimes: ["claude-native"],
  session_counts: { total: 0, active: 0, running: 0, waiting: 0, idle: 0, failed: 0 },
  configured_harnesses: { "claude-native": true },
};

const cloudHost = {
  host_id: "host_cloud",
  name: "sandbox-1",
  machine_label: "Sandbox 1",
  owner: "alice",
  status: "offline",
  platform: null,
  host_kind: "cloud",
  sandbox_provider: "modal",
  capabilities: null,
  last_heartbeat_age_s: 500,
  available_runtimes: null,
  session_counts: { total: 0, active: 0, running: 0, waiting: 0, idle: 0, failed: 0 },
  configured_harnesses: null,
};

const session = {
  id: "conv_1",
  title: "Fix inventory",
  host_id: "host_mac",
  workspace: "/work/app",
  git_branch: "feature",
  runner_id: "runner_1",
  status: "running",
  archived: false,
  labels: {},
  created_at: 1,
  updated_at: 2,
  permission_level: 4,
};

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/machines"]}>
        <MachinesPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  localStorage.clear();
  resetMachinesPreferencesForTests();
  mocks.hosts = [macHost, vpsHost, cloudHost];
  mocks.sessions = [session];
  mocks.terminals = [{ id: "terminal_tui_main", name: "tui", session: "main", running: true }];
  mocks.health.mockReset();
  mocks.disconnect.mockReset();
  mocks.revoke.mockReset();
  mocks.reconnect.mockReset();
  mocks.preflight.mockReset();
  mocks.fetchTerminals.mockReset();
  mocks.fetchTerminals.mockResolvedValue(mocks.terminals);
  mocks.navigate.mockReset();
  mocks.toastSuccess.mockReset();
  mocks.toastError.mockReset();
  sessionStorage.clear();
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("MachinesPage", () => {
  it("groups machines by Mac, VPS and cloud and searches across metadata", () => {
    renderPage();
    expect(screen.getByTestId("machines-group-mac")).toBeInTheDocument();
    expect(screen.getByTestId("machines-group-vps")).toBeInTheDocument();
    expect(screen.getByTestId("machines-group-cloud")).toBeInTheDocument();
    expect(screen.getByText("Studio Mac")).toBeInTheDocument();
    expect(screen.getByText("Build VPS")).toBeInTheDocument();
    expect(screen.getByText("Sandbox 1")).toBeInTheDocument();
    expect(screen.getByTestId("machine-card-host_mac")).toHaveTextContent("claude-native");

    fireEvent.change(screen.getByLabelText("Search machines and sessions"), {
      target: { value: "vps" },
    });
    expect(screen.queryByTestId("machine-card-host_mac")).toBeNull();
    expect(screen.getByTestId("machine-card-host_vps")).toBeInTheDocument();
  });

  it("loads health diagnostics and explains disconnect impact before confirming", async () => {
    mocks.health.mockResolvedValue({
      ...macHost,
      host_id: "host_mac",
      name: "studio-mac",
      owner: "alice",
      status: "online",
      tunnel_connected: true,
      version: "0.1.0",
      connected_at: 1,
      heartbeat_age_s: 12,
      checks: [
        { name: "heartbeat", status: "ok", detail: "last heartbeat 12s ago" },
        { name: "tunnel", status: "connected", detail: "live on this replica" },
      ],
    });
    mocks.disconnect.mockResolvedValue({
      host_id: "host_mac",
      status: "offline",
      disconnected: true,
      impact: {
        total_sessions: 1,
        active_sessions: 1,
        note: "Existing runners keep running; new launches fail until reconnect.",
      },
    });
    renderPage();

    const card = screen.getByTestId("machine-card-host_mac");
    fireEvent.click(withinCard(card, "Health"));
    await waitFor(() =>
      expect(screen.getByTestId("machine-diagnostics-host_mac")).toHaveTextContent(
        "tunnel · connected",
      ),
    );

    fireEvent.click(withinCard(card, "Disconnect"));
    expect(screen.getByTestId("host-control-dialog")).toHaveTextContent(
      "Existing runners keep running",
    );
    fireEvent.click(screen.getByRole("button", { name: "Disconnect now" }));
    await waitFor(() => expect(mocks.disconnect).toHaveBeenCalledWith("host_mac"));
  });

  it("checks a destination before moving and reconnects an existing runner separately", async () => {
    mocks.reconnect.mockResolvedValue({
      session_id: "conv_1",
      host_id: "host_mac",
      runner_id: "runner_1",
      runner_status: "alive",
      reconnected: true,
      created_runner: false,
      attach: "terminal-attach",
    });
    mocks.preflight.mockResolvedValue({
      mode: "move",
      allowed: false,
      host_id: "host_vps",
      session_id: "conv_1",
      source_host_id: "host_mac",
      workspace: "/work/app",
      checks: [
        { name: "workspace", status: "pass", detail: "workspace exists: /work/app" },
        {
          name: "repository_revision",
          status: "pass",
          detail: "selected workspace is on expected branch 'feature'",
        },
        {
          name: "credentials",
          status: "pass",
          detail: "required runtime 'claude-native' is ready",
        },
        {
          name: "artifacts",
          status: "unverified",
          detail: "source artifacts require a verified transfer via #35",
        },
      ],
      note: "Required destination evidence is unverified; moving work stays blocked.",
    });
    renderPage();

    fireEvent.click(screen.getByRole("button", { name: /Reconnect/ }));
    await waitFor(() => expect(mocks.reconnect).toHaveBeenCalledWith("host_mac", "conv_1"));
    await waitFor(() => expect(mocks.navigate).toHaveBeenCalledWith("/c/conv_1"));
    expect(mocks.fetchTerminals).toHaveBeenCalledWith("conv_1");
    expect(readSessionWorkspaceState("conv_1").selectedTerminalKey).toBe(
      "terminal:terminal_tui_main",
    );
    expect(mocks.toastSuccess).toHaveBeenCalledWith(
      "Opening the existing terminal — no new runner was created.",
    );

    fireEvent.change(screen.getByLabelText("Session to check"), {
      target: { value: "conv_1" },
    });
    await waitFor(() => expect(screen.getByLabelText("Destination host")).toHaveValue("host_vps"));
    fireEvent.click(screen.getByRole("button", { name: "Check destination" }));
    await waitFor(() =>
      expect(mocks.preflight).toHaveBeenCalledWith("host_vps", {
        session_id: "conv_1",
        workspace: "/work/app",
      }),
    );
    const result = await screen.findByTestId("handoff-result");
    expect(result).toHaveTextContent("Move work");
    expect(result).toHaveTextContent("Unverified");
    expect(screen.getByTestId("handoff-check-repository_revision")).toHaveTextContent(
      "selected workspace is on expected branch 'feature'",
    );
    expect(screen.getByTestId("handoff-check-artifacts")).toHaveTextContent("unverified");
  });

  it("opens the terminal view for a terminal-first session after reconnect", async () => {
    mocks.sessions = [{ ...session, labels: { "omnigent.ui": "terminal" } }];
    mocks.terminals = [{ id: "terminal_tui_main", name: "tui", session: "main", running: true }];
    mocks.fetchTerminals.mockResolvedValue(mocks.terminals);
    mocks.reconnect.mockResolvedValue({
      session_id: "conv_1",
      host_id: "host_mac",
      runner_id: "runner_1",
      runner_status: "alive",
      reconnected: true,
      created_runner: false,
      attach: "terminal-attach",
    });
    renderPage();

    fireEvent.click(screen.getByRole("button", { name: /Reconnect/ }));
    await waitFor(() => expect(mocks.navigate).toHaveBeenCalledWith("/c/conv_1?view=terminal"));
    expect(sessionStorage.getItem("omnigent.web.panel-key:conv_1")).toBe(
      "terminal:terminal_tui_main",
    );
  });

  it("reports an unavailable terminal or runner instead of success", async () => {
    mocks.fetchTerminals.mockResolvedValue([]);
    mocks.reconnect.mockResolvedValue({
      session_id: "conv_1",
      host_id: "host_mac",
      runner_id: "runner_1",
      runner_status: "alive",
      reconnected: true,
      created_runner: false,
      attach: "terminal-attach",
    });
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: /Reconnect/ }));
    await waitFor(() =>
      expect(mocks.toastError).toHaveBeenCalledWith(
        expect.stringContaining("no existing terminal is available"),
      ),
    );
    expect(mocks.navigate).not.toHaveBeenCalled();
    expect(mocks.toastSuccess).not.toHaveBeenCalled();

    mocks.reconnect.mockRejectedValue(
      new Error("Existing runner is unavailable (dead); no new runner was created."),
    );
    fireEvent.click(screen.getByRole("button", { name: /Reconnect/ }));
    await waitFor(() =>
      expect(mocks.toastError).toHaveBeenCalledWith(
        "Existing runner is unavailable (dead); no new runner was created.",
      ),
    );
    expect(mocks.navigate).not.toHaveBeenCalled();
    expect(mocks.toastSuccess).not.toHaveBeenCalled();
  });
});

function withinCard(card: HTMLElement, name: string): HTMLElement {
  const button = Array.from(card.querySelectorAll("button")).find(
    (candidate) => candidate.textContent?.trim() === name,
  );
  if (!button) throw new Error(`No ${name} button in machine card`);
  return button;
}
