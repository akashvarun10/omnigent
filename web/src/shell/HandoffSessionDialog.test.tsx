import { testAgent } from "@/test/agentFixtures";
import type * as ReactRouterDomModule from "react-router-dom";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import type * as WorkspacePickerModule from "./WorkspacePicker";

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { TooltipProvider } from "@/components/ui/tooltip";
import { useSessionAgent } from "@/hooks/useAgents";
import {
  prefetchAvailableAgentDetails,
  useAvailableAgents,
  type AvailableAgent,
} from "@/hooks/useAvailableAgents";
import { useDirectorySessions } from "@/hooks/useDirectorySessions";
import {
  checkHostDirectory,
  hostDirectoryMissing,
  useHostFilesystem,
} from "@/hooks/useHostFilesystem";
import { useHostModelOptions, useHosts, type Host } from "@/hooks/useHosts";
import { useSession } from "@/hooks/useSession";
import { useRunnerHealthRegistration } from "@/hooks/RunnerHealthProvider";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import { clearSessionDrafts, getSessionDraft } from "@/lib/sessionDrafts";
import { takeListedForkSources } from "@/lib/forkSources";
import { ON_DEMAND_EXECUTION_STORAGE_KEY } from "@/lib/onDemandExecution";
import {
  clearRecentlyCreated,
  recentlyCreatedSessions,
  type ConversationsInfiniteData,
} from "@/lib/sessionListCache";
import {
  fetchSessionRepositoryBranches,
  handoffSession,
  launchRunner,
  postEvent,
} from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";
import { toast } from "sonner";
import { HandoffSessionDialog } from "./HandoffSessionDialog";

vi.mock("sonner", () => ({
  toast: { error: vi.fn() },
}));

const navigateMock = vi.fn();
vi.mock("react-router-dom", async (importOriginal) => {
  const actual = await importOriginal<typeof ReactRouterDomModule>();
  return { ...actual, useNavigate: () => navigateMock };
});

vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  fetchSessionRepositoryBranches: vi.fn(),
  handoffSession: vi.fn(),
  launchRunner: vi.fn(),
  postEvent: vi.fn(),
}));

vi.mock("@/hooks/useAvailableAgents", () => ({
  useAvailableAgents: vi.fn(),
  prefetchAvailableAgentDetails: vi.fn(),
}));
vi.mock("@/hooks/useAgents", () => ({ useSessionAgent: vi.fn() }));
vi.mock("@/hooks/useSession", async (importOriginal) => ({
  sessionQueryOptions: (await importOriginal<{ sessionQueryOptions: unknown }>())
    .sessionQueryOptions,
  useSession: vi.fn(),
}));
vi.mock("@/hooks/useHosts", () => ({ useHosts: vi.fn(), useHostModelOptions: vi.fn() }));
vi.mock("@/hooks/useDirectorySessions", () => ({ useDirectorySessions: vi.fn() }));
vi.mock("@/hooks/RunnerHealthProvider", () => ({ useRunnerHealthRegistration: vi.fn() }));
vi.mock("@/hooks/useHostFilesystem", () => ({
  useHostFilesystem: vi.fn(),
  checkHostDirectory: vi.fn(),
  hostDirectoryMissing: vi.fn(),
}));
vi.mock("./WorkspacePicker", async (importActual) => ({
  ...(await importActual<typeof WorkspacePickerModule>()),
  WorkspacePicker: () => <div data-testid="mock-workspace-picker" />,
}));

const handoffSessionMock = vi.mocked(handoffSession);
const fetchSessionRepositoryBranchesMock = vi.mocked(fetchSessionRepositoryBranches);
const launchRunnerMock = vi.mocked(launchRunner);
const postEventMock = vi.mocked(postEvent);
const useAvailableAgentsMock = vi.mocked(useAvailableAgents);
const useSessionAgentMock = vi.mocked(useSessionAgent);
const useHostsMock = vi.mocked(useHosts);
const useHostModelOptionsMock = vi.mocked(useHostModelOptions);
const useSessionMock = vi.mocked(useSession);
const useDirectorySessionsMock = vi.mocked(useDirectorySessions);
const useRunnerHealthMock = vi.mocked(useRunnerHealthRegistration);
const useHostFilesystemMock = vi.mocked(useHostFilesystem);
const checkHostDirectoryMock = vi.mocked(checkHostDirectory);
const hostDirectoryMissingMock = vi.mocked(hostDirectoryMissing);
const prefetchAvailableAgentDetailsMock = vi.mocked(prefetchAvailableAgentDetails);

