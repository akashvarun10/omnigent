import {
  nativeCodingAgentForAgentName,
  nativeCodingAgentForHarness,
} from "@/lib/nativeCodingAgents";

export const EXECUTION_LABEL_KEY = "omnigent.execution";
export const OFFLOAD_REASON_LABEL_KEY = "omnigent.offload_reason";
export const USER_CLOUD_OFFLOAD_REASON = "user_cloud";
export const ON_DEMAND_EXECUTION_STORAGE_KEY = "omnigent:on-demand-execution";

export type OnDemandExecutionMode = "local" | "auto" | "cloud";

export const DEFAULT_ON_DEMAND_EXECUTION_MODE: OnDemandExecutionMode = "auto";

export type SubscriptionCloudProvider = "codex" | "antigravity";

export interface OnDemandAgentInput {
  harness?: string | null;
  agentName?: string | null;
}

export interface OnDemandExecutionEligibility {
  eligible: boolean;
  provider: SubscriptionCloudProvider | null;
  providerName: string | null;
  cloudLabel: string | null;
  cloudDescription: string | null;
  ineligibleReason: string;
}

const INELIGIBLE_REASON =
  "Subscription cloud offload is available for OpenAI Codex (Codex Cloud) and Google Antigravity (Remote Agents). Claude Code & Pi run locally or via your API key.";

const CLOUD_PROVIDER_META: Record<
  SubscriptionCloudProvider,
  {
    providerName: string;
    cloudLabel: string;
    cloudDescription: string;
  }
> = {
  codex: {
    providerName: "OpenAI Codex",
    cloudLabel: "Codex Cloud",
    cloudDescription:
      "Run in an isolated OpenAI-managed Codex Cloud sandbox using your ChatGPT subscription (continues when your computer sleeps).",
  },
  antigravity: {
    providerName: "Google Antigravity",
    cloudLabel: "AGY Cloud",
    cloudDescription:
      "Run in a Google-managed Antigravity Remote Agents cloud devbox included with your Google Antigravity plan.",
  },
};

function matchProviderToken(raw: string | null | undefined): SubscriptionCloudProvider | null {
  if (!raw) return null;
  const cleaned = raw.trim().toLowerCase().replace(/_/g, "-");
  if (!cleaned || cleaned === "auto" || cleaned === "auto-native-harness") {
    return null;
  }
  const nativeByHarness = nativeCodingAgentForHarness(cleaned);
  if (nativeByHarness) {
    if (nativeByHarness.key === "codex" || nativeByHarness.key === "antigravity") {
      return nativeByHarness.key;
    }
    return null;
  }
  const nativeByName = nativeCodingAgentForAgentName(cleaned);
  if (nativeByName) {
    if (nativeByName.key === "codex" || nativeByName.key === "antigravity") {
      return nativeByName.key;
    }
    return null;
  }
  if (
    cleaned === "codex" ||
    cleaned === "openai-codex" ||
    cleaned === "native-codex" ||
    cleaned.startsWith("codex-")
  ) {
    return "codex";
  }
  if (
    cleaned === "antigravity" ||
    cleaned === "agy" ||
    cleaned === "google-antigravity" ||
    cleaned.startsWith("antigravity-") ||
    cleaned.startsWith("agy-")
  ) {
    return "antigravity";
  }
  return null;
}

/**
 * Resolve whether a selected agent/harness can use subscription-backed cloud
 * sandboxes (`codex` -> Codex Cloud, `antigravity` -> AGY Remote Agents).
 * Claude Code, Pi, and other harnesses always return `null` (ToS-compliant local/API only).
 */
export function resolveSubscriptionCloudProvider(
  input: string | OnDemandAgentInput | null | undefined,
): SubscriptionCloudProvider | null {
  if (input == null) return null;
  if (typeof input === "string") {
    return matchProviderToken(input);
  }
  if (input.harness) {
    return matchProviderToken(input.harness);
  }
  return matchProviderToken(input.agentName);
}

/**
 * Determine on-demand cloud/sandbox eligibility and provider metadata for the
 * currently selected agent/harness.
 */
export function getOnDemandExecutionEligibility(
  input: string | OnDemandAgentInput | null | undefined,
): OnDemandExecutionEligibility {
  const provider = resolveSubscriptionCloudProvider(input);
  if (!provider) {
    return {
      eligible: false,
      provider: null,
      providerName: null,
      cloudLabel: null,
      cloudDescription: null,
      ineligibleReason: INELIGIBLE_REASON,
    };
  }
  const meta = CLOUD_PROVIDER_META[provider];
  return {
    eligible: true,
    provider,
    providerName: meta.providerName,
    cloudLabel: meta.cloudLabel,
    cloudDescription: meta.cloudDescription,
    ineligibleReason: INELIGIBLE_REASON,
  };
}

function storageKeyForScope(scopeKey?: string | null): string {
  const trimmed = scopeKey?.trim();
  return trimmed
    ? `${ON_DEMAND_EXECUTION_STORAGE_KEY}:${trimmed}`
    : ON_DEMAND_EXECUTION_STORAGE_KEY;
}

export function readOnDemandExecutionMode(scopeKey?: string | null): OnDemandExecutionMode {
  if (typeof window === "undefined") {
    return DEFAULT_ON_DEMAND_EXECUTION_MODE;
  }
  try {
    const raw = window.localStorage.getItem(storageKeyForScope(scopeKey));
    if (raw === "local" || raw === "auto" || raw === "cloud") {
      return raw;
    }
    return DEFAULT_ON_DEMAND_EXECUTION_MODE;
  } catch {
    return DEFAULT_ON_DEMAND_EXECUTION_MODE;
  }
}

export function writeOnDemandExecutionMode(
  mode: OnDemandExecutionMode,
  scopeKey?: string | null,
): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(storageKeyForScope(scopeKey), mode);
  } catch {
    // Local preference; ignore storage quota errors.
  }
}

/**
 * Build session label overrides for the chosen on-demand execution mode.
 * Returns `{}` for `auto` or ineligible harnesses so default behavior and
 * ToS-restricted local/API harnesses remain untouched.
 */
export function buildOnDemandExecutionLabels(
  mode: OnDemandExecutionMode,
  eligibility: Pick<OnDemandExecutionEligibility, "eligible">,
): Record<string, string> {
  if (!eligibility.eligible) {
    return {};
  }
  if (mode === "cloud") {
    return {
      [EXECUTION_LABEL_KEY]: "remote",
      [OFFLOAD_REASON_LABEL_KEY]: USER_CLOUD_OFFLOAD_REASON,
    };
  }
  if (mode === "local") {
    return {
      [EXECUTION_LABEL_KEY]: "local",
    };
  }
  return {};
}
