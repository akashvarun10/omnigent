import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import { readProjectExecutionPreferences } from "@/lib/projectExecutionPreferences";
import { sessionExecutionInfo } from "./projectKanban";
import { ProjectExecutionOffloadSection } from "./ProjectExecutionOffloadSection";

beforeEach(() => {
  window.localStorage.clear();
});

afterEach(() => {
  cleanup();
});

describe("ProjectExecutionOffloadSection", () => {
  it("defaults to Auto (CPU-aware) with Codex and Antigravity enabled and Claude Code locked", () => {
    render(<ProjectExecutionOffloadSection projectKey="proj-1" />);

    expect(screen.getByTestId("execution-mode-auto")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("execution-cpu-threshold-panel")).toBeInTheDocument();
    expect(screen.getByTestId("remote-backend-codex")).toBeChecked();
    expect(screen.getByTestId("remote-backend-antigravity")).toBeChecked();

    const claudeLocked = screen.getByTestId("remote-backend-claude-locked");
    expect(claudeLocked).toHaveTextContent("Local / API only (ToS compliant)");
    const claudeCheckbox = screen.getByLabelText(
      "Anthropic Claude Code remote offload unavailable",
    );
    expect(claudeCheckbox).toBeDisabled();
    expect(claudeCheckbox).not.toBeChecked();
  });

  it("persists execution mode and harness toggles per project", () => {
    render(<ProjectExecutionOffloadSection projectKey="proj-2" />);

    fireEvent.click(screen.getByTestId("execution-mode-remote"));
    expect(screen.queryByTestId("execution-cpu-threshold-panel")).toBeNull();

    fireEvent.click(screen.getByTestId("remote-backend-antigravity"));

    const saved = readProjectExecutionPreferences("proj-2");
    expect(saved.mode).toBe("remote");
    expect(saved.codexRemoteEnabled).toBe(true);
    expect(saved.antigravityRemoteEnabled).toBe(false);
  });
});

describe("sessionExecutionInfo", () => {
  it("formats CPU-offloaded, worker-offloaded, remote, and local labels", () => {
    expect(
      sessionExecutionInfo({
        id: "c1",
        labels: { "omnigent.execution": "remote", "omnigent.offload_reason": "cpu_91%" },
      } as unknown as Conversation),
    ).toEqual({
      target: "remote",
      offloadReason: "cpu_91%",
      label: "Remote · Offloaded (CPU 91%)",
    });

    expect(
      sessionExecutionInfo({
        id: "c2",
        labels: { "omnigent.execution": "remote", "omnigent.offload_reason": "workers_3" },
      } as unknown as Conversation),
    ).toEqual({
      target: "remote",
      offloadReason: "workers_3",
      label: "Remote · Offloaded (3 local workers)",
    });

    expect(
      sessionExecutionInfo({
        id: "c3",
        labels: { "omnigent.execution": "remote" },
      } as unknown as Conversation),
    ).toEqual({
      target: "remote",
      offloadReason: null,
      label: "Remote",
    });

    expect(
      sessionExecutionInfo({
        id: "c4",
        labels: { "omnigent.execution": "local" },
      } as unknown as Conversation),
    ).toEqual({
      target: "local",
      offloadReason: null,
      label: "Local",
    });
  });
});
