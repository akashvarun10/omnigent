import { type ChangeEvent, useRef } from "react";
import { ActivityIcon, DownloadIcon, UploadIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type { BotHindsightRecallMode, BotMemoryMetrics } from "@/lib/botsApi";

export interface BotMemoryObservabilityCardProps {
  metrics: BotMemoryMetrics | undefined;
  recallMode: BotHindsightRecallMode;
  isUpdatingMode?: boolean;
  isExporting?: boolean;
  isImporting?: boolean;
  onChangeRecallMode: (mode: BotHindsightRecallMode) => void;
  onExport: (format: "json" | "markdown") => void;
  onImportJsonText: (jsonText: string) => void;
}

const RECALL_MODE_LABELS: Record<BotHindsightRecallMode, string> = {
  off: "Off (Local SQLite + FTS5)",
  tools: "Tools only (on-demand)",
  prefetch: "Prefetch (semantic)",
  hybrid: "Hybrid (FTS5 + Hindsight)",
};

export function BotMemoryObservabilityCard({
  metrics,
  recallMode,
  isUpdatingMode = false,
  isExporting = false,
  isImporting = false,
  onChangeRecallMode,
  onExport,
  onImportJsonText,
}: BotMemoryObservabilityCardProps) {
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  function handleFileChange(event: ChangeEvent<HTMLInputElement>): void {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    void file.text().then((text) => {
      onImportJsonText(text);
    });
  }

  const cacheStatusLabel = !metrics
    ? "Loading…"
    : metrics.snapshot.frozen_at === null
      ? "Not frozen yet"
      : metrics.snapshot.stale
        ? "Stale snapshot"
        : "Prefix cached";

  const providerLabel =
    metrics?.provider.provider === "hindsight" ? "Hindsight" : "Local SQLite";

  return (
    <section
      data-testid="bot-memory-observability-card"
      className="flex flex-col gap-2.5 rounded-lg border border-border bg-card/40 p-3"
    >
      <div className="flex items-center justify-between gap-2">
        <span className="flex items-center gap-1.5 text-xs font-medium text-foreground">
          <ActivityIcon aria-hidden="true" className="size-3.5 text-muted-foreground" />
          Memory health &amp; portability
        </span>
        <Badge
          variant="outline"
          data-testid="bot-memory-provider-badge"
          className="h-4 px-1.5 text-[10px]"
        >
          {providerLabel}
        </Badge>
      </div>

      {metrics && (
        <div
          data-testid="bot-memory-metrics-grid"
          className="grid grid-cols-3 gap-1.5 text-[11px]"
        >
          <div className="rounded-md border border-border/70 bg-background/60 px-2 py-1.5">
            <div className="text-[10px] text-muted-foreground">Cache</div>
            <div className="truncate font-medium text-foreground">{cacheStatusLabel}</div>
          </div>
          <div className="rounded-md border border-border/70 bg-background/60 px-2 py-1.5">
            <div className="text-[10px] text-muted-foreground">Budgets</div>
            <div className="truncate font-mono font-medium text-foreground">
              C {metrics.core_memory.usage_percent}% · P {metrics.shared_profile.usage_percent}%
            </div>
          </div>
          <div className="rounded-md border border-border/70 bg-background/60 px-2 py-1.5">
            <div className="text-[10px] text-muted-foreground">Items / Dreams</div>
            <div className="truncate font-mono font-medium text-foreground">
              {metrics.entries.active}a · {metrics.entries.staged}s · {metrics.dream.total_runs}d
            </div>
          </div>
        </div>
      )}

      <div className="flex flex-col gap-1">
        <label
          htmlFor="bot-hindsight-mode-select"
          className="text-[11px] font-medium text-muted-foreground"
        >
          Hindsight recall adapter (optional)
        </label>
        <Select
          value={recallMode}
          disabled={isUpdatingMode}
          onValueChange={(value) => onChangeRecallMode(value as BotHindsightRecallMode)}
        >
          <SelectTrigger
            id="bot-hindsight-mode-select"
            data-testid="bot-hindsight-mode-select"
            className="h-8 text-xs"
          >
            <SelectValue>{RECALL_MODE_LABELS[recallMode]}</SelectValue>
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="off">{RECALL_MODE_LABELS.off}</SelectItem>
            <SelectItem value="tools">{RECALL_MODE_LABELS.tools}</SelectItem>
            <SelectItem value="prefetch">{RECALL_MODE_LABELS.prefetch}</SelectItem>
            <SelectItem value="hybrid">{RECALL_MODE_LABELS.hybrid}</SelectItem>
          </SelectContent>
        </Select>
      </div>

      <div className="flex flex-wrap items-center gap-1.5 border-t border-border/60 pt-2">
        <Button
          type="button"
          size="xs"
          variant="outline"
          loading={isExporting}
          onClick={() => onExport("json")}
          data-testid="bot-memory-export-json"
          className="gap-1 text-[11px]"
        >
          <DownloadIcon aria-hidden="true" className="size-3" />
          Export JSON
        </Button>
        <Button
          type="button"
          size="xs"
          variant="outline"
          loading={isExporting}
          onClick={() => onExport("markdown")}
          data-testid="bot-memory-export-md"
          className="gap-1 text-[11px]"
        >
          <DownloadIcon aria-hidden="true" className="size-3" />
          Export MD
        </Button>
        <Button
          type="button"
          size="xs"
          variant="outline"
          loading={isImporting}
          onClick={() => fileInputRef.current?.click()}
          data-testid="bot-memory-import-json"
          className="gap-1 text-[11px]"
        >
          <UploadIcon aria-hidden="true" className="size-3" />
          Import JSON
        </Button>
        <input
          ref={fileInputRef}
          type="file"
          accept=".json,application/json"
          onChange={handleFileChange}
          className="sr-only"
          data-testid="bot-memory-import-input"
        />
      </div>
    </section>
  );
}
