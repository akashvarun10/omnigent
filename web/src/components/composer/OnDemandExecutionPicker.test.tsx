import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  buildOnDemandExecutionLabels,
  DEFAULT_ON_DEMAND_EXECUTION_MODE,
  EXECUTION_LABEL_KEY,
  getOnDemandExecutionEligibility,
  OFFLOAD_REASON_LABEL_KEY,
  readOnDemandExecutionMode,
  USER_CLOUD_OFFLOAD_REASON,
  writeOnDemandExecutionMode,
} from "@/lib/onDemandExecution";
import { OnDemandExecutionPicker } from "./OnDemandExecutionPicker";

beforeEach(() => {
  window.localStorage.clear();
});

afterEach(() => {
  cleanup();
});

describe("onDemandExecution helpers", () => {
  it("marks Codex and Antigravity variants as cloud-eligible and Claude/Pi as ineligible", () => {
    for (const input of [
      { harness: "codex" },
      { harness: "codex-native" },
      { agentName: "codex-native-ui" },
      "openai-codex",
    ]) {
      const result = getOnDemandExecutionEligibility(input);
      expect(result.eligible).toBe(true);
      expect(result.provider).toBe("codex");
      expect(result.cloudLabel).toBe("Codex Cloud");
    }

    for (const input of [
      { harness: "antigravity" },
      { harness: "antigravity-native" },
      { agentName: "antigravity-native-ui" },
      { harness: "agy-native" },
      "agy",
    ]) {
      const result = getOnDemandExecutionEligibility(input);
      expect(result.eligible).toBe(true);
      expect(result.provider).toBe("antigravity");
      expect(result.cloudLabel).toBe("AGY Cloud");
    }

    for (const input of [
      { harness: "claude-native" },
      { agentName: "claude-native-ui" },
      { harness: "claude-sdk" },
      { harness: "pi-native" },
      { agentName: "pi-native-ui" },
      { harness: "auto-native-harness" },
      null,
    ]) {
      const result = getOnDemandExecutionEligibility(input);
      expect(result.eligible).toBe(false);
      expect(result.provider).toBeNull();
      expect(result.cloudLabel).toBeNull();
    }
  });

  it("persists and restores the selected on-demand mode", () => {
    expect(readOnDemandExecutionMode()).toBe(DEFAULT_ON_DEMAND_EXECUTION_MODE);
    writeOnDemandExecutionMode("cloud");
    expect(readOnDemandExecutionMode()).toBe("cloud");
    writeOnDemandExecutionMode("local");
    expect(readOnDemandExecutionMode()).toBe("local");
    writeOnDemandExecutionMode("auto");
    expect(readOnDemandExecutionMode()).toBe("auto");
  });

  it("builds session labels for cloud/local only when eligible", () => {
    const codex = getOnDemandExecutionEligibility({ harness: "codex-native" });
    const claude = getOnDemandExecutionEligibility({ harness: "claude-native" });

    expect(buildOnDemandExecutionLabels("cloud", codex)).toEqual({
      [EXECUTION_LABEL_KEY]: "remote",
      [OFFLOAD_REASON_LABEL_KEY]: USER_CLOUD_OFFLOAD_REASON,
    });
    expect(buildOnDemandExecutionLabels("local", codex)).toEqual({
      [EXECUTION_LABEL_KEY]: "local",
    });
    expect(buildOnDemandExecutionLabels("auto", codex)).toEqual({});
    expect(buildOnDemandExecutionLabels("cloud", claude)).toEqual({});
    expect(buildOnDemandExecutionLabels("local", claude)).toEqual({});
  });
});

