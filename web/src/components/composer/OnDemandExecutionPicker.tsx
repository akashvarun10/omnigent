import { useState } from "react";
import { CheckIcon, ChevronDownIcon, CloudIcon, CpuIcon, LaptopIcon } from "lucide-react";
import { COMPOSER_COLLAPSED_LABEL_CLASS } from "@/components/composer/ChatComposer";
import { ComposerMenuTooltip } from "@/components/composer/ComposerControls";
import { Popover, PopoverContent, PopoverHeader, PopoverTrigger } from "@/components/ui/popover";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import type { OnDemandExecutionEligibility, OnDemandExecutionMode } from "@/lib/onDemandExecution";
import { cn } from "@/lib/utils";

export interface OnDemandExecutionPickerProps {
  value: OnDemandExecutionMode;
  onChange: (mode: OnDemandExecutionMode) => void;
  eligibility: OnDemandExecutionEligibility;
  disabled?: boolean;
  testIdPrefix?: string;
  className?: string;
}

interface ExecutionOptionSpec {
  value: OnDemandExecutionMode;
  label: string;
  description: string;
  icon: typeof LaptopIcon;
  accent?: boolean;
}

function modeLabel(mode: OnDemandExecutionMode, eligibility: OnDemandExecutionEligibility): string {
  if (mode === "cloud") return eligibility.cloudLabel ?? "Cloud Sandbox";
  if (mode === "auto") return "Auto (CPU)";
  return "Local";
}

function modeIcon(mode: OnDemandExecutionMode) {
  if (mode === "cloud") return CloudIcon;
  if (mode === "auto") return CpuIcon;
  return LaptopIcon;
}