function host(overrides: Partial<Host> = {}): Host {
  return {
    host_id: "host_1",
    name: "devbox",
    owner: "dev",
    status: "online",
    ...overrides,
  } as Host;
}

const ALL_AGENTS: AvailableAgent[] = [
  testAgent("ag_claude_native", "claude-native-ui", {
    display_name: "Claude Code",
    harness: "claude-native",
    builtin: true,
  }),
  testAgent("ag_codex_native", "codex-native-ui", {
    display_name: "Codex",
    harness: "codex-native",
    builtin: true,
  }),
  testAgent("ag_antigravity_native", "antigravity-native-ui", {
    display_name: "Antigravity",
    harness: "antigravity-native",
    builtin: true,
  }),
  testAgent("ag_pi_native", "pi-native-ui", {
    display_name: "Pi",
    harness: "pi-native",
    builtin: true,
  }),
  testAgent("ag_kiro_native", "kiro-native-ui", {
    display_name: "Kiro",
    harness: "kiro-native",
    builtin: true,
  }),
  testAgent("ag_custom", "my-custom-agent", {
    display_name: "My Custom Agent",
    harness: "claude-sdk",
    builtin: false,
  }),
];

function openAgentSelect(): void {
  const trigger = screen.getByTestId("handoff-session-agent-select");
  fireEvent.pointerDown(trigger, new MouseEvent("pointerdown", { bubbles: true, button: 0 }));
  fireEvent.click(trigger);
}

function openHostSelect(): void {
  const trigger = screen.getByTestId("handoff-session-host-select");
  fireEvent.pointerDown(trigger, new MouseEvent("pointerdown", { bubbles: true, button: 0 }));
  fireEvent.click(trigger);
}

function renderDialog(
  props: {
    sourceSessionId?: string;
    sourceTitle?: string | null;
    sourceWorkspace?: string | null;
    sourceHostId?: string | null;
    sourceGitBranch?: string | null;
    info?: Partial<ServerInfo>;
  } = {},
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const invalidateSpy = vi.spyOn(client, "invalidateQueries");
  const onOpenChange = vi.fn();
  const initialCache: ConversationsInfiniteData = {
    pages: [{ data: [], first_id: null, last_id: null, has_more: false }],
    pageParams: [undefined],
  };
  client.setQueryData(["conversations", "", false], initialCache);

  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, ...props.info }}>
        <TooltipProvider>
          <MemoryRouter>
            <HandoffSessionDialog
              sourceSessionId={props.sourceSessionId ?? "conv_src"}
              sourceTitle={props.sourceTitle ?? "Fix auth flow"}
              sourceWorkspace={props.sourceWorkspace}
              sourceHostId={props.sourceHostId}
              sourceGitBranch={props.sourceGitBranch}
              open
              onOpenChange={onOpenChange}
            />
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );

  return { client, invalidateSpy, onOpenChange };
}