describe("OnDemandExecutionPicker", () => {
  it("renders Codex Cloud option and switches between Local, Auto (CPU), and Codex Cloud", () => {
    const onChange = vi.fn();
    const eligibility = getOnDemandExecutionEligibility({ harness: "codex-native" });

    render(
      <OnDemandExecutionPicker
        value="auto"
        onChange={onChange}
        eligibility={eligibility}
        testIdPrefix="test"
      />,
    );

    const trigger = screen.getByTestId("test-execution-trigger");
    expect(trigger).toHaveTextContent("Auto (CPU)");
    expect(trigger).toHaveAttribute("data-execution-mode", "auto");
    expect(trigger).toHaveAttribute("data-execution-provider", "codex");

    fireEvent.click(trigger);

    const menu = screen.getByTestId("test-execution-menu");
    expect(menu).toBeVisible();
    expect(screen.getByTestId("test-execution-option-local")).toHaveTextContent("Local");
    expect(screen.getByTestId("test-execution-option-auto")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.getByTestId("test-execution-option-cloud")).toHaveTextContent("Codex Cloud");

    fireEvent.click(screen.getByTestId("test-execution-option-cloud"));
    expect(onChange).toHaveBeenCalledWith("cloud");
    expect(screen.queryByTestId("test-execution-menu")).toBeNull();
  });

  it("renders AGY Cloud with brand-accent cloud icon when Antigravity cloud mode is active", () => {
    const eligibility = getOnDemandExecutionEligibility({ agentName: "antigravity-native-ui" });

    render(
      <OnDemandExecutionPicker
        value="cloud"
        onChange={vi.fn()}
        eligibility={eligibility}
        testIdPrefix="test"
      />,
    );

    const trigger = screen.getByTestId("test-execution-trigger");
    expect(trigger).toHaveTextContent("AGY Cloud");
    expect(trigger).toHaveAttribute("data-execution-mode", "cloud");
    expect(trigger).toHaveAttribute("data-execution-provider", "antigravity");
    expect(trigger.querySelector("svg")).toHaveClass("text-brand-accent");

    fireEvent.click(trigger);
    expect(screen.getByTestId("test-execution-option-cloud")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.getByTestId("test-execution-option-cloud")).toHaveTextContent("AGY Cloud");
  });

  it("allows switching back to Local from the popover", () => {
    const onChange = vi.fn();
    const eligibility = getOnDemandExecutionEligibility({ harness: "antigravity-native" });

    render(
      <OnDemandExecutionPicker
        value="cloud"
        onChange={onChange}
        eligibility={eligibility}
        testIdPrefix="test"
      />,
    );

    fireEvent.click(screen.getByTestId("test-execution-trigger"));
    fireEvent.click(screen.getByTestId("test-execution-option-local"));
    expect(onChange).toHaveBeenCalledWith("local");
  });

  it("shows muted Local indicator with tooltip when Claude Code or Pi is selected", async () => {
    const claudeEligibility = getOnDemandExecutionEligibility({ harness: "claude-native" });
    const { rerender } = render(
      <OnDemandExecutionPicker
        value="cloud"
        onChange={vi.fn()}
        eligibility={claudeEligibility}
        testIdPrefix="test"
      />,
    );

    expect(screen.queryByTestId("test-execution-trigger")).toBeNull();
    const indicator = screen.getByTestId("test-execution-local-indicator");
    expect(indicator).toHaveTextContent("Local");
    expect(indicator).toHaveAttribute("aria-label", "Execution: Local");

    fireEvent.focus(indicator);
    expect(await screen.findByTestId("test-execution-ineligible-tooltip")).toHaveTextContent(
      /Codex.*Antigravity/i,
    );

    const piEligibility = getOnDemandExecutionEligibility({ harness: "pi-native" });
    rerender(
      <OnDemandExecutionPicker
        value="auto"
        onChange={vi.fn()}
        eligibility={piEligibility}
        testIdPrefix="test"
      />,
    );
    expect(screen.queryByTestId("test-execution-trigger")).toBeNull();
    expect(screen.getByTestId("test-execution-local-indicator")).toHaveTextContent("Local");
  });

  it("disables the trigger when disabled is true", () => {
    const eligibility = getOnDemandExecutionEligibility({ harness: "codex-native" });
    render(
      <OnDemandExecutionPicker
        value="auto"
        onChange={vi.fn()}
        eligibility={eligibility}
        disabled
        testIdPrefix="test"
      />,
    );

    expect(screen.getByTestId("test-execution-trigger")).toBeDisabled();
  });
});
