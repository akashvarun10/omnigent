import { expect, it, vi } from "vitest";
import { deliverBotInput } from "./botDelivery";
import { getSessionDraft } from "./sessionDrafts";

const { launchRunner, postEvent } = vi.hoisted(() => ({
  launchRunner: vi.fn(),
  postEvent: vi.fn(),
}));
vi.mock("@/lib/sessionsApi", () => ({ launchRunner, postEvent }));

it("waits for binding before delivering context", async () => {
  let resolve!: () => void;
  launchRunner.mockReturnValueOnce(
    new Promise<void>((r) => {
      resolve = r;
    }),
  );
  postEvent.mockResolvedValueOnce({});
  const pending = deliverBotInput("new", { host_id: "h", workspace: "/repo" }, "resume");
  expect(postEvent).not.toHaveBeenCalled();
  resolve();
  await pending;
  expect(postEvent).toHaveBeenCalledTimes(1);
});
it("preserves a rejected prompt without relaunching a bound runner", async () => {
  launchRunner.mockClear();
  postEvent.mockResolvedValueOnce({ rejected: true, reason: "Unavailable" });
  await expect(
    deliverBotInput("bound", { host_id: "h", runner_id: "runner" }, "recover"),
  ).rejects.toThrow("Unavailable");
  expect(launchRunner).not.toHaveBeenCalled();
  expect(getSessionDraft("bound")?.text).toBe("recover");
});
it("never posts after launch failure", async () => {
  postEvent.mockClear();
  launchRunner.mockRejectedValueOnce(new Error("offline"));
  await expect(
    deliverBotInput("failed", { host_id: "h", workspace: "/repo" }, "draft"),
  ).rejects.toThrow("offline");
  expect(postEvent).not.toHaveBeenCalled();
  expect(getSessionDraft("failed")?.text).toBe("draft");
});