export function OnDemandExecutionPicker({
  value,
  onChange,
  eligibility,
  disabled = false,
  testIdPrefix = "composer",
  className,
}: OnDemandExecutionPickerProps) {
  const [open, setOpen] = useState(false);

  if (!eligibility.eligible) {
    return (
      <TooltipProvider>
        <Tooltip>
          <TooltipTrigger asChild>
            <span
              tabIndex={0}
              aria-label="Execution: Local"
              data-testid={`${testIdPrefix}-execution-local-indicator`}
              className={cn(
                "inline-flex h-8 mobile-touch-target shrink-0 cursor-default items-center gap-1 rounded-lg px-2 text-ui leading-5 font-normal text-muted-foreground/80 outline-none focus-visible:ring-2 focus-visible:ring-ring md:h-7",
                className,
              )}
            >
              <LaptopIcon aria-hidden className="size-3.5 shrink-0" />
              <span className={cn("truncate", COMPOSER_COLLAPSED_LABEL_CLASS)}>Local</span>
            </span>
          </TooltipTrigger>
          <TooltipContent
            side="top"
            className="max-w-72 border border-border bg-popover text-popover-foreground shadow-menu ring-1 ring-foreground/10"
            data-testid={`${testIdPrefix}-execution-ineligible-tooltip`}
          >
            {eligibility.ineligibleReason}
          </TooltipContent>
        </Tooltip>
      </TooltipProvider>
    );
  }

  const currentLabel = modeLabel(value, eligibility);
  const TriggerIcon = modeIcon(value);

  const options: readonly ExecutionOptionSpec[] = [
    {
      value: "local",
      label: "Local",
      description: "Run directly on your selected host machine.",
      icon: LaptopIcon,
    },
    {
      value: "auto",
      label: "Auto (CPU)",
      description:
        "Start locally; offload to cloud sandbox when host CPU or active local workers are high.",
      icon: CpuIcon,
    },
    {
      value: "cloud",
      label: eligibility.cloudLabel ?? "Cloud Sandbox",
      description:
        eligibility.cloudDescription ??
        "Run on demand in a subscription-managed remote cloud sandbox.",
      icon: CloudIcon,
      accent: true,
    },
  ];

  const tooltipText =
    value === "cloud"
      ? `${currentLabel}: ${eligibility.cloudDescription}`
      : value === "auto"
        ? `Auto (CPU): Automatically offloads ${eligibility.providerName} to ${eligibility.cloudLabel} under high host load.`
        : `Local: Runs ${eligibility.providerName} directly on your selected host.`;

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <ComposerMenuTooltip
        menuOpen={open}
        content={tooltipText}
        variant="session-info"
        testId={`${testIdPrefix}-execution-tooltip`}
        className="shrink-0"
        contentClassName="w-max max-w-72 text-xs"
      >
        <PopoverTrigger asChild disabled={disabled}>
          <button
            type="button"
            disabled={disabled}
            aria-label={`Execution environment: ${currentLabel}`}
            data-testid={`${testIdPrefix}-execution-trigger`}
            data-execution-mode={value}
            data-execution-provider={eligibility.provider ?? undefined}
            className={cn(
              "flex h-8 mobile-touch-target min-w-0 w-auto shrink-0 cursor-pointer items-center justify-center gap-1 rounded-lg px-2 text-ui leading-5 font-medium transition-colors disabled:pointer-events-none disabled:cursor-default disabled:opacity-50 md:h-7",
              value === "cloud"
                ? "border border-brand-accent/40 bg-brand-accent/10 text-foreground hover:bg-brand-accent/15 data-[state=open]:bg-brand-accent/15"
                : "border border-transparent bg-transparent text-muted-foreground hover:bg-muted/70 hover:text-foreground data-[state=open]:bg-muted data-[state=open]:text-foreground dark:hover:bg-muted/50",
              className,
            )}
          >
            <TriggerIcon
              aria-hidden
              className={cn("size-3.5 shrink-0", value === "cloud" && "text-brand-accent")}
            />
            <span className={cn("truncate", COMPOSER_COLLAPSED_LABEL_CLASS)}>{currentLabel}</span>
            <ChevronDownIcon aria-hidden className="size-3.5 shrink-0 opacity-60" />
          </button>
        </PopoverTrigger>
      </ComposerMenuTooltip>
      <PopoverContent
        align="end"
        sideOffset={6}
        data-testid={`${testIdPrefix}-execution-menu`}
        className="w-76 border border-border p-1.5"
      >
        <PopoverHeader className="flex-row items-center justify-between gap-2 px-2 py-1.5">
          <span className="text-xs font-medium text-foreground">Execution environment</span>
          {eligibility.providerName && (
            <span className="rounded bg-muted px-1.5 py-0.5 text-[11px] font-medium text-muted-foreground">
              {eligibility.providerName}
            </span>
          )}
        </PopoverHeader>
        <div role="radiogroup" aria-label="Execution environment" className="flex flex-col gap-0.5">
          {options.map((option) => {
            const selected = value === option.value;
            const Icon = option.icon;
            return (
              <button
                key={option.value}
                type="button"
                role="radio"
                aria-checked={selected}
                data-testid={`${testIdPrefix}-execution-option-${option.value}`}
                onClick={() => {
                  onChange(option.value);
                  setOpen(false);
                }}
                className={cn(
                  "flex w-full cursor-pointer items-start gap-2.5 rounded-md px-2 py-2 text-left transition-colors outline-none focus-visible:ring-2 focus-visible:ring-ring",
                  selected
                    ? option.accent
                      ? "bg-brand-accent/12 text-foreground ring-1 ring-brand-accent/35"
                      : "bg-muted/80 text-foreground ring-1 ring-border/80 dark:bg-muted/60"
                    : "text-foreground hover:bg-muted/60 dark:hover:bg-muted/40",
                )}
              >
                <Icon
                  aria-hidden
                  className={cn(
                    "mt-0.5 size-4 shrink-0",
                    option.accent ? "text-brand-accent" : "text-muted-foreground",
                  )}
                />
                <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                  <span className="flex items-center justify-between gap-2">
                    <span className="text-xs font-medium text-foreground">{option.label}</span>
                    {selected && (
                      <CheckIcon
                        aria-hidden
                        className={cn(
                          "size-3.5 shrink-0",
                          option.accent ? "text-brand-accent" : "text-foreground",
                        )}
                      />
                    )}
                  </span>
                  <span className="text-[11px] leading-snug text-muted-foreground">
                    {option.description}
                  </span>
                </span>
              </button>
            );
          })}
        </div>
      </PopoverContent>
    </Popover>
  );
}