beforeEach(() => {
  clearSessionDrafts();
  localStorage.clear();
  handoffSessionMock.mockReset();
  fetchSessionRepositoryBranchesMock.mockReset().mockResolvedValue({ repositories: [] });
  launchRunnerMock.mockReset().mockResolvedValue({ runnerId: "run_1" });
  postEventMock.mockReset().mockResolvedValue({ queued: true });
  navigateMock.mockReset();
  vi.mocked(toast.error).mockReset();
  checkHostDirectoryMock.mockReset().mockResolvedValue(null);
  hostDirectoryMissingMock.mockReset().mockResolvedValue(false);
  prefetchAvailableAgentDetailsMock.mockReset();

  useAvailableAgentsMock.mockReturnValue({
    data: ALL_AGENTS,
  } as unknown as ReturnType<typeof useAvailableAgents>);
  useSessionAgentMock.mockReturnValue({
    data: { id: "ag_claude_native", name: "claude-native-ui", harness: "claude-native" },
  } as unknown as ReturnType<typeof useSessionAgent>);
  useSessionMock.mockReturnValue({
    session: {
      id: "conv_src",
      agentId: "ag_claude_native",
      agentName: "claude-native-ui",
      harness: "claude-native",
      status: "idle",
      createdAt: 100,
      title: "Fix auth flow",
      workspace: "/Users/a/repo",
      hostId: "host_1",
      items: [],
      pendingElicitations: [],
      permissionLevel: null,
      parentSessionId: null,
      subAgentName: null,
      kind: "default",
    } satisfies Session,
    isLoading: false,
    error: null,
  } as unknown as ReturnType<typeof useSession>);
  useHostsMock.mockImplementation(
    (options) =>
      ({
        data: options?.includeSandbox
          ? [host()]
          : [host()].filter((candidate) => !candidate.sandbox_provider),
      }) as ReturnType<typeof useHosts>,
  );
  useHostModelOptionsMock.mockReturnValue({
    data: [],
    isLoading: false,
    error: null,
  } as unknown as ReturnType<typeof useHostModelOptions>);
  useDirectorySessionsMock.mockReturnValue({ data: [] } as unknown as ReturnType<
    typeof useDirectorySessions
  >);
  useRunnerHealthMock.mockReturnValue(new Map());
  useHostFilesystemMock.mockReturnValue({
    data: undefined,
    isLoading: false,
    error: null,
  } as unknown as ReturnType<typeof useHostFilesystem>);
});

afterEach(() => {
  cleanup();
  clearRecentlyCreated();
  localStorage.clear();
});

