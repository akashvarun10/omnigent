import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { ApprovalAction } from "@/lib/approvalsApi";
import type { Conversation } from "@/hooks/useConversations";
import { collectInboxItems } from "@/lib/inbox";
import * as approvalApi from "@/lib/approvalsApi";
import { resetLocalElicitationResolutionsForTests } from "@/lib/localElicitationResolutions";
import { ApprovalCard } from "@/components/blocks/ApprovalCard";
import { useChatStore } from "@/store/chatStore";
import { ApprovalActionDetails } from "./ApprovalActionDetails";
import { useApprovalVerdicts } from "./pendingApprovals";

vi.mock("@/lib/approvalsApi", async (importActual) => ({
  ...(await importActual<typeof approvalApi>()),
  decideApproval: vi.fn(),
}));

function action(overrides: Partial<ApprovalAction> = {}): ApprovalAction {
  const now = Math.floor(Date.now() / 1000);
  return {
    id: "eli_pay",
    elicitation_id: "eli_pay",
    session_id: "sess_1",
    status: "pending",
    connection: "connected",
    message: "Approve payment?",
    phase: "tool_call",
    policy_name: "payments",
    requester: {
      user_id: "alice@example.com",
      session_id: "sess_1",
      root_session_id: "sess_1",
      parent_session_id: null,
      turn_id: "turn_1",
      item_id: "item_1",
      link: "/c/sess_1#item_1",
    },
    bot: { agent_id: "agent_1", name: "Billing bot", harness: null },
    thread: {
      session_id: "sess_1",
      root_session_id: "sess_1",
      parent_session_id: null,
      title: "Billing thread",
      link: "/c/sess_1",
    },
    host: { host_id: null, runner_id: null, workspace: null, online: true },
    target: {
      kind: "payment",
      summary: "Pay USD 42.5 to vendor@example.com",
      amount: 42.5,
      currency: "USD",
      recipient: "vendor@example.com",
    },
    payload_digest: "a".repeat(64),
    risk: "critical",
    expires_at: now + 300,
    created_at: now,
    required_approver: "owner",
    ...overrides,
  };
}

function conversation(): Conversation {
  return {
    id: "sess_1",
    title: "Billing thread",
    updated_at: 1_700_000_000,
    created_at: 1_700_000_000,
    pending_elicitations_count: 1,
  } as Conversation;
}

const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>
);

afterEach(() => {
  cleanup();
  resetLocalElicitationResolutionsForTests();
  vi.mocked(approvalApi.decideApproval).mockReset();
  useChatStore.setState({ conversationId: null, blocks: [] });
});

describe("ApprovalActionDetails", () => {
  it("shows payment amount, recipient, expiry, risk and the source link", () => {
    render(<ApprovalActionDetails action={action()} />);
    const payment = screen.getByTestId("approval-target-payment");
    expect(payment).toHaveTextContent("42.5");
    expect(payment).toHaveTextContent("vendor@example.com");
    expect(screen.getByTestId("approval-action-details")).toHaveTextContent("critical risk");
    expect(screen.getByTestId("approval-action-details")).toHaveTextContent("owner");
    expect(screen.getByTestId("approval-action-source-link")).toHaveAttribute(
      "href",
      "/c/sess_1#item_1",
    );
  });

  it("shows a deletion list and a deployment diff", () => {
    const { rerender } = render(
      <ApprovalActionDetails
        action={action({
          target: { kind: "deletion", paths: ["/tmp/a", "/tmp/b"], summary: "Delete 2" },
        })}
      />,
    );
    expect(screen.getByTestId("approval-target-deletion")).toHaveTextContent("/tmp/a");
    expect(screen.getByTestId("approval-target-deletion")).toHaveTextContent("/tmp/b");

    rerender(
      <ApprovalActionDetails
        action={action({
          target: {
            kind: "deployment",
            environment: "production",
            service: "api",
            diff: "+ deploy api\n- old api",
          },
        })}
      />,
    );
    expect(screen.getByTestId("approval-target-deployment")).toHaveTextContent("+ deploy api");
  });

  it("shows expired and disconnected states clearly", () => {
    const now = Math.floor(Date.now() / 1000);
    render(
      <ApprovalActionDetails
        action={action({
          status: "expired",
          connection: "disconnected",
          expires_at: now - 5,
          host: { host_id: "host_1", runner_id: "runner_1", workspace: null, online: false },
        })}
      />,
    );
    expect(screen.getByTestId("approval-action-expiry")).toHaveTextContent("Expired");
    expect(screen.getByTestId("approval-action-disconnected")).toHaveTextContent(
      "Agent disconnected",
    );
  });
});

