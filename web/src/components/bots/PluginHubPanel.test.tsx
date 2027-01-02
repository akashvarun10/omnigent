import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { BotSummary } from "@/lib/botsApi";
import type { Host } from "@/hooks/useHosts";
import type { BotPluginsResponse } from "@/lib/pluginHub";
import { PluginHubPanel } from "./PluginHubPanel";

const authenticatedFetch = vi.fn();

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: (...args: unknown[]) => authenticatedFetch(...args),
}));
vi.mock("@/lib/host", () => ({
  getOmnigentServerIdentity: () => "test-server",
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

const host: Host = {
  host_id: "host_1",
  name: "Laptop",
  owner: "owner",
  status: "online",
};

const bot: BotSummary = {
  id: "bot_alpha",
  slug: "alpha",
  name: "Alpha",
  title: "",
  avatar_seed: "orbit",
  instructions: "",
  is_primary: false,
  default_agent_id: null,
  default_harness: "claude-native",
  default_model: null,
  default_reasoning_effort: null,
  execution_mode: "local",
  default_host_id: "host_1",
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
  resolved_model: null,
  resolved_reasoning_effort: null,
  active_thread_count: 0,
  last_activity_at: 1,
  home_session_title: null,
};

function pluginResponse(overrides: Partial<BotPluginsResponse> = {}): BotPluginsResponse {
  return {
    bot_id: bot.id,
    host_id: host.host_id,
    harness: "claude",
    catalog: [
      {
        id: "review-toolkit",
        name: "review-toolkit",
        version: "1.0.0",
        source: "bundled:review-toolkit@1.0.0",
        marketplace: "omnigent",
        description: "Adds a structured review checklist skill and command.",
        supported_harnesses: ["claude", "pi"],
        auth: {
          method: "host_reference",
          refs: ["keychain:review-toolkit-token"],
          scopes: ["review:read"],
        },
        permissions: [
          {
            id: "workspace-read",
            label: "Read workspace files",
            description: "Inspect project files selected for review.",
          },
        ],
        required_binaries: ["claude"],
        compatible: true,
        installed_on_host: false,
        installed_version: null,
        enabled_for_bot: false,
        connection_id: null,
        auth_ref: null,
        host_id: host.host_id,
        harness: "claude",
        status: "not_installed",
        remedy: "Review permissions and install the plugin.",
      },
    ],
    installed: [],
    connections: [],
    ...overrides,
  };
}

function renderPanel() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <PluginHubPanel bot={bot} hosts={[host]} initialHostId={host.host_id} />
    </QueryClientProvider>,
  );
}

describe("PluginHubPanel", () => {
  beforeEach(() => {
    authenticatedFetch.mockReset();
  });
  afterEach(() => cleanup());

  it("shows requested permissions before install and sends host reference only", async () => {
    const user = userEvent.setup();
    authenticatedFetch.mockResolvedValue(Response.json(pluginResponse()));
    renderPanel();

    await screen.findByText("review-toolkit");
    await user.click(screen.getByRole("button", { name: /review-toolkit/ }));
    expect(screen.getByText("Requested permissions")).toBeInTheDocument();
    expect(screen.getByText("Read workspace files")).toBeInTheDocument();
    expect(screen.getByText(/Scopes: review:read/)).toBeInTheDocument();

    const authInput = screen.getByLabelText("Host credential reference");
    await user.clear(authInput);
    await user.type(authInput, "env:PLUGIN_HUB_TEST_TOKEN");
    authenticatedFetch.mockResolvedValueOnce(
      Response.json({ plugin: { ...pluginResponse().catalog[0], status: "ready" } }),
    );
    await user.click(screen.getByRole("button", { name: "Install on Laptop" }));

    await waitFor(() => {
      const post = authenticatedFetch.mock.calls.find(
        ([, init]) => (init as RequestInit | undefined)?.method === "POST",
      );
      expect(post).toBeTruthy();
      const [url, init] = post!;
      expect(String(url)).toBe("/v1/bots/bot_alpha/plugins/review-toolkit/install");
      const body = JSON.parse(String((init as RequestInit).body));
      expect(body).toMatchObject({
        host_id: "host_1",
        harness: "claude",
        auth_ref: "env:PLUGIN_HUB_TEST_TOKEN",
        confirm_permissions: true,
      });
    });
  });

  it("shows installed, needs-sign-in state with remedy, and filters by runtime", async () => {
    const user = userEvent.setup();
    authenticatedFetch.mockImplementation(async (url: string) => {
      const harness = new URL(String(url), "http://example.test").searchParams.get("harness");
      if (harness === "codex") {
        const base = pluginResponse({ harness: "codex" });
        base.catalog[0] = {
          ...base.catalog[0],
          compatible: false,
          status: "incompatible",
          remedy: "Use one of: claude, pi.",
        };
        return Response.json(base);
      }
      const installed = pluginResponse();
      installed.catalog[0] = {
        ...installed.catalog[0],
        installed_on_host: true,
        enabled_for_bot: true,
        connection_id: "pc_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        status: "needs_sign_in",
        remedy: "Provide keychain:review-toolkit-token on the host and refresh.",
      };
      installed.installed = [
        {
          name: "review-toolkit",
          version: "1.0.0",
          marketplace: "omnigent",
          harness: "claude",
          enabled: true,
        },
      ];
      return Response.json(installed);
    });
    renderPanel();

    await screen.findByText("review-toolkit");
    await user.click(screen.getByRole("tab", { name: /Installed/ }));
    expect(screen.getAllByText(/Installed on host/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/Enabled for bot/).length).toBeGreaterThan(0);
    expect(screen.getByText(/Provide keychain:review-toolkit-token/)).toBeInTheDocument();

    await user.selectOptions(screen.getByLabelText("Plugin runtime"), "codex");
    await waitFor(() => {
      expect(
        authenticatedFetch.mock.calls.some(([url]) => String(url).includes("harness=codex")),
      ).toBe(true);
    });
    await user.click(screen.getByRole("tab", { name: /Catalog/ }));
    expect(await screen.findAllByText("Incompatible")).not.toHaveLength(0);
    await user.click(screen.getByRole("button", { name: /review-toolkit/ }));
    expect(screen.getAllByText(/Use one of: claude, pi/).length).toBeGreaterThan(0);
  });
});
