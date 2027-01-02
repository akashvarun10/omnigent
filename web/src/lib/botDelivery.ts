import { launchRunner, postEvent } from "@/lib/sessionsApi";
import { getSessionDraft, setSessionDraft } from "@/lib/sessionDrafts";

export async function deliverBotInput(
  sessionId: string,
  session: { host_id?: string | null; runner_id?: string | null; workspace?: string | null },
  prompt?: string,
) {
  try {
    if (session.host_id && !session.runner_id) {
      if (!session.workspace) throw new Error("Choose a workspace before starting the runner.");
      await launchRunner(session.host_id, sessionId, session.workspace);
    }
    if (!prompt) return;
    const delivery = await postEvent(
      sessionId,
      { type: "message", data: { role: "user", content: [{ type: "input_text", text: prompt }] } },
      { holdWhenHostOffline: true },
    );
    if (delivery.rejected || delivery.denied) {
      throw new Error(delivery.reason || "The runner declined the message.");
    }
  } catch (error) {
    const reason = error instanceof Error ? error.message : "Runner unavailable.";
    if (!prompt) throw error;
    saveBotDraft(sessionId, prompt);
    throw new Error(
      "Delivery unconfirmed. Check the thread before resending the saved draft. " + reason,
      { cause: error },
    );
  }
}

export function saveBotDraft(sessionId: string, prompt: string) {
  const draft = getSessionDraft(sessionId);
  if (draft?.text === prompt || draft?.text.startsWith(prompt + "\n\n")) return;
  setSessionDraft(sessionId, {
    files: [],
    ...draft,
    text: draft?.text ? prompt + "\n\n" + draft.text : prompt,
  });
}

export async function launchBotRunner(
  sessionId: string,
  session: { host_id?: string | null; runner_id?: string | null; workspace?: string | null },
) {
  if (session.host_id && !session.runner_id) {
    if (!session.workspace) throw new Error("Choose a workspace before starting the runner.");
    await launchRunner(session.host_id, sessionId, session.workspace);
  }
}
