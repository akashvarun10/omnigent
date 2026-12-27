import { settingsEntry } from "./types";

export const USAGE_LIMITS_ENTRY = settingsEntry({
  id: "harness-usage",
  section: "usage",
  label: "Usage & limits",
  description:
    "Live session concurrency, 5-hour rolling windows, and 7-day rate limits across Codex, Claude Code, Antigravity, and Pi.",
  keywords: [
    "usage",
    "rate limit",
    "rate limits",
    "quota",
    "5 hour",
    "5-hour",
    "weekly",
    "7-day",
    "concurrency",
    "codex",
    "claude",
    "antigravity",
    "pi",
  ],
  parts: {
    refresh: "Refresh",
    retry: "Retry",
  },
  nameAlternatives: {
    refresh: { refreshing: "Refreshing…" },
  },
  presence: {
    retry: { states: ["load failed"] },
  },
});

export const USAGE_SETTINGS = [USAGE_LIMITS_ENTRY] as const;
