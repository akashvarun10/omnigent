// Per-project Execution Mode & CPU-aware Remote Offload preferences.
// Subscription-backed remote sandboxes are strictly scoped to ToS-compliant
// harnesses (OpenAI Codex via SIWC / Codex Cloud and Google Antigravity).

export type ProjectExecutionMode = "local" | "auto" | "remote";

export interface ProjectExecutionPreferences {
  mode: ProjectExecutionMode;
  cpuThresholdPercent: number;
  maxLocalWorkers: number;
  codexRemoteEnabled: boolean;
  antigravityRemoteEnabled: boolean;
}

export const DEFAULT_PROJECT_EXECUTION_PREFERENCES: ProjectExecutionPreferences = {
  mode: "auto",
  cpuThresholdPercent: 80,
  maxLocalWorkers: 3,
  codexRemoteEnabled: true,
  antigravityRemoteEnabled: true,
};

const STORAGE_PREFIX = "omnigent:project-execution:";

function clampInt(value: unknown, min: number, max: number, fallback: number): number {
  if (typeof value !== "number" || !Number.isFinite(value)) return fallback;
  return Math.min(max, Math.max(min, Math.round(value)));
}

export function readProjectExecutionPreferences(projectKey: string): ProjectExecutionPreferences {
  if (typeof window === "undefined" || !projectKey) {
    return DEFAULT_PROJECT_EXECUTION_PREFERENCES;
  }
  try {
    const raw = window.localStorage.getItem(`${STORAGE_PREFIX}${projectKey}`);
    if (!raw) return DEFAULT_PROJECT_EXECUTION_PREFERENCES;
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== "object" || parsed === null) {
      return DEFAULT_PROJECT_EXECUTION_PREFERENCES;
    }
    const stored = parsed as Partial<Record<keyof ProjectExecutionPreferences, unknown>>;
    const mode: ProjectExecutionMode =
      stored.mode === "local" || stored.mode === "auto" || stored.mode === "remote"
        ? stored.mode
        : DEFAULT_PROJECT_EXECUTION_PREFERENCES.mode;
    return {
      mode,
      cpuThresholdPercent: clampInt(
        stored.cpuThresholdPercent,
        30,
        98,
        DEFAULT_PROJECT_EXECUTION_PREFERENCES.cpuThresholdPercent,
      ),
      maxLocalWorkers: clampInt(
        stored.maxLocalWorkers,
        1,
        16,
        DEFAULT_PROJECT_EXECUTION_PREFERENCES.maxLocalWorkers,
      ),
      codexRemoteEnabled:
        typeof stored.codexRemoteEnabled === "boolean"
          ? stored.codexRemoteEnabled
          : DEFAULT_PROJECT_EXECUTION_PREFERENCES.codexRemoteEnabled,
      antigravityRemoteEnabled:
        typeof stored.antigravityRemoteEnabled === "boolean"
          ? stored.antigravityRemoteEnabled
          : DEFAULT_PROJECT_EXECUTION_PREFERENCES.antigravityRemoteEnabled,
    };
  } catch {
    return DEFAULT_PROJECT_EXECUTION_PREFERENCES;
  }
}

export function writeProjectExecutionPreferences(
  projectKey: string,
  value: ProjectExecutionPreferences,
): void {
  if (typeof window === "undefined" || !projectKey) return;
  try {
    window.localStorage.setItem(`${STORAGE_PREFIX}${projectKey}`, JSON.stringify(value));
  } catch {
    // Local preference; ignore storage quota errors.
  }
}
