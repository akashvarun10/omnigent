import { useCallback, useEffect, useState } from "react";
import { BookmarkIcon, RotateCcwIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { authenticatedFetch } from "@/lib/identity";

/** Metadata returned by `/v1/sessions/:sessionId/checkpoints`. */
export interface WorktreeCheckpoint {
  id: string;
  session_id: string;
  sha: string;
  short_sha: string;
  label: string;
  created_at_ms: number;
  ref: string;
}

interface WorktreeCheckpointButtonProps {
  /** Active session identifier used to scope hidden-ref checkpoints. */
  sessionId: string;
}

function formatTimestamp(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "";
  return new Date(ms).toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
  });
}

async function readErrorMessage(res: Response): Promise<string> {
  try {
    const body = (await res.json()) as { error?: { message?: string }; detail?: string };
    if (body.error?.message) return body.error.message;
    if (typeof body.detail === "string") return body.detail;
  } catch {
    // Fall back to HTTP status text below.
  }
  return res.statusText || "Request failed";
}

/**
 * Compact header button opening a popover to save and restore hidden-ref
 * Git worktree checkpoints before running Turbo tasks.
 */
export function WorktreeCheckpointButton({ sessionId }: WorktreeCheckpointButtonProps) {
  const [open, setOpen] = useState(false);
  const [checkpoints, setCheckpoints] = useState<WorktreeCheckpoint[]>([]);
  const [label, setLabel] = useState("");
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [restoringId, setRestoringId] = useState<string | null>(null);
  const [hint, setHint] = useState<string | null>(null);

  const loadCheckpoints = useCallback(async () => {
    setLoading(true);
    setHint(null);
    try {
      const res = await authenticatedFetch(
        `/v1/sessions/${encodeURIComponent(sessionId)}/checkpoints`,
      );
      if (!res.ok) {
        const message = await readErrorMessage(res);
        setCheckpoints([]);
        setHint(
          res.status === 400
            ? "Checkpoints require a Git repository workspace."
            : res.status === 404
              ? "Checkpoints are unavailable for this session."
              : message,
        );
        return;
      }
      const data = (await res.json()) as { checkpoints?: WorktreeCheckpoint[] };
      setCheckpoints(Array.isArray(data.checkpoints) ? data.checkpoints : []);
    } catch {
      setCheckpoints([]);
      setHint("Checkpoints are currently unavailable.");
    } finally {
      setLoading(false);
    }
  }, [sessionId]);

  useEffect(() => {
    if (!open) return;
    void loadCheckpoints();
  }, [open, loadCheckpoints]);

  const handleSave = async () => {
    if (saving) return;
    setSaving(true);
    setHint(null);
    try {
      const res = await authenticatedFetch(
        `/v1/sessions/${encodeURIComponent(sessionId)}/checkpoints`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ label: label.trim() || undefined }),
        },
      );
      if (!res.ok) {
        setHint(await readErrorMessage(res));
        return;
      }
      const created = (await res.json()) as WorktreeCheckpoint;
      setCheckpoints((prev) => [created, ...prev.filter((item) => item.id !== created.id)]);
      setLabel("");
    } catch {
      setHint("Could not save checkpoint.");
    } finally {
      setSaving(false);
    }
  };

  const handleRestore = async (checkpointId: string) => {
    if (restoringId) return;
    setRestoringId(checkpointId);
    setHint(null);
    try {
      const res = await authenticatedFetch(
        `/v1/sessions/${encodeURIComponent(sessionId)}/checkpoints/${encodeURIComponent(checkpointId)}/restore`,
        { method: "POST" },
      );
      if (!res.ok) {
        setHint(await readErrorMessage(res));
        return;
      }
    } catch {
      setHint("Could not restore checkpoint.");
    } finally {
      setRestoringId(null);
    }
  };

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="xs"
          aria-label="Worktree checkpoints"
          data-testid="worktree-checkpoints-trigger"
          className="hidden h-6 gap-1 border-none px-1.5 text-muted-foreground hover:text-foreground md:inline-flex"
        >
          <BookmarkIcon aria-hidden className="size-3.5" />
          {checkpoints.length > 0 && (
            <span className="tabular-nums text-[11px] leading-none">{checkpoints.length}</span>
          )}
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-80 space-y-3 p-3">
        <div className="space-y-1">
          <div className="text-xs font-medium text-foreground">Worktree checkpoints</div>
          <p className="text-[11px] text-muted-foreground">
            Saved to hidden Git refs without touching branches or stash.
          </p>
        </div>

        <form
          className="flex items-center gap-1.5"
          onSubmit={(event) => {
            event.preventDefault();
            void handleSave();
          }}
        >
          <Input
            value={label}
            onChange={(event) => setLabel(event.target.value)}
            placeholder="Checkpoint label (optional)"
            aria-label="Checkpoint label"
            className="h-7 text-xs"
            disabled={saving}
          />
          <Button
            type="submit"
            size="xs"
            data-testid="worktree-checkpoint-save"
            disabled={saving}
            className="h-7 shrink-0 px-2.5 text-xs"
          >
            {saving ? "Saving..." : "Save"}
          </Button>
        </form>

        {hint && (
          <div
            role="status"
            className="rounded-md border border-border bg-muted/40 px-2.5 py-2 text-[11px] text-muted-foreground"
          >
            {hint}
          </div>
        )}

        {loading ? (
          <div className="py-2 text-center text-[11px] text-muted-foreground">
            Loading checkpoints...
          </div>
        ) : checkpoints.length === 0 ? (
          !hint && (
            <div className="py-2 text-center text-[11px] text-muted-foreground">
              No checkpoints saved yet.
            </div>
          )
        ) : (
          <ul className="max-h-56 space-y-1.5 overflow-y-auto">
            {checkpoints.map((checkpoint) => (
              <li
                key={checkpoint.id}
                className="flex items-center justify-between gap-2 rounded-md border border-border/70 px-2 py-1.5"
              >
                <div className="min-w-0 flex-1">
                  <div className="truncate text-xs font-medium text-foreground">
                    {checkpoint.label}
                  </div>
                  <div className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
                    <span className="font-mono">{checkpoint.short_sha}</span>
                    {checkpoint.created_at_ms > 0 && (
                      <span>{formatTimestamp(checkpoint.created_at_ms)}</span>
                    )}
                  </div>
                </div>
                <Button
                  type="button"
                  variant="outline"
                  size="xs"
                  disabled={restoringId !== null}
                  onClick={() => void handleRestore(checkpoint.id)}
                  className="h-6 shrink-0 gap-1 px-2 text-[11px]"
                >
                  <RotateCcwIcon aria-hidden className="size-3" />
                  {restoringId === checkpoint.id ? "Restoring..." : "Restore"}
                </Button>
              </li>
            ))}
          </ul>
        )}
      </PopoverContent>
    </Popover>
  );
}
