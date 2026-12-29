import { CheckIcon, PinIcon, RotateCcwIcon, Trash2Icon, XIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import type { BotMemoryEntry } from "@/lib/botsApi";
import { cn } from "@/lib/utils";

const PROVENANCE_LABEL: Record<string, string> = {
  user: "User",
  bot: "Bot",
  capture: "Captured",
  dream: "Dreamed",
};

export interface BotPlaybookReviewCardProps {
  entry: BotMemoryEntry;
  busy?: boolean;
  onApprove?: (entry: BotMemoryEntry) => void;
  onReject?: (entry: BotMemoryEntry) => void;
  onRestore?: (entry: BotMemoryEntry) => void;
  onTogglePin?: (entry: BotMemoryEntry) => void;
  onUndo?: (entry: BotMemoryEntry) => void;
  onDelete?: (entry: BotMemoryEntry) => void;
}

export function BotPlaybookReviewCard({
  entry,
  busy = false,
  onApprove,
  onReject,
  onRestore,
  onTogglePin,
  onUndo,
  onDelete,
}: BotPlaybookReviewCardProps) {
  const status = entry.status ?? "active";
  const sourceLabel = PROVENANCE_LABEL[entry.source_kind ?? "bot"] ?? "Bot";
  const isStaged = status === "staged";
  const isArchived = status === "archived";

  return (
    <li
      data-testid={`bot-playbook-card-${entry.path}`}
      className={cn(
        "flex flex-col gap-2 rounded-lg border px-3 py-2.5 text-xs",
        isStaged
          ? "border-amber-500/40 bg-amber-500/10"
          : isArchived
            ? "border-border/60 bg-muted/30 opacity-80"
            : "border-border bg-card/60",
      )}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="flex min-w-0 flex-col gap-0.5">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="truncate font-mono text-[11px] font-medium text-foreground">
              {entry.path}
            </span>
            <Badge
              variant={isStaged ? "secondary" : "outline"}
              className="h-4 px-1.5 text-[9px] uppercase"
            >
              {status}
            </Badge>
            <Badge variant="outline" className="h-4 px-1.5 text-[9px]">
              {sourceLabel}
            </Badge>
            {entry.pinned && (
              <Badge variant="secondary" className="h-4 px-1.5 text-[9px]">
                Pinned
              </Badge>
            )}
          </div>
          {entry.description && (
            <span className="truncate text-[11px] text-muted-foreground">{entry.description}</span>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-1">
          {onTogglePin && (
            <Button
              type="button"
              variant="ghost"
              size="icon-xs"
              disabled={busy}
              aria-label={entry.pinned ? `Unpin ${entry.path}` : `Pin ${entry.path}`}
              onClick={() => onTogglePin(entry)}
              data-testid={`bot-memory-pin-${entry.path}`}
            >
              <PinIcon
                aria-hidden="true"
                className={cn("size-3", entry.pinned ? "text-brand-accent" : "text-muted-foreground")}
              />
            </Button>
          )}
          {entry.prev_content && onUndo && (
            <Button
              type="button"
              variant="ghost"
              size="icon-xs"
              disabled={busy}
              aria-label={`Undo ${entry.path}`}
              onClick={() => onUndo(entry)}
              data-testid={`bot-memory-undo-${entry.path}`}
            >
              <RotateCcwIcon aria-hidden="true" className="size-3" />
            </Button>
          )}
          {onDelete && (
            <Button
              type="button"
              variant="ghost"
              size="icon-xs"
              disabled={busy}
              aria-label={`Delete ${entry.path}`}
              onClick={() => onDelete(entry)}
            >
              <Trash2Icon aria-hidden="true" className="size-3 text-destructive" />
            </Button>
          )}
        </div>
      </div>

      <p className="line-clamp-5 whitespace-pre-wrap text-[11px] leading-snug text-muted-foreground">
        {entry.content}
      </p>

      {(isStaged || isArchived) && (
        <div className="flex items-center justify-end gap-1.5 pt-0.5">
          {isStaged && onReject && (
            <Button
              type="button"
              variant="ghost"
              size="xs"
              disabled={busy}
              onClick={() => onReject(entry)}
              data-testid={`bot-playbook-reject-${entry.path}`}
              className="gap-1 text-destructive hover:text-destructive"
            >
              <XIcon aria-hidden="true" className="size-3" />
              Reject
            </Button>
          )}
          {isStaged && onApprove && (
            <Button
              type="button"
              size="xs"
              disabled={busy}
              onClick={() => onApprove(entry)}
              data-testid={`bot-playbook-approve-${entry.path}`}
              className="gap-1"
            >
              <CheckIcon aria-hidden="true" className="size-3" />
              Approve
            </Button>
          )}
          {isArchived && onRestore && (
            <Button
              type="button"
              variant="secondary"
              size="xs"
              disabled={busy}
              onClick={() => onRestore(entry)}
              data-testid={`bot-playbook-restore-${entry.path}`}
              className="gap-1"
            >
              <RotateCcwIcon aria-hidden="true" className="size-3" />
              Restore
            </Button>
          )}
        </div>
      )}
    </li>
  );
}
