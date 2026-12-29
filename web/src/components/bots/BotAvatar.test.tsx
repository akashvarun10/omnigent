import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { BOT_AVATAR_PRESETS, BotAvatar, resolveBotAvatar } from "./BotAvatar";

afterEach(() => {
  cleanup();
});

describe("BotAvatar", () => {
  it("resolves known presets and unknown seeds synchronously without crypto.subtle", () => {
    const subtleSpy = vi.spyOn(globalThis.crypto, "subtle", "get");
    const orbit = resolveBotAvatar("orbit");
    expect(orbit).toBe(BOT_AVATAR_PRESETS.find((p) => p.id === "orbit")!.avatar);

    const fallbackA = resolveBotAvatar("bolt");
    const fallbackB = resolveBotAvatar("bolt");
    expect(fallbackA.seed).toBe(fallbackB.seed);
    expect(BOT_AVATAR_PRESETS.some((p) => p.avatar.seed === fallbackA.seed)).toBe(true);
    expect(subtleSpy).not.toHaveBeenCalled();
    subtleSpy.mockRestore();
  });

  it("renders accessible status label and toggles status indicator attributes", () => {
    const { container, rerender } = render(
      <BotAvatar seed="otto" name="Jarvis" status="idle" size={20} showHarnessBadge={false} />,
    );
    const root = container.querySelector('[data-slot="bot-avatar"]');
    expect(root).toHaveAttribute("data-bot-status", "idle");
    expect(screen.getByLabelText("Jarvis (Idle)")).toBeInTheDocument();
    expect(container.querySelector('[data-slot="bot-avatar-status-dot"]')).toBeInTheDocument();

    rerender(
      <BotAvatar seed="otto" name="Jarvis" status="working" harness="claude-native" size={32} />,
    );
    expect(container.querySelector('[data-slot="bot-avatar"]')).toHaveAttribute(
      "data-bot-status",
      "working",
    );
    expect(screen.getByLabelText("Jarvis (Working)")).toBeInTheDocument();
    expect(container.querySelector('[data-slot="bot-avatar-harness"]')).toBeInTheDocument();
  });
});
