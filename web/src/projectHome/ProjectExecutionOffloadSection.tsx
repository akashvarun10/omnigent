import AntigravityColor from "@lobehub/icons/es/Antigravity/components/Color";
import { CloudIcon, CpuIcon, LaptopIcon } from "lucide-react";
import { useEffect, useId, useState } from "react";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import {
  readProjectExecutionPreferences,
  writeProjectExecutionPreferences,
  type ProjectExecutionMode,
  type ProjectExecutionPreferences,
} from "@/lib/projectExecutionPreferences";
import { cn } from "@/lib/utils";

const EXECUTION_MODES: readonly {
  value: ProjectExecutionMode;
  label: string;
  icon: typeof LaptopIcon;
}[] = [
  { value: "local", label: "Local", icon: LaptopIcon },
  { value: "auto", label: "Auto (CPU-aware)", icon: CpuIcon },
  { value: "remote", label: "Remote", icon: CloudIcon },
];

export function ProjectExecutionOffloadSection({
  projectKey,
  disabled = false,
}: {
  projectKey: string;
  disabled?: boolean;
}) {
  const [prefs, setPrefs] = useState<ProjectExecutionPreferences>(() =>
    readProjectExecutionPreferences(projectKey),
  );
  const sliderId = useId();
  const workersId = useId();

  useEffect(() => {
    setPrefs(readProjectExecutionPreferences(projectKey));
  }, [projectKey]);

  const update = (patch: Partial<ProjectExecutionPreferences>) => {
    setPrefs((prev) => {
      const next = { ...prev, ...patch };
      writeProjectExecutionPreferences(projectKey, next);
      return next;
    });
  };

  return (
    <div
      data-testid="project-execution-offload-section"
      className="flex flex-col gap-3 rounded-lg border border-border/80 bg-muted/20 p-3"
    >
      <div className="flex flex-col gap-0.5">
        <span className="text-xs font-medium text-foreground">Execution &amp; Remote Offload</span>
        <span className="text-xs text-muted-foreground">
          Route delegated Codex and Antigravity sessions to remote sandboxes when local host load is
          high.
        </span>
      </div>

      <div
        role="radiogroup"
        aria-label="Execution mode"
        className="grid grid-cols-3 gap-1 rounded-md border border-border/70 bg-background/80 p-1"
      >
        {EXECUTION_MODES.map(({ value, label, icon: Icon }) => {
          const selected = prefs.mode === value;
          return (
            <button
              key={value}
              type="button"
              role="radio"
              aria-checked={selected}
              disabled={disabled}
              data-testid={`execution-mode-${value}`}
              onClick={() => update({ mode: value })}
              className={cn(
                "flex items-center justify-center gap-1.5 rounded px-2 py-1.5 text-xs font-medium transition-colors disabled:opacity-50",
                selected
                  ? "bg-foreground text-background shadow-xs"
                  : "text-muted-foreground hover:bg-muted/70 hover:text-foreground",
              )}
            >
              <Icon aria-hidden className="size-3.5 shrink-0" />
              <span className="truncate">{label}</span>
            </button>
          );
        })}
      </div>

      {prefs.mode === "auto" && (
        <div
          data-testid="execution-cpu-threshold-panel"
          className="flex flex-col gap-2 rounded-md border border-border/70 bg-background/60 p-2.5"
        >
          <div className="flex items-center justify-between gap-2 text-xs">
            <label htmlFor={sliderId} className="font-medium text-foreground">
              Auto-offload CPU threshold
            </label>
            <span className="rounded bg-muted px-1.5 py-0.5 font-medium tabular-nums text-foreground">
              {prefs.cpuThresholdPercent}%
            </span>
          </div>
          <input
            id={sliderId}
            type="range"
            min={30}
            max={98}
            step={1}
            disabled={disabled}
            value={prefs.cpuThresholdPercent}
            onChange={(e) => update({ cpuThresholdPercent: Number(e.target.value) })}
            className="h-1.5 w-full cursor-pointer accent-foreground disabled:cursor-not-allowed"
          />
          <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
            <label htmlFor={workersId}>Or when active local workers ≥</label>
            <input
              id={workersId}
              type="number"
              min={1}
              max={16}
              disabled={disabled}
              value={prefs.maxLocalWorkers}
              onChange={(e) => update({ maxLocalWorkers: Number(e.target.value) || 1 })}
              className="h-6 w-14 rounded border border-input bg-background px-1.5 text-right text-xs tabular-nums text-foreground"
            />
          </div>
        </div>
      )}

      <div className="flex flex-col gap-1.5">
        <span className="text-[11px] font-medium text-muted-foreground">
          Subscription Remote Backends
        </span>
        <div className="flex flex-col divide-y divide-border/60 rounded-md border border-border/70 bg-background/60">
          <label className="flex cursor-pointer items-center justify-between gap-2 px-2.5 py-2 text-xs">
            <span className="flex min-w-0 items-center gap-2">
              <ComposerAgentIcon
                agent={{ name: "codex", harness: "codex-native" }}
                className="size-4 shrink-0"
              />
              <span className="font-medium text-foreground">OpenAI Codex</span>
              <span className="truncate rounded bg-success/15 px-1.5 py-0.5 text-[11px] text-success">
                ChatGPT SIWC · Remote Ready
              </span>
            </span>
            <input
              type="checkbox"
              data-testid="remote-backend-codex"
              disabled={disabled || prefs.mode === "local"}
              checked={prefs.codexRemoteEnabled}
              onChange={(e) => update({ codexRemoteEnabled: e.target.checked })}
              className="size-3.5 accent-foreground"
            />
          </label>

          <label className="flex cursor-pointer items-center justify-between gap-2 px-2.5 py-2 text-xs">
            <span className="flex min-w-0 items-center gap-2">
              <AntigravityColor size={16} className="shrink-0" />
              <span className="font-medium text-foreground">Google Antigravity</span>
              <span className="truncate rounded bg-success/15 px-1.5 py-0.5 text-[11px] text-success">
                Remote Agents · Ready
              </span>
            </span>
            <input
              type="checkbox"
              data-testid="remote-backend-antigravity"
              disabled={disabled || prefs.mode === "local"}
              checked={prefs.antigravityRemoteEnabled}
              onChange={(e) => update({ antigravityRemoteEnabled: e.target.checked })}
              className="size-3.5 accent-foreground"
            />
          </label>

          <div
            data-testid="remote-backend-claude-locked"
            className="flex items-center justify-between gap-2 px-2.5 py-2 text-xs opacity-75"
          >
            <span className="flex min-w-0 items-center gap-2">
              <ComposerAgentIcon
                agent={{ name: "claude", harness: "claude-native" }}
                className="size-4 shrink-0"
              />
              <span className="font-medium text-foreground">Anthropic Claude Code</span>
              <span className="truncate rounded bg-muted px-1.5 py-0.5 text-[11px] text-muted-foreground">
                Local / API only (ToS compliant)
              </span>
            </span>
            <input
              type="checkbox"
              disabled
              checked={false}
              aria-label="Anthropic Claude Code remote offload unavailable"
              className="size-3.5"
            />
          </div>
        </div>
      </div>
    </div>
  );
}
