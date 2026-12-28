import type { HarnessId } from "./harnessUsageApi";
import { cancelSessionTimer, setSessionTimer, type SessionTimer } from "./sessionTimersApi";

export const QUOTA_AUTO_CONTINUE_STORAGE_KEY = "omnigent.quotaAutoContinue.v1";
export const MAX_AUTO_CONTINUE_WINDOW_MS = 24 * 60 * 60 * 1000;
export const DEFAULT_AUTO_CONTINUE_DELAY_MS = 60 * 60 * 1000;
export const QUOTA_AUTO_CONTINUE_ORIGIN = "quota_auto_continue";
export const DEFAULT_AUTO_CONTINUE_PROMPT =
  "Quota reset window reached — continue the previous task.";

const VALID_HARNESSES = new Set<HarnessId>(["codex", "claude", "antigravity", "pi"]);

export interface QuotaAutoContinueEntry {
  harness: HarnessId;
  resumeAtMs: number;
  prompt: string;
  sessionId?: string;
  timerId?: string;
  createdAtMs: number;
}

export type QuotaAutoContinueMap = Partial<Record<HarnessId, QuotaAutoContinueEntry>>;

function getStorage(): Storage | null {
  try {
    if (typeof window === "undefined" || !window.localStorage) return null;
    return window.localStorage;
  } catch {
    return null;
  }
}

function isHarnessId(value: unknown): value is HarnessId {
  return typeof value === "string" && VALID_HARNESSES.has(value as HarnessId);
}

export function clampResumeAtMs(resumeAtMs: number, nowMs = Date.now()): number {
  if (!Number.isFinite(resumeAtMs)) {
    return nowMs + DEFAULT_AUTO_CONTINUE_DELAY_MS;
  }
  const maxAt = nowMs + MAX_AUTO_CONTINUE_WINDOW_MS;
  return Math.min(Math.max(resumeAtMs, nowMs), maxAt);
}

export function computeDefaultResumeAtMs(resetsAtSec: number | null, nowMs = Date.now()): number {
  if (resetsAtSec == null || !Number.isFinite(resetsAtSec)) {
    return nowMs + DEFAULT_AUTO_CONTINUE_DELAY_MS;
  }
  const targetMs = resetsAtSec * 1000;
  if (targetMs <= nowMs) {
    return nowMs + DEFAULT_AUTO_CONTINUE_DELAY_MS;
  }
  return Math.min(targetMs, nowMs + MAX_AUTO_CONTINUE_WINDOW_MS);
}

export function loadAutoContinueSchedules(): QuotaAutoContinueMap {
  const storage = getStorage();
  if (!storage) return {};
  try {
    const raw = storage.getItem(QUOTA_AUTO_CONTINUE_STORAGE_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    const result: QuotaAutoContinueMap = {};
    for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (!isHarnessId(key) || !value || typeof value !== "object") continue;
      const candidate = value as Record<string, unknown>;
      if (
        !isHarnessId(candidate.harness) ||
        typeof candidate.resumeAtMs !== "number" ||
        !Number.isFinite(candidate.resumeAtMs) ||
        typeof candidate.prompt !== "string" ||
        typeof candidate.createdAtMs !== "number" ||
        !Number.isFinite(candidate.createdAtMs)
      ) {
        continue;
      }
      const entry: QuotaAutoContinueEntry = {
        harness: candidate.harness,
        resumeAtMs: candidate.resumeAtMs,
        prompt: candidate.prompt,
        createdAtMs: candidate.createdAtMs,
      };
      if (typeof candidate.sessionId === "string" && candidate.sessionId.trim()) {
        entry.sessionId = candidate.sessionId.trim();
      }
      if (typeof candidate.timerId === "string" && candidate.timerId.trim()) {
        entry.timerId = candidate.timerId.trim();
      }
      result[key] = entry;
    }
    return result;
  } catch {
    return {};
  }
}

