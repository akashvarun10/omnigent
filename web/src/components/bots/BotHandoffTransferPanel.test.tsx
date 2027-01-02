import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { BotHandoffTransferPanel } from "./BotHandoffTransferPanel";
import type * as BotsApiModule from "@/lib/botsApi";
import type {
  BotHandoffTransfer,
  BotHandoffTransferResult,
  SessionHandoffTransferResult,
} from "@/lib/botsApi";

vi.mock("@/lib/botsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof BotsApiModule>()),
  verifyBotHandoffTransfer: vi.fn(),
  retryBotHandoffTransfer: vi.fn(),
  returnBotHandoffTransferToSource: vi.fn(),
  confirmBotHandoffTransfer: vi.fn(),
  verifySessionHandoffTransfer: vi.fn(),
  retrySessionHandoffTransfer: vi.fn(),
  returnSessionHandoffTransferToSource: vi.fn(),
  confirmSessionHandoffTransfer: vi.fn(),
}));

const botsApi = await import("@/lib/botsApi");

function transfer(overrides: Partial<BotHandoffTransfer> = {}): BotHandoffTransfer {
  return {
    id: "htr_1",
    bot_id: "bot_jarvis",
    kind: "runtime_switch",
    status: "mismatch",
    delivery_status: "accepted",
    delivery_receipt_id: "receipt_1",
    verification_status: "mismatch",
    source_session_id: "source",
    target_session_id: "target",
    source_revision: "revision",
    context_mode: "status",
    structured_transfer: {
      goal: "Ship the release",
      constraints: "",
      artifacts: [],
      next_step: "Continue",
      required_facts: ["Ship the release"],
      no_memory: false,
    },
    required_facts: ["Ship the release"],
    transfer_prompt: "prompt",
    receiver_summary: "I only got the transcript.",
    missing_facts: ["Ship the release"],
    confirmed_incomplete: false,
    error: "The receiver summary did not match the transferred facts.",
    created_at: 1,
    updated_at: 2,
    ...overrides,
  };
}

function renderPanel(
  value: BotHandoffTransfer,
  onResult = vi.fn(),
): { onResult: ReturnType<typeof vi.fn> } {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <BotHandoffTransferPanel
        botId="bot_jarvis"
        transfer={value}
        onResult={onResult}
        testIdPrefix="test"
      />
    </QueryClientProvider>,
  );
  return { onResult };
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("BotHandoffTransferPanel", () => {
  it("shows mismatch details and requires explicit confirmation for incomplete context", async () => {
    const result = {
      transfer: transfer({ status: "promoted", confirmed_incomplete: true }),
      transfer_status: "promoted",
    } as BotHandoffTransferResult;
    vi.mocked(botsApi.confirmBotHandoffTransfer).mockResolvedValue(result);
    const { onResult } = renderPanel(transfer());

    expect(screen.getByTestId("test-transfer-status")).toHaveTextContent(
      "Receiver summary missing required facts",
    );
    expect(screen.getByTestId("test-transfer-missing-facts")).toHaveTextContent("Ship the release");
    const confirmButton = screen.getByTestId("test-transfer-confirm");
    expect(confirmButton).toBeDisabled();
    fireEvent.click(screen.getByTestId("test-transfer-confirm-checkbox"));
    expect(confirmButton).not.toBeDisabled();
    fireEvent.click(confirmButton);
    await waitFor(() => expect(botsApi.confirmBotHandoffTransfer).toHaveBeenCalledOnce());
    expect(onResult).toHaveBeenCalledWith(result);
  });

  it("offers verify for a delivery receipt and retry/return controls", async () => {
    const delivered = transfer({
      status: "delivered",
      verification_status: "pending",
      missing_facts: [],
      error: null,
    });
    const retried = {
      transfer: transfer({ status: "delivered", updated_at: 3 }),
      transfer_status: "delivered",
    } as BotHandoffTransferResult;
    const returned = {
      transfer: transfer({ status: "returned" }),
      transfer_status: "returned",
    } as BotHandoffTransferResult;
    vi.mocked(botsApi.retryBotHandoffTransfer).mockResolvedValue(retried);
    vi.mocked(botsApi.returnBotHandoffTransferToSource).mockResolvedValue(returned);
    const { onResult } = renderPanel(delivered);

    expect(screen.getByTestId("test-transfer-delivery")).toHaveTextContent("accepted");
    fireEvent.click(screen.getByTestId("test-transfer-retry"));
    await waitFor(() => expect(botsApi.retryBotHandoffTransfer).toHaveBeenCalledOnce());
    fireEvent.click(screen.getByTestId("test-transfer-return"));
    await waitFor(() => expect(botsApi.returnBotHandoffTransferToSource).toHaveBeenCalledOnce());
    expect(onResult).toHaveBeenCalled();
  });

  it("routes actions through session handoff endpoints when a source session is set", async () => {
    const delivered = transfer({
      kind: "session_handoff",
      status: "delivered",
      verification_status: "pending",
      missing_facts: [],
      error: null,
    });
    const verified = {
      transfer: transfer({ kind: "session_handoff", status: "promoted" }),
      transfer_id: "htr_1",
      transfer_status: "promoted",
      session_id: "target",
      source_session_id: "source",
      handoff_prompt: "prompt",
      missing_facts: [],
      verified: true,
    } as SessionHandoffTransferResult;
    vi.mocked(botsApi.verifySessionHandoffTransfer).mockResolvedValue(verified);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const onResult = vi.fn();
    render(
      <QueryClientProvider client={client}>
        <BotHandoffTransferPanel
          botId=""
          sourceSessionId="source"
          transfer={delivered}
          onResult={onResult}
          testIdPrefix="session-test"
        />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByTestId("session-test-transfer-verify"));
    await waitFor(() =>
      expect(botsApi.verifySessionHandoffTransfer).toHaveBeenCalledWith("source", delivered.id),
    );
    expect(onResult).toHaveBeenCalledWith(verified);
  });
});
