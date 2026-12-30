import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { authenticatedFetchMock } = vi.hoisted(() => ({
  authenticatedFetchMock: vi.fn<typeof fetch>(),
}));

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: authenticatedFetchMock,
}));

import { WorktreeCheckpointButton, type WorktreeCheckpoint } from "./WorktreeCheckpointButton";

const SAMPLE_CHECKPOINT: WorktreeCheckpoint = {
  id: "1735400000000-deadbeef",
  session_id: "sess-1",
  sha: "deadbeef1234567890abcdef1234567890abcdef",
  short_sha: "deadbee",
  label: "Before Turbo",
  created_at_ms: 1735400000000,
  ref: "refs/omnigent/checkpoints/sess-1/1735400000000-deadbeef",
};

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("WorktreeCheckpointButton", () => {
  const fetchMock = authenticatedFetchMock;

  beforeEach(() => {
    fetchMock.mockReset();
  });

  it("shows empty state and accurate subtitle when no checkpoints are saved", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ checkpoints: [] }));
    render(<WorktreeCheckpointButton sessionId="sess-1" />);

    fireEvent.click(screen.getByTestId("worktree-checkpoints-trigger"));

    expect(await screen.findByText("No checkpoints saved yet.")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Restores modified/deleted files from hidden Git refs; newly created files are kept.",
      ),
    ).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/sessions/sess-1/checkpoints",
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
  });

  it("aborts in-flight checkpoint fetch on unmount", () => {
    let capturedSignal: AbortSignal | undefined;
    fetchMock.mockImplementationOnce((_input, init) => {
      capturedSignal = init?.signal ?? undefined;
      return new Promise(() => {});
    });

    const { unmount } = render(<WorktreeCheckpointButton sessionId="sess-1" />);
    fireEvent.click(screen.getByTestId("worktree-checkpoints-trigger"));

    expect(capturedSignal).toBeDefined();
    expect(capturedSignal?.aborted).toBe(false);

    unmount();
    expect(capturedSignal?.aborted).toBe(true);
  });

  it("lists saved checkpoints, restores one on click, and shows confirmation", async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse({ checkpoints: [SAMPLE_CHECKPOINT] }))
      .mockResolvedValueOnce(jsonResponse(SAMPLE_CHECKPOINT));

    render(<WorktreeCheckpointButton sessionId="sess-1" />);
    fireEvent.click(screen.getByTestId("worktree-checkpoints-trigger"));

    expect(await screen.findByText("Before Turbo")).toBeInTheDocument();
    expect(screen.getByText("deadbee")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Restore" }));

    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(
        "/v1/sessions/sess-1/checkpoints/1735400000000-deadbeef/restore",
        {
          method: "POST",
          retryRateLimited: true,
          replaces: "session:sess-1:checkpoint",
        },
      );
    });
    expect(await screen.findByText("Restored deadbee")).toBeInTheDocument();
  });

  it("saves a new checkpoint with a label and displays it", async () => {
    const saved: WorktreeCheckpoint = {
      ...SAMPLE_CHECKPOINT,
      id: "1735400005000-cafebabe",
      short_sha: "cafebab",
      label: "Pre-refactor",
    };
    fetchMock
      .mockResolvedValueOnce(jsonResponse({ checkpoints: [] }))
      .mockResolvedValueOnce(jsonResponse(saved, 201));

    render(<WorktreeCheckpointButton sessionId="sess-1" />);
    fireEvent.click(screen.getByTestId("worktree-checkpoints-trigger"));

    await screen.findByText("No checkpoints saved yet.");

    fireEvent.change(screen.getByLabelText("Checkpoint label"), {
      target: { value: "Pre-refactor" },
    });
    fireEvent.click(screen.getByTestId("worktree-checkpoint-save"));

    expect(await screen.findByText("Pre-refactor")).toBeInTheDocument();
    expect(screen.getByText("cafebab")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith("/v1/sessions/sess-1/checkpoints", {
      method: "POST",
      retryRateLimited: true,
      replaces: "session:sess-1:checkpoint",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ label: "Pre-refactor" }),
    });
  });

  it("shows a friendly hint when workspace is not a git repo", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ error: { message: "Workspace is not a git repository" } }, 400),
    );

    render(<WorktreeCheckpointButton sessionId="sess-1" />);
    fireEvent.click(screen.getByTestId("worktree-checkpoints-trigger"));

    expect(
      await screen.findByText("Checkpoints require a Git repository workspace."),
    ).toBeInTheDocument();
  });
});