function saveAutoContinueSchedules(map: QuotaAutoContinueMap): void {
  const storage = getStorage();
  if (!storage) return;
  try {
    if (Object.keys(map).length === 0) {
      storage.removeItem(QUOTA_AUTO_CONTINUE_STORAGE_KEY);
    } else {
      storage.setItem(QUOTA_AUTO_CONTINUE_STORAGE_KEY, JSON.stringify(map));
    }
  } catch {
    // Ignore storage quota or private-mode errors so UI stays responsive.
  }
}

export function scheduleAutoContinue(
  input: Omit<QuotaAutoContinueEntry, "createdAtMs"> & { createdAtMs?: number },
  nowMs = Date.now(),
): QuotaAutoContinueEntry {
  const createdAtMs =
    input.createdAtMs != null && Number.isFinite(input.createdAtMs) ? input.createdAtMs : nowMs;
  const resumeAtMs = clampResumeAtMs(input.resumeAtMs, createdAtMs);
  const entry: QuotaAutoContinueEntry = {
    harness: input.harness,
    resumeAtMs,
    prompt: input.prompt,
    createdAtMs,
  };
  const trimmedSessionId = input.sessionId?.trim();
  if (trimmedSessionId) {
    entry.sessionId = trimmedSessionId;
  }
  const trimmedTimerId = input.timerId?.trim();
  if (trimmedTimerId) {
    entry.timerId = trimmedTimerId;
  }
  const current = loadAutoContinueSchedules();
  current[entry.harness] = entry;
  saveAutoContinueSchedules(current);
  return entry;
}

export function cancelAutoContinue(harness: HarnessId): QuotaAutoContinueMap {
  const current = loadAutoContinueSchedules();
  const next: QuotaAutoContinueMap = {};
  for (const [key, value] of Object.entries(current) as [
    HarnessId,
    QuotaAutoContinueEntry | undefined,
  ][]) {
    if (key !== harness && value !== undefined) {
      next[key] = value;
    }
  }
  saveAutoContinueSchedules(next);
  return next;
}

export const WINDOW_ELAPSED_LABEL = "Window elapsed — refresh to check quota";

export function formatCountdown(resumeAtMs: number, nowMs = Date.now()): string {
  const deltaMs = resumeAtMs - nowMs;
  if (!Number.isFinite(deltaMs) || deltaMs <= 0) return WINDOW_ELAPSED_LABEL;
  const totalMinutes = Math.ceil(deltaMs / 60_000);
  if (totalMinutes < 60) return `Resumes in ${totalMinutes}m`;
  const hours = Math.floor(totalMinutes / 60);
  const mins = totalMinutes % 60;
  return mins > 0 ? `Resumes in ${hours}h ${mins}m` : `Resumes in ${hours}h`;
}

export async function tryCreateSessionTimer(
  sessionId: string | undefined,
  resumeAtMs: number,
  prompt: string,
  nowMs = Date.now(),
): Promise<SessionTimer | null> {
  const trimmedId = sessionId?.trim();
  if (!trimmedId) return null;
  const clampedResumeAtMs = clampResumeAtMs(resumeAtMs, nowMs);
  const seconds = Math.max(1, Math.ceil((clampedResumeAtMs - nowMs) / 1000));
  try {
    return await setSessionTimer(trimmedId, {
      seconds,
      repeat: false,
      note: prompt,
      origin: QUOTA_AUTO_CONTINUE_ORIGIN,
    });
  } catch {
    return null;
  }
}

export async function tryCancelSessionTimer(
  sessionId: string | undefined,
  timerId: string | undefined,
): Promise<boolean> {
  const trimmedSessionId = sessionId?.trim();
  const trimmedTimerId = timerId?.trim();
  if (!trimmedSessionId || !trimmedTimerId) return false;
  try {
    return await cancelSessionTimer(trimmedSessionId, trimmedTimerId);
  } catch {
    return false;
  }
}
