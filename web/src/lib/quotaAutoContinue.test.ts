import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cancelAutoContinue,
  clampResumeAtMs,
  computeDefaultResumeAtMs,
  DEFAULT_AUTO_CONTINUE_DELAY_MS,
  formatCountdown,
  loadAutoContinueSchedules,
  MAX_AUTO_CONTINUE_WINDOW_MS,
  QUOTA_AUTO_CONTINUE_ORIGIN,
  QUOTA_AUTO_CONTINUE_STORAGE_KEY,
  scheduleAutoContinue,
  tryCancelSessionTimer,
  tryCreateSessionTimer,
  WINDOW_ELAPSED_LABEL,
} from "./quotaAutoContinue";

const mockSetSessionTimer = vi.fn();
const mockCancelSessionTimer = vi.fn();

vi.mock("./sessionTimersApi", () => ({
  setSessionTimer: (...args: unknown[]) => mockSetSessionTimer(...args),
  cancelSessionTimer: (...args: unknown[]) => mockCancelSessionTimer(...args),
}));

beforeEach(() => {
  window.localStorage.clear();
  mockSetSessionTimer.mockReset();
  mockCancelSessionTimer.mockReset();
});

afterEach(() => {
  window.localStorage.clear();
});

describe("quotaAutoContinue", () => {
  const NOW = 1_780_000_000_000;

  it("enforces the 24h cap in clampResumeAtMs and computeDefaultResumeAtMs", () => {
    expect(MAX_AUTO_CONTINUE_WINDOW_MS).toBe(24 * 60 * 60 * 1000);

    expect(clampResumeAtMs(NOW + 48 * 60 * 60 * 1000, NOW)).toBe(NOW + MAX_AUTO_CONTINUE_WINDOW_MS);
    expect(clampResumeAtMs(NOW - 10_000, NOW)).toBe(NOW);
    expect(clampResumeAtMs(NOW + 2 * 60 * 60 * 1000, NOW)).toBe(NOW + 2 * 60 * 60 * 1000);

    // Absent / past reset falls back to +1h
    expect(computeDefaultResumeAtMs(null, NOW)).toBe(NOW + DEFAULT_AUTO_CONTINUE_DELAY_MS);
    expect(computeDefaultResumeAtMs(NOW / 1000 - 60, NOW)).toBe(
      NOW + DEFAULT_AUTO_CONTINUE_DELAY_MS,
    );
    // Future reset > 24h clamped to 24h
    expect(computeDefaultResumeAtMs(NOW / 1000 + 30 * 3600, NOW)).toBe(
      NOW + MAX_AUTO_CONTINUE_WINDOW_MS,
    );
    // Future reset within 24h preserved
    expect(computeDefaultResumeAtMs(NOW / 1000 + 3600 * 3, NOW)).toBe(NOW + 3 * 3600 * 1000);
  });

  it("schedules, loads, and cancels per-harness entries in localStorage", () => {
    expect(loadAutoContinueSchedules()).toEqual({});

    const saved = scheduleAutoContinue(
      {
        harness: "codex",
        resumeAtMs: NOW + 40 * 60 * 60 * 1000, // exceeds 24h -> clamped
        prompt: "Continue codex work",
        sessionId: "sess-123",
        timerId: "timer-abc",
      },
      NOW,
    );

    expect(saved).toEqual({
      harness: "codex",
      resumeAtMs: NOW + MAX_AUTO_CONTINUE_WINDOW_MS,
      prompt: "Continue codex work",
      sessionId: "sess-123",
      timerId: "timer-abc",
      createdAtMs: NOW,
    });

    const loaded = loadAutoContinueSchedules();
    expect(loaded.codex).toEqual(saved);

    scheduleAutoContinue(
      {
        harness: "claude",
        resumeAtMs: NOW + 2 * 60 * 60 * 1000,
        prompt: "Continue claude work",
      },
      NOW,
    );
    expect(Object.keys(loadAutoContinueSchedules()).sort()).toEqual(["claude", "codex"]);

    const afterCancel = cancelAutoContinue("codex");
    expect(afterCancel.codex).toBeUndefined();
    expect(afterCancel.claude?.harness).toBe("claude");

    cancelAutoContinue("claude");
    expect(window.localStorage.getItem(QUOTA_AUTO_CONTINUE_STORAGE_KEY)).toBeNull();
  });

  it("returns empty map when localStorage contains malformed data", () => {
    window.localStorage.setItem(QUOTA_AUTO_CONTINUE_STORAGE_KEY, "{not-json");
    expect(loadAutoContinueSchedules()).toEqual({});

    window.localStorage.setItem(
      QUOTA_AUTO_CONTINUE_STORAGE_KEY,
      JSON.stringify({ codex: { harness: "codex", resumeAtMs: "bad" }, unknown: {} }),
    );
    expect(loadAutoContinueSchedules()).toEqual({});
  });

  it("formats countdown strings cleanly", () => {
    expect(formatCountdown(NOW - 1000, NOW)).toBe(WINDOW_ELAPSED_LABEL);
    expect(formatCountdown(NOW, NOW)).toBe(WINDOW_ELAPSED_LABEL);
    expect(formatCountdown(NOW + 45_000, NOW)).toBe("Resumes in 1m");
    expect(formatCountdown(NOW + 14 * 60_000, NOW)).toBe("Resumes in 14m");
    expect(formatCountdown(NOW + 2 * 60 * 60_000, NOW)).toBe("Resumes in 2h");
    expect(formatCountdown(NOW + (2 * 60 + 14) * 60_000, NOW)).toBe("Resumes in 2h 14m");
  });

  it("creates a server session timer when sessionId is supplied and gracefully handles errors", async () => {
    expect(await tryCreateSessionTimer(undefined, NOW + 60_000, "go", NOW)).toBeNull();
    expect(await tryCreateSessionTimer("   ", NOW + 60_000, "go", NOW)).toBeNull();
    expect(mockSetSessionTimer).not.toHaveBeenCalled();

    const timer = {
      timerId: "t-1",
      fireAt: "2026-12-28T19:00:00Z",
      intervalSeconds: null,
      replacedTimerId: null,
    };
    mockSetSessionTimer.mockResolvedValueOnce(timer);

    const created = await tryCreateSessionTimer("sess-42", NOW + 3600_000, "Resume", NOW);
    expect(created).toEqual(timer);
    expect(mockSetSessionTimer).toHaveBeenCalledWith("sess-42", {
      seconds: 3600,
      repeat: false,
      note: "Resume",
      origin: QUOTA_AUTO_CONTINUE_ORIGIN,
    });

    mockSetSessionTimer.mockRejectedValueOnce(new Error("Offline"));
    expect(await tryCreateSessionTimer("sess-42", NOW + 3600_000, "Resume", NOW)).toBeNull();
  });

  it("cancels a server session timer when sessionId and timerId are supplied and gracefully handles errors", async () => {
    expect(await tryCancelSessionTimer(undefined, "t-1")).toBe(false);
    expect(await tryCancelSessionTimer("sess-42", "   ")).toBe(false);
    expect(mockCancelSessionTimer).not.toHaveBeenCalled();

    mockCancelSessionTimer.mockResolvedValueOnce(true);
    expect(await tryCancelSessionTimer("sess-42", "t-1")).toBe(true);
    expect(mockCancelSessionTimer).toHaveBeenCalledWith("sess-42", "t-1");

    mockCancelSessionTimer.mockRejectedValueOnce(new Error("Offline"));
    expect(await tryCancelSessionTimer("sess-42", "t-1")).toBe(false);
  });
});