describe("ApprovalCard with a normalized action", () => {
  it("offers approve, deny and request changes and sends feedback", () => {
    const onSubmit = vi.fn();
    render(
      <ApprovalCard
        elicitationId="eli_pay"
        message="Approve payment?"
        phase="tool_call"
        policyName="payments"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        approvalAction={action()}
        onSubmit={onSubmit}
      />,
    );
    expect(screen.getByRole("button", { name: "Approve" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reject" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Request changes" }));
    fireEvent.change(screen.getByLabelText("Requested changes"), {
      target: { value: "Use the approved vendor" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send request" }));
    expect(onSubmit).toHaveBeenCalledWith("eli_pay", "decline", {
      request_changes: true,
      feedback: "Use the approved vendor",
    });
  });

  it("hides decision buttons for an expired action", () => {
    const now = Math.floor(Date.now() / 1000);
    render(
      <ApprovalCard
        elicitationId="eli_pay"
        message="Approve payment?"
        phase="tool_call"
        policyName="payments"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        approvalAction={action({ status: "expired", expires_at: now - 1 })}
      />,
    );
    expect(screen.getByTestId("approval-card")).toHaveAttribute("data-state", "expired");
    expect(screen.getByTestId("approval-expired-notice")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();
  });
});

describe("useApprovalVerdicts decision API path", () => {
  it("uses the atomic decision endpoint with the action digest", async () => {
    const items = collectInboxItems([
      {
        row: conversation(),
        pendingElicitations: [
          { elicitation_id: "eli_pay", params: { message: "Approve payment?", mode: "form" } },
        ],
      },
    ]);
    vi.mocked(approvalApi.decideApproval).mockResolvedValue({
      decision: null,
      pending_count: 0,
      expired_count: 0,
      revision: "r1",
      server_time: 1,
    });
    const { result } = (await import("@testing-library/react")).renderHook(
      () =>
        useApprovalVerdicts(items, "1", {
          actionFor: () => action(),
        }),
      { wrapper },
    );

    result.current.makeSubmit(items[0]!)("eli_pay", "accept");
    await waitFor(() =>
      expect(approvalApi.decideApproval).toHaveBeenCalledWith("sess_1", "eli_pay", {
        decision: "approve",
        expected_digest: "a".repeat(64),
      }),
    );
  });

  it("uses the approval metadata stamped on a snapshot event when the queue is unavailable", async () => {
    const items = collectInboxItems([
      {
        row: conversation(),
        pendingElicitations: [
          {
            elicitation_id: "eli_pay",
            approval: { session_id: "sess_1", payload_digest: "c".repeat(64) },
            params: { message: "Approve payment?", mode: "form" },
          },
        ],
      },
    ]);
    vi.mocked(approvalApi.decideApproval).mockResolvedValue({
      decision: null,
      pending_count: 0,
      expired_count: 0,
      revision: "r1",
      server_time: 1,
    });
    const { result } = (await import("@testing-library/react")).renderHook(
      () => useApprovalVerdicts(items, "1"),
      { wrapper },
    );
    result.current.makeSubmit(items[0]!)("eli_pay", "decline");
    await waitFor(() =>
      expect(approvalApi.decideApproval).toHaveBeenCalledWith("sess_1", "eli_pay", {
        decision: "deny",
        expected_digest: "c".repeat(64),
      }),
    );
  });

  it("sends request changes through the decision API with a comment", async () => {
    const items = collectInboxItems([
      {
        row: conversation(),
        pendingElicitations: [
          { elicitation_id: "eli_pay", params: { message: "Approve payment?", mode: "form" } },
        ],
      },
    ]);
    vi.mocked(approvalApi.decideApproval).mockResolvedValue({
      decision: null,
      pending_count: 0,
      expired_count: 0,
      revision: "r1",
      server_time: 1,
    });
    const { result } = (await import("@testing-library/react")).renderHook(
      () =>
        useApprovalVerdicts(items, "1", {
          actionFor: () => action(),
        }),
      { wrapper },
    );
    result.current.makeSubmit(items[0]!)("eli_pay", "decline", {
      request_changes: true,
      feedback: "Split this payment",
    });
    await waitFor(() =>
      expect(approvalApi.decideApproval).toHaveBeenCalledWith("sess_1", "eli_pay", {
        decision: "request_changes",
        comment: "Split this payment",
        expected_digest: "a".repeat(64),
      }),
    );
  });
});

describe("ApprovalCard decision endpoint path", () => {
  it("posts approve and request-changes through the digest-bound decision API", async () => {
    useChatStore.setState({ conversationId: "sess_1", blocks: [] });
    vi.mocked(approvalApi.decideApproval).mockResolvedValue({
      decision: null,
      pending_count: 0,
      expired_count: 0,
      revision: "r1",
      server_time: 1,
    });
    const { unmount } = render(
      <ApprovalCard
        elicitationId="eli_pay"
        message="Approve payment?"
        phase="tool_call"
        policyName="payments"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        approvalBinding={{ session_id: "sess_1", payload_digest: "b".repeat(64) }}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() =>
      expect(approvalApi.decideApproval).toHaveBeenCalledWith("sess_1", "eli_pay", {
        decision: "approve",
        expected_digest: "b".repeat(64),
      }),
    );
    unmount();

    vi.mocked(approvalApi.decideApproval).mockClear();
    render(
      <ApprovalCard
        elicitationId="eli_pay"
        message="Approve payment?"
        phase="tool_call"
        policyName="payments"
        contentPreview=""
        requestedSchema={{}}
        status="pending"
        response={null}
        approvalBinding={{ session_id: "sess_1", payload_digest: "b".repeat(64) }}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Request changes" }));
    fireEvent.change(screen.getByLabelText("Requested changes"), {
      target: { value: "Choose another recipient" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send request" }));
    await waitFor(() =>
      expect(approvalApi.decideApproval).toHaveBeenCalledWith("sess_1", "eli_pay", {
        decision: "request_changes",
        comment: "Choose another recipient",
        expected_digest: "b".repeat(64),
      }),
    );
  });
});
