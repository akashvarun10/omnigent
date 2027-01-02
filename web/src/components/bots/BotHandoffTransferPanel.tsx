import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { RotateCcwIcon, Undo2Icon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { BOTS_QUERY_KEY, botQueryKey } from "@/hooks/useBots";
import {
  confirmBotHandoffTransfer,
  confirmSessionHandoffTransfer,
  retryBotHandoffTransfer,
  retrySessionHandoffTransfer,
  returnBotHandoffTransferToSource,
  returnSessionHandoffTransferToSource,
  verifyBotHandoffTransfer,
  verifySessionHandoffTransfer,
  type BotHandoffTransfer,
  type BotHandoffTransferResult,
  type BotHandoffTransferStatus,
  type SessionHandoffTransferResult,
} from "@/lib/botsApi";

export type BotHandoffTransferPanelResult = BotHandoffTransferResult | SessionHandoffTransferResult;

export interface BotHandoffTransferPanelProps {
  botId: string;
  sourceSessionId?: string;
  transfer: BotHandoffTransfer;
  onResult: (result: BotHandoffTransferPanelResult) => void;
  onBeforeRetry?: () => Promise<void>;
  onClose?: () => void;
  testIdPrefix: string;
}

function statusLabel(status: BotHandoffTransferStatus): string {
  switch (status) {
    case "pending":
      return "Ready to deliver";
    case "delivered":
      return "Delivery receipt received — waiting for receiver summary";
    case "verified":
      return "Receiver summary matched";
    case "mismatch":
      return "Receiver summary missing required facts";
    case "timeout":
      return "Receiver summary timed out";
    case "stale_source":
      return "Source session changed during transfer";
    case "promoted":
      return "Verified and promoted";
    case "returned":
      return "Returned to original source";
    case "failed":
      return "Delivery failed";
  }
}

function statusVariant(status: BotHandoffTransferStatus) {
  if (status === "promoted" || status === "verified") return "default" as const;
  if (status === "delivered" || status === "pending") return "secondary" as const;
  return "destructive" as const;
}

export function BotHandoffTransferPanel({
  botId,
  sourceSessionId,
  transfer,
  onResult,
  onBeforeRetry,
  onClose,
  testIdPrefix,
}: BotHandoffTransferPanelProps) {
  const queryClient = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirmIncomplete, setConfirmIncomplete] = useState(false);

  useEffect(() => {
    setConfirmIncomplete(false);
  }, [transfer.id, transfer.status]);

  async function run(
    action: () => Promise<BotHandoffTransferPanelResult>,
    before?: () => Promise<void>,
  ) {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await before?.();
      const result = await action();
      onResult(result);
      void queryClient.invalidateQueries({ queryKey: BOTS_QUERY_KEY });
      if (botId) void queryClient.invalidateQueries({ queryKey: botQueryKey(botId) });
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not update the transfer.");
    } finally {
      setBusy(false);
    }
  }

  const canVerify = transfer.status === "delivered";
  const canRetry =
    transfer.status !== "promoted" &&
    transfer.status !== "returned" &&
    transfer.status !== "verified";
  const canReturn =
    transfer.status !== "promoted" &&
    transfer.status !== "returned" &&
    transfer.status !== "verified";
  const canConfirmIncomplete = transfer.status === "mismatch" || transfer.status === "timeout";

  return (
    <div
      data-testid={`${testIdPrefix}-transfer-panel`}
      className="flex flex-col gap-2.5 rounded-xl border border-border bg-card/60 p-3 text-xs"
    >
      <div className="flex items-center justify-between gap-2">
        <span className="font-medium text-foreground">Transfer verification</span>
        <Badge
          variant={statusVariant(transfer.status)}
          data-testid={`${testIdPrefix}-transfer-status`}
        >
          {statusLabel(transfer.status)}
        </Badge>
      </div>

      <div className="flex flex-wrap gap-2 text-[11px] text-muted-foreground">
        <span data-testid={`${testIdPrefix}-transfer-delivery`}>
          Delivery: {transfer.delivery_status}
        </span>
        <span>·</span>
        <span data-testid={`${testIdPrefix}-transfer-verification`}>
          Verification: {transfer.verification_status}
        </span>
      </div>

      {transfer.error && (
        <p
          role="alert"
          data-testid={`${testIdPrefix}-transfer-error`}
          className="rounded-md border border-destructive/40 bg-destructive/10 px-2 py-1.5 text-destructive"
        >
          {transfer.error}
        </p>
      )}

      {transfer.missing_facts.length > 0 && (
        <div data-testid={`${testIdPrefix}-transfer-missing-facts`}>
          <div className="mb-1 font-medium text-foreground">Missing facts</div>
          <ul className="list-disc space-y-0.5 pl-4 text-muted-foreground">
            {transfer.missing_facts.map((fact) => (
              <li key={fact}>{fact}</li>
            ))}
          </ul>
        </div>
      )}

      {transfer.receiver_summary && (
        <details data-testid={`${testIdPrefix}-transfer-summary`}>
          <summary className="cursor-pointer font-medium text-foreground">Receiver summary</summary>
          <p className="mt-1 whitespace-pre-wrap text-muted-foreground">
            {transfer.receiver_summary}
          </p>
        </details>
      )}

      {canConfirmIncomplete && (
        <label className="flex cursor-pointer items-start gap-2 text-muted-foreground">
          <input
            type="checkbox"
            checked={confirmIncomplete}
            onChange={(event) => setConfirmIncomplete(event.target.checked)}
            data-testid={`${testIdPrefix}-transfer-confirm-checkbox`}
            className="mt-0.5 size-3.5 shrink-0 accent-primary"
          />
          <span>
            I understand the context is incomplete and want to continue with what was transferred.
          </span>
        </label>
      )}

      {error && (
        <p
          role="alert"
          data-testid={`${testIdPrefix}-transfer-action-error`}
          className="text-destructive"
        >
          {error}
        </p>
      )}

      <div className="flex flex-wrap gap-2">
        {canVerify && (
          <Button
            type="button"
            size="sm"
            variant="secondary"
            disabled={busy}
            data-testid={`${testIdPrefix}-transfer-verify`}
            onClick={() =>
              void run(() =>
                sourceSessionId
                  ? verifySessionHandoffTransfer(sourceSessionId, transfer.id)
                  : verifyBotHandoffTransfer(botId, transfer.id),
              )
            }
          >
            Check verification
          </Button>
        )}
        {canRetry && (
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={busy}
            data-testid={`${testIdPrefix}-transfer-retry`}
            onClick={() =>
              void run(
                () =>
                  sourceSessionId
                    ? retrySessionHandoffTransfer(sourceSessionId, transfer.id, {
                        idempotency_key: `retry-${transfer.id}-${transfer.updated_at}`,
                      })
                    : retryBotHandoffTransfer(botId, transfer.id, {
                        idempotency_key: `retry-${transfer.id}-${transfer.updated_at}`,
                      }),
                onBeforeRetry,
              )
            }
          >
            <RotateCcwIcon aria-hidden className="size-3" />
            Retry
          </Button>
        )}
        {canReturn && (
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={busy}
            data-testid={`${testIdPrefix}-transfer-return`}
            onClick={() =>
              void run(() =>
                sourceSessionId
                  ? returnSessionHandoffTransferToSource(sourceSessionId, transfer.id, {
                      idempotency_key: `return-${transfer.id}`,
                    })
                  : returnBotHandoffTransferToSource(botId, transfer.id, {
                      idempotency_key: `return-${transfer.id}`,
                    }),
              )
            }
          >
            <Undo2Icon aria-hidden className="size-3" />
            Return to source
          </Button>
        )}
        {canConfirmIncomplete && (
          <Button
            type="button"
            size="sm"
            variant="destructive"
            disabled={busy || !confirmIncomplete}
            data-testid={`${testIdPrefix}-transfer-confirm`}
            onClick={() =>
              void run(() =>
                sourceSessionId
                  ? confirmSessionHandoffTransfer(sourceSessionId, transfer.id, {
                      idempotency_key: `confirm-${transfer.id}`,
                    })
                  : confirmBotHandoffTransfer(botId, transfer.id, {
                      idempotency_key: `confirm-${transfer.id}`,
                    }),
              )
            }
          >
            Continue with incomplete context
          </Button>
        )}
        {(transfer.status === "promoted" || transfer.status === "returned") && onClose && (
          <Button
            type="button"
            size="sm"
            variant="secondary"
            data-testid={`${testIdPrefix}-transfer-done`}
            onClick={onClose}
          >
            Done
          </Button>
        )}
      </div>
    </div>
  );
}