describe("HandoffSessionDialog", () => {
  it("lists all selectable agents including Antigravity and Kiro and labels the current harness", () => {
    renderDialog({ sourceWorkspace: "/Users/a/repo", sourceHostId: "host_1" });

    expect(screen.getByTestId("handoff-session-title-input")).toHaveAttribute(
      "placeholder",
      "Handoff: Fix auth flow",
    );

    openAgentSelect();
    for (const agent of ALL_AGENTS) {
      expect(screen.getByTestId(`handoff-session-agent-option-${agent.id}`)).toBeInTheDocument();
    }
    expect(screen.getByTestId("handoff-session-agent-option-ag_claude_native")).toHaveTextContent(
      "Current",
    );
    expect(
      screen.getByTestId("handoff-session-agent-option-ag_codex_native"),
    ).not.toHaveTextContent("Current");
  });

  it("toggles between Latest status (default) and Full transcript context", () => {
    renderDialog({ sourceWorkspace: "/Users/a/repo", sourceHostId: "host_1" });

    const statusRadio = screen.getByTestId("handoff-mode-status") as HTMLInputElement;
    const transcriptRadio = screen.getByTestId("handoff-mode-transcript") as HTMLInputElement;

    expect(statusRadio.checked).toBe(true);
    expect(transcriptRadio.checked).toBe(false);
    expect(
      screen.getByText(/Works even if the source provider is out of quota or errored/i),
    ).toBeInTheDocument();

    fireEvent.click(transcriptRadio);
    expect(statusRadio.checked).toBe(false);
    expect(transcriptRadio.checked).toBe(true);
  });

  it("shows OnDemandExecutionPicker for Codex and Antigravity and keeps Claude Code and Pi Local", () => {
    localStorage.setItem(ON_DEMAND_EXECUTION_STORAGE_KEY, "auto");
    renderDialog({ sourceWorkspace: "/Users/a/repo", sourceHostId: "host_1" });

    // Source starts on Claude Code -> Local indicator only.
    expect(screen.getByTestId("handoff-session-execution-local-indicator")).toHaveTextContent(
      "Local",
    );

    // Switch to Antigravity -> eligible for AGY Cloud offload.
    openAgentSelect();
    fireEvent.click(screen.getByTestId("handoff-session-agent-option-ag_antigravity_native"));
    expect(screen.getByTestId("handoff-session-execution-trigger")).toHaveTextContent("Auto (CPU)");

    fireEvent.click(screen.getByTestId("handoff-session-execution-trigger"));
    expect(screen.getByTestId("handoff-session-execution-option-cloud")).toHaveTextContent(
      "AGY Cloud",
    );

    // Switch to Pi -> Local indicator only.
    openAgentSelect();
    fireEvent.click(screen.getByTestId("handoff-session-agent-option-ag_pi_native"));
    expect(screen.getByTestId("handoff-session-execution-local-indicator")).toHaveTextContent(
      "Local",
    );

    // Switch to Codex -> eligible for Codex Cloud offload.
    openAgentSelect();
    fireEvent.click(screen.getByTestId("handoff-session-agent-option-ag_codex_native"));
    fireEvent.click(screen.getByTestId("handoff-session-execution-trigger"));
    expect(screen.getByTestId("handoff-session-execution-option-cloud")).toHaveTextContent(
      "Codex Cloud",
    );
  });

  it("submits handoff with on-demand cloud labels, launches runner, posts prompt, updates caches, and navigates", async () => {
    localStorage.setItem(ON_DEMAND_EXECUTION_STORAGE_KEY, "auto");
    let finishLaunch!: () => void;
    launchRunnerMock.mockReturnValueOnce(
      new Promise((resolve) => {
        finishLaunch = () => resolve({ runnerId: "run_1" });
      }),
    );
    const createdSession: Session = {
      id: "conv_handoff_1",
      agentId: "ag_codex_native",
      agentName: "codex-native-ui",
      status: "idle",
      createdAt: 200,
      title: "Handoff to Codex",
      workspace: "/Users/a/repo",
      hostId: "host_1",
      items: [],
      pendingElicitations: [],
      permissionLevel: null,
      parentSessionId: null,
      subAgentName: null,
      kind: "default",
    };
    handoffSessionMock.mockResolvedValue({
      session: createdSession,
      handoffPrompt: "Recap of session conv_src",
      truncated: false,
      omittedItems: 0,
      sourceItemCount: 8,
      mode: "transcript",
    });

    const { client, invalidateSpy, onOpenChange } = renderDialog({
      sourceWorkspace: "/Users/a/repo",
      sourceHostId: "host_1",
    });

    // Pick Codex + transcript mode + Cloud execution + custom title
    openAgentSelect();
    fireEvent.click(screen.getByTestId("handoff-session-agent-option-ag_codex_native"));
    fireEvent.click(screen.getByTestId("handoff-mode-transcript"));
    fireEvent.click(screen.getByTestId("handoff-session-execution-trigger"));
    fireEvent.click(screen.getByTestId("handoff-session-execution-option-cloud"));
    fireEvent.change(screen.getByTestId("handoff-session-title-input"), {
      target: { value: "Handoff to Codex" },
    });

    fireEvent.click(screen.getByTestId("handoff-session-submit"));

    await waitFor(() => expect(handoffSessionMock).toHaveBeenCalledOnce());
    const [handoffSourceId, handoffBody] = handoffSessionMock.mock.calls[0]!;
    expect(handoffSourceId).toBe("conv_src");
    expect(handoffBody).toEqual(
      expect.objectContaining({
        mode: "transcript",
        agentId: "ag_codex_native",
        title: "Handoff to Codex",
        hostType: "external",
        labels: {
          "omnigent.execution": "remote",
          "omnigent.offload_reason": "user_cloud",
        },
        sendImmediately: true,
      }),
    );
    expect(handoffBody).not.toHaveProperty("hostId");
    expect(handoffBody).not.toHaveProperty("workspace");

    expect(launchRunnerMock).toHaveBeenCalledWith("host_1", "conv_handoff_1", "/Users/a/repo");
    expect(postEventMock).not.toHaveBeenCalled();
    finishLaunch();
    await waitFor(() => expect(postEventMock).toHaveBeenCalledOnce());
    expect(postEventMock).toHaveBeenCalledWith(
      "conv_handoff_1",
      {
        type: "message",
        data: {
          role: "user",
          content: [{ type: "input_text", text: "Recap of session conv_src" }],
        },
      },
      { holdWhenHostOffline: true },
    );

    expect(takeListedForkSources((id) => id === "conv_handoff_1")).toEqual(
      new Map([["conv_handoff_1", "conv_src"]]),
    );
    expect(recentlyCreatedSessions.has("conv_handoff_1")).toBe(true);
    const cached = client.getQueryData<ConversationsInfiniteData>(["conversations", "", false]);
    expect(cached?.pages[0]?.data.some((row) => row.id === "conv_handoff_1")).toBe(true);
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["conversations"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["project-sessions"] });

    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(navigateMock).toHaveBeenCalledWith("/c/conv_handoff_1");
  });

  it("skips launchRunner and client postEvent when handing off to a managed sandbox", async () => {
    const managedSession: Session = {
      id: "conv_handoff_sandbox",
      agentId: "ag_antigravity_native",
      agentName: "antigravity-native-ui",
      status: "idle",
      createdAt: 300,
      title: "Handoff: Fix auth flow",
      items: [],
      pendingElicitations: [],
      permissionLevel: null,
      parentSessionId: null,
      subAgentName: null,
      kind: "default",
    };
    handoffSessionMock.mockResolvedValue({
      session: managedSession,
      handoffPrompt: "Summary prompt",
      truncated: false,
      omittedItems: 0,
      sourceItemCount: 4,
      mode: "status",
    });

    renderDialog({
      sourceWorkspace: "/Users/a/repo",
      sourceHostId: "host_1",
      info: { managed_sandboxes_enabled: true, sandbox_providers: ["arclet"] },
    });

    openAgentSelect();
    fireEvent.click(screen.getByTestId("handoff-session-agent-option-ag_antigravity_native"));
    openHostSelect();
    fireEvent.click(screen.getByTestId("handoff-session-sandbox-option"));
    fireEvent.click(screen.getByTestId("handoff-session-submit"));

    await waitFor(() => expect(handoffSessionMock).toHaveBeenCalledOnce());
    await waitFor(() => expect(navigateMock).toHaveBeenCalledWith("/c/conv_handoff_sandbox"));
    expect(handoffSessionMock).toHaveBeenCalledWith(
      "conv_src",
      expect.objectContaining({
        mode: "status",
        agentId: "ag_antigravity_native",
        hostType: "managed",
        sandboxProvider: "arclet",
        sendImmediately: true,
      }),
    );
    expect(launchRunnerMock).not.toHaveBeenCalled();
    expect(postEventMock).not.toHaveBeenCalled();
  });

  it("surfaces handoff errors inline without closing or navigating", async () => {
    handoffSessionMock.mockRejectedValue(new Error("Backend handoff failed"));
    const { onOpenChange } = renderDialog({
      sourceWorkspace: "/Users/a/repo",
      sourceHostId: "host_1",
    });

    fireEvent.click(screen.getByTestId("handoff-session-submit"));

    expect(await screen.findByTestId("handoff-session-error")).toHaveTextContent(
      "Backend handoff failed",
    );
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    expect(navigateMock).not.toHaveBeenCalled();
  });

  it.each(["launch", "send", "rejected", "denied"] as const)(
    "keeps the handoff prompt as a draft after a %s failure",
    async (failure) => {
      const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
      try {
        const createdSession: Session = {
          id: "conv_handoff_bg_fail",
          agentId: "ag_codex_native",
          agentName: "codex-native-ui",
          status: "idle",
          createdAt: 400,
          title: "Handoff: Fix auth flow",
          workspace: "/Users/a/repo",
          hostId: "host_1",
          items: [],
          pendingElicitations: [],
          permissionLevel: null,
          parentSessionId: null,
          subAgentName: null,
          kind: "default",
        };
        handoffSessionMock.mockResolvedValue({
          session: createdSession,
          handoffPrompt: "Recap prompt",
          truncated: false,
          omittedItems: 0,
          sourceItemCount: 2,
          mode: "status",
        });
        if (failure === "launch") launchRunnerMock.mockRejectedValue(new Error("Runner crashed"));
        else if (failure === "send") postEventMock.mockRejectedValue(new Error("Prompt rejected"));
        else
          postEventMock.mockResolvedValue({
            queued: failure === "rejected",
            [failure]: true,
            reason: "Prompt rejected",
          });

        renderDialog({
          sourceWorkspace: "/Users/a/repo",
          sourceHostId: "host_1",
        });

        fireEvent.click(screen.getByTestId("handoff-session-submit"));

        await waitFor(() => expect(navigateMock).toHaveBeenCalledWith("/c/conv_handoff_bg_fail"));
        expect(postEventMock).toHaveBeenCalledTimes(failure === "launch" ? 0 : 1);
        expect(getSessionDraft(createdSession.id)?.text).toBe("Recap prompt");
        expect(toast.error).toHaveBeenCalledWith(expect.stringContaining("draft"), {
          description: failure === "launch" ? "Runner crashed" : "Prompt rejected",
        });
      } finally {
        warnSpy.mockRestore();
      }
    },
  );
});
