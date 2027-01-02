import { useState } from "react";
import {
  CheckIcon,
  PencilIcon,
  PinIcon,
  RotateCcwIcon,
  Share2Icon,
  Trash2Icon,
  TriangleAlertIcon,
  XIcon,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import type { BotMemoryEntry, BotSummary } from "@/lib/botsApi";
import { cn } from "@/lib/utils";

const EMPTY_BOTS: BotSummary[] = [];

const PROVENANCE_LABEL: Record<string, string> = {
  user: "User",
  bot: "Bot",
  capture: "Captured",
  dream: "Dreamed",
};

export interface BotPlaybookReviewCardProps {
  entry: BotMemoryEntry;
  allBots?: BotSummary[];
  busy?: boolean;
  onApprove?: (entry: BotMemoryEntry) => void;
  onReject?: (entry: BotMemoryEntry) => void;
  onRestore?: (entry: BotMemoryEntry) => void;
  onEdit?: (entry: BotMemoryEntry, content: string, description: string) => void;
  onRollback?: (entry: BotMemoryEntry) => void;
  onShare?: (entry: BotMemoryEntry, targetBotIds: string[]) => void;
  onTogglePin?: (entry: BotMemoryEntry) => void;
  onUndo?: (entry: BotMemoryEntry) => void;
  onDelete?: (entry: BotMemoryEntry) => void;
}

export function BotPlaybookReviewCard({
  entry,
  allBots = EMPTY_BOTS,
  busy = false,
  onApprove,
  onReject,
  onRestore,
  onEdit,
  onRollback,
  onShare,
  onTogglePin,
  onUndo,
  onDelete,
}: BotPlaybookReviewCardProps) {
  const status = entry.status ?? "active";
  const sourceLabel = PROVENANCE_LABEL[entry.source_kind ?? "bot"] ?? "Bot";
  const isStaged = status === "staged";
  const isArchived = status === "archived";
  const version = entry.version ?? 1;
  const confidence = entry.confidence ?? 1;
  const requiredTools = entry.required_tools ?? [];
  const inputs = entry.inputs ?? [];
  const steps = entry.steps ?? [];
  const successCriteria = entry.success_criteria ?? [];
  const sourceRefs = entry.source_refs ?? [];
  const revisions = entry.revisions ?? [];
  const sharedWithBotIds = entry.shared_with_bot_ids ?? [];
  const shareTargets = allBots.filter((bot) => bot.id !== entry.shared_from_bot_id);
  const hasRollback =
    status === "active" &&
    (revisions.some((revision) => revision.version !== version) || Boolean(entry.prev_content));

  const [isEditing, setIsEditing] = useState(false);
  const [draftContent, setDraftContent] = useState(entry.content);
  const [draftDescription, setDraftDescription] = useState(entry.description);
  const [isSharing, setIsSharing] = useState(false);
  const [shareSelection, setShareSelection] = useState<string[]>(sharedWithBotIds);

  function startEdit(): void {
    setDraftContent(entry.content);
    setDraftDescription(entry.description);
    setIsEditing(true);
  }

  function startSharing(): void {
    setShareSelection(sharedWithBotIds);
    setIsSharing(true);
  }

  function toggleShareTarget(botId: string, checked: boolean): void {
    setShareSelection((current) =>
      checked ? [...new Set([...current, botId])] : current.filter((id) => id !== botId),
    );
  }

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
              v{version}
            </Badge>
            <Badge variant="outline" className="h-4 px-1.5 text-[9px]">
              {sourceLabel}
            </Badge>
            {entry.pinned && (
              <Badge variant="secondary" className="h-4 px-1.5 text-[9px]">
                Pinned
              </Badge>
            )}
            {entry.shared_from_bot_id && (
              <Badge variant="secondary" className="h-4 px-1.5 text-[9px]">
                Shared
              </Badge>
            )}
          </div>
          {entry.description && (
            <span className="truncate text-[11px] text-muted-foreground">{entry.description}</span>
          )}
          {entry.target_path && entry.target_path !== entry.path && (
            <span className="truncate text-[10px] text-muted-foreground">
              Proposed update for{" "}
              <span className="font-mono text-foreground">{entry.target_path}</span>
            </span>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-1">
          {onEdit && (
            <Button
              type="button"
              variant="ghost"
              size="icon-xs"
              disabled={busy || isEditing}
              aria-label={`Edit ${entry.path}`}
              onClick={startEdit}
              data-testid={`bot-playbook-edit-${entry.path}`}
            >
              <PencilIcon aria-hidden="true" className="size-3" />
            </Button>
          )}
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
                className={cn(
                  "size-3",
                  entry.pinned ? "text-brand-accent" : "text-muted-foreground",
                )}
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

      {isEditing ? (
        <div className="flex flex-col gap-2 rounded-md border border-border bg-background/70 p-2">
          <Input
            value={draftDescription}
            onChange={(event) => setDraftDescription(event.target.value)}
            placeholder="One-line summary"
            data-testid={`bot-playbook-edit-description-${entry.path}`}
          />
          <Textarea
            value={draftContent}
            onChange={(event) => setDraftContent(event.target.value)}
            rows={6}
            data-testid={`bot-playbook-edit-content-${entry.path}`}
          />
          <div className="flex justify-end gap-1.5">
            <Button
              type="button"
              variant="ghost"
              size="xs"
              disabled={busy}
              onClick={() => setIsEditing(false)}
            >
              Cancel
            </Button>
            <Button
              type="button"
              size="xs"
              disabled={busy}
              onClick={() => {
                onEdit?.(entry, draftContent, draftDescription);
                setIsEditing(false);
              }}
              data-testid={`bot-playbook-edit-save-${entry.path}`}
            >
              Save changes
            </Button>
          </div>
        </div>
      ) : (
        <p className="line-clamp-5 whitespace-pre-wrap text-[11px] leading-snug text-muted-foreground">
          {entry.content}
        </p>
      )}

      {entry.proposed_diff && isStaged && (
        <pre
          data-testid={`bot-playbook-diff-${entry.path}`}
          className="max-h-40 overflow-auto rounded-md border border-border/70 bg-background/70 p-2 font-mono text-[10px] leading-snug text-muted-foreground"
        >
          {entry.proposed_diff}
        </pre>
      )}

      {(requiredTools.length > 0 ||
        inputs.length > 0 ||
        steps.length > 0 ||
        successCriteria.length > 0 ||
        sourceRefs.length > 0) && (
        <details className="rounded-md border border-border/60 bg-background/40 px-2 py-1.5 text-[10px] text-muted-foreground">
          <summary className="cursor-pointer text-[11px] font-medium text-foreground">
            Skill details · {sourceRefs.length} source run{sourceRefs.length === 1 ? "" : "s"} ·{" "}
            {Math.round(confidence * 100)}% confidence
          </summary>
          <div className="mt-1.5 flex flex-col gap-1">
            {requiredTools.length > 0 && (
              <div>
                <span className="font-medium text-foreground">Required tools:</span>{" "}
                {requiredTools.join(", ")}
              </div>
            )}
            {inputs.length > 0 && (
              <div>
                <span className="font-medium text-foreground">Inputs:</span> {inputs.join(", ")}
              </div>
            )}
            {steps.length > 0 && (
              <ol className="list-decimal pl-4">
                {steps.map((step) => (
                  <li key={`${entry.path}-step-${step}`}>{step}</li>
                ))}
              </ol>
            )}
            {successCriteria.length > 0 && (
              <ul className="list-disc pl-4">
                {successCriteria.map((criterion) => (
                  <li key={`${entry.path}-criterion-${criterion}`}>{criterion}</li>
                ))}
              </ul>
            )}
          </div>
        </details>
      )}

      {entry.retirement_suggested && (
        <div
          data-testid={`bot-playbook-retirement-${entry.path}`}
          className="flex items-start gap-1.5 rounded-md border border-destructive/30 bg-destructive/10 px-2 py-1.5 text-[11px] text-destructive"
        >
          <TriangleAlertIcon aria-hidden="true" className="mt-0.5 size-3 shrink-0" />
          <span>
            Retirement suggested after {entry.consecutive_failures ?? 0} consecutive failed reuses (
            {entry.failure_count ?? 0} of {entry.reuse_count ?? 0}).
          </span>
        </div>
      )}

      {entry.reviewed_by && (
        <span className="text-[10px] text-muted-foreground">
          Last reviewed by {entry.reviewed_by}
        </span>
      )}

      {isSharing && onShare && (
        <div
          data-testid={`bot-playbook-share-panel-${entry.path}`}
          className="flex flex-col gap-2 rounded-md border border-border bg-background/70 p-2"
        >
          <span className="text-[11px] font-medium text-foreground">Share with bots</span>
          {shareTargets.length === 0 ? (
            <span className="text-[11px] text-muted-foreground">No other bots available.</span>
          ) : (
            <div className="flex flex-col gap-1">
              {shareTargets.map((bot) => (
                <label key={bot.id} className="flex cursor-pointer items-center gap-2 text-[11px]">
                  <Checkbox
                    checked={shareSelection.includes(bot.id)}
                    onCheckedChange={(checked) => toggleShareTarget(bot.id, Boolean(checked))}
                    data-testid={`bot-playbook-share-target-${entry.path}-${bot.id}`}
                  />
                  <span>{bot.name}</span>
                </label>
              ))}
            </div>
          )}
          <div className="flex justify-end gap-1.5">
            <Button
              type="button"
              variant="ghost"
              size="xs"
              disabled={busy}
              onClick={() => setIsSharing(false)}
            >
              Cancel
            </Button>
            <Button
              type="button"
              size="xs"
              disabled={busy}
              onClick={() => {
                onShare(entry, shareSelection);
                setIsSharing(false);
              }}
              data-testid={`bot-playbook-share-save-${entry.path}`}
            >
              Save sharing
            </Button>
          </div>
        </div>
      )}

      {((isStaged && (onReject || onApprove)) ||
        (isArchived && onRestore) ||
        ((!isStaged || onShare) && onRollback && hasRollback) ||
        (status === "active" && onShare)) && (
        <div className="flex flex-wrap items-center justify-end gap-1.5 pt-0.5">
          {status === "active" && onShare && (
            <Button
              type="button"
              variant="ghost"
              size="xs"
              disabled={busy}
              onClick={startSharing}
              data-testid={`bot-playbook-share-${entry.path}`}
              className="gap-1"
            >
              <Share2Icon aria-hidden="true" className="size-3" />
              Share
              {sharedWithBotIds.length > 0 ? ` (${sharedWithBotIds.length})` : ""}
            </Button>
          )}
          {hasRollback && onRollback && (
            <Button
              type="button"
              variant="ghost"
              size="xs"
              disabled={busy}
              onClick={() => onRollback(entry)}
              data-testid={`bot-playbook-rollback-${entry.path}`}
              className="gap-1"
            >
              <RotateCcwIcon aria-hidden="true" className="size-3" />
              Rollback
            </Button>
          )}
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
              Dismiss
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
