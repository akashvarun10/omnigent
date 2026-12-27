import { describe, expect, it } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import {
  DEFAULT_AUTOMATION_PROJECT,
  SCHEDULED_TASK_LAUNCH_LABEL_KEY,
} from "@/lib/automationSessions";
import { MUTED_LABEL_KEY } from "@/lib/sessionMute";
import { statusBucket, type StatusBucket } from "@/shell/sidebarNav";
import {
  boardHarnessOptions,
  cardHarnesses,
  explicitSessionHarnessLabel,
  filterKanbanCards,
  kanbanColumns,
  kanbanDropAction,
  nestedAttentionLabel,
  ORCHESTRATED_BY_LABEL_KEY,
  ORCHESTRATOR_TITLE_LABEL_KEY,
  projectBoardRows,
  ROLE_LABEL_KEY,
  sessionHarnessLabel,
  sessionOrchestrationInfo,
  sessionRoleLabel,
  takeArrivals,
} from "./projectKanban";

const family = { id: "family", representative_id: "parent", pinned: false };
const row = (id: string, created_at: number, inFamily = false) =>
  ({ id, created_at, ...(inFamily ? { family } : {}) }) as Conversation;

describe("project kanban", () => {
  it("lists one card per family in its most urgent member's column, in row order", () => {
    const rows = [
      row("done_a", 1),
      row("parent", 2, true),
      row("unread", 3),
      row("nested", 4, true),
      row("done_b", 5),
    ];
    const column: Record<string, StatusBucket> = {
      done_a: "Done",
      parent: "Done",
      unread: "Unread",
      nested: "Needs attention",
      done_b: "Done",
    };
    const columns = kanbanColumns(rows, (conversation) => column[conversation.id]);

    const ids = (bucket: StatusBucket) =>
      columns.get(bucket)!.map((card) => card.members.map((member) => member.id));
    expect([...columns.keys()]).toEqual(["Draft", "Needs attention", "Working", "Unread", "Done"]);
    expect(ids("Needs attention")).toEqual([["parent", "nested"]]);
    expect(columns.get("Needs attention")![0].conversation.id).toBe("parent");
    expect(ids("Unread")).toEqual([["unread"]]);
    expect(ids("Working")).toEqual([]);
    expect(ids("Done")).toEqual([["done_a"], ["done_b"]]);
  });

  it("gives every nested session its own card in its own column with nestedCards", () => {
    const rows = [
      row("parent", 1, true),
      row("failed", 2, true),
      row("working", 3, true),
      row("lone", 4),
    ];
    const column: Record<string, StatusBucket> = {
      parent: "Done",
      failed: "Needs attention",
      working: "Working",
      lone: "Unread",
    };
    const parent = { ...rows[0], title: "Review PRs" };
    const columns = kanbanColumns([parent, ...rows.slice(1)], (c) => column[c.id], {
      nestedCards: true,
    });
    const cards = (bucket: StatusBucket) =>
      columns.get(bucket)!.map((card) => ({
        id: card.conversation.id,
        members: card.members.map((member) => member.id),
        familyHeadLabel: card.familyHeadLabel,
        attention: card.attentionMembers.length,
      }));
    expect(cards("Done")).toEqual([
      { id: "parent", members: ["parent"], familyHeadLabel: undefined, attention: 0 },
    ]);
    expect(cards("Needs attention")).toEqual([
      { id: "failed", members: ["failed"], familyHeadLabel: "Review PRs", attention: 0 },
    ]);
    expect(cards("Working")).toEqual([
      { id: "working", members: ["working"], familyHeadLabel: "Review PRs", attention: 0 },
    ]);
    expect(cards("Unread")).toEqual([
      { id: "lone", members: ["lone"], familyHeadLabel: undefined, attention: 0 },
    ]);
    expect(columns.get("Needs attention")![0].column).toBe("Needs attention");
  });

  it("names an unloaded family head from its representative title", () => {
    const unloaded = { id: "family", representative_id: "gone", pinned: false };
    const nested = (id: string, created_at: number, representative_title?: string) =>
      ({ id, created_at, family: { ...unloaded, representative_title } }) as Conversation;
    const labels = (...rows: Conversation[]) =>
      [...kanbanColumns(rows, () => "Done", { nestedCards: true }).values()]
        .flat()
        .map((card) => card.familyHeadLabel);
    expect(labels(nested("a", 1, "Automation job"), nested("b", 2, "Automation job"))).toEqual([
      "Automation job",
      "Automation job",
    ]);
    // Without a title, a nested card names no head rather than one of its siblings.
    expect(labels(nested("a", 1), nested("b", 2))).toEqual([undefined, undefined]);
    // A family without a representative is headed by its earliest loaded session.
    const leaderless = { id: "family", representative_id: null, pinned: false };
    const first = { id: "first", title: "First", created_at: 1, family: leaderless };
    const second = { id: "second", created_at: 2, family: leaderless };
    expect(labels(first as Conversation, second as Conversation)).toEqual([undefined, "First"]);
  });

  it("drops a nested failure older than the family's latest activity", () => {
    const member = (id: string, fields: Partial<Conversation>) =>
      ({
        ...row(id, 1, true),
        labels: { "omnigent.last_task_error_at": String(fields.updated_at) },
        ...fields,
      }) as Conversation;
    const columnOf = (c: Conversation): StatusBucket =>
      c.status === "failed" || (c.pending_elicitations_count ?? 0) > 0 ? "Needs attention" : "Done";
    const cardOf = (...members: Conversation[]) =>
      [...kanbanColumns(members, columnOf).values()].flat()[0];

    const parent = member("parent", { status: "idle", updated_at: 200 });
    const staleFailure = member("failed", { status: "failed", updated_at: 100 });
    const stale = cardOf(parent, staleFailure);
    expect(stale.column).toBe("Done");
    expect(stale.attentionMembers).toEqual([]);

    const freshFailure = member("failed", { status: "failed", updated_at: 300 });
    const fresh = cardOf(parent, freshFailure);
    expect(fresh.column).toBe("Needs attention");
    expect(fresh.attentionMembers).toEqual([freshFailure]);
    expect(nestedAttentionLabel(fresh)).toBe("1 failed");

    // The worker last spoke at T100, the head at T150, then recovery failed at T200.
    const silentFailure = member("failed", {
      status: "failed",
      updated_at: 100,
      labels: { "omnigent.last_task_error_at": "200" },
    });
    const beforeFailure = member("parent", { status: "idle", updated_at: 150 });
    expect(cardOf(beforeFailure, silentFailure).attentionMembers).toEqual([silentFailure]);
    const afterFailure = member("parent", { status: "idle", updated_at: 250 });
    expect(cardOf(afterFailure, silentFailure).column).toBe("Done");

    for (const timestamp of [undefined, "", "invalid", "0", "-1", "Infinity"]) {
      const unknownFailure = member("failed", {
        status: "failed",
        updated_at: 100,
        labels: timestamp === undefined ? {} : { "omnigent.last_task_error_at": timestamp },
      });
      expect(cardOf(afterFailure, unknownFailure).attentionMembers).toEqual([unknownFailure]);
    }

    // An outstanding approval rolls up however old it is.
    const asking = member("asking", {
      status: "idle",
      pending_elicitations_count: 1,
      updated_at: 1,
    });
    const approval = cardOf(parent, asking);
    expect(approval.column).toBe("Needs attention");
    expect(nestedAttentionLabel(approval)).toBe("1 needs attention");
  });

  it("counts only fresh nested failures, ties included, and approvals on failed members", () => {
    const member = (id: string, fields: Partial<Conversation>) =>
      ({
        ...row(id, 1, true),
        labels: { "omnigent.last_task_error_at": String(fields.updated_at) },
        ...fields,
      }) as Conversation;
    const columnOf = (c: Conversation): StatusBucket =>
      c.status === "failed" || (c.pending_elicitations_count ?? 0) > 0 ? "Needs attention" : "Done";
    const cardOf = (...members: Conversation[]) =>
      [...kanbanColumns(members, columnOf).values()].flat()[0];
    const parent = member("parent", { status: "idle", updated_at: 100 });

    const older = member("older", { status: "failed", updated_at: 50 });
    const newer = member("newer", { status: "failed", updated_at: 150 });
    expect(cardOf(parent, older, newer).attentionMembers.map((m) => m.id)).toEqual(["newer"]);
    const activeSibling = member("sibling", { status: "idle", updated_at: 200 });
    const superseded = cardOf(parent, newer, activeSibling);
    expect(superseded.column).toBe("Done");
    expect(superseded.attentionMembers).toEqual([]);

    const tied = member("tied", { status: "failed", updated_at: 100 });
    expect(cardOf(parent, tied).column).toBe("Needs attention");

    const askingFailed = member("asking", {
      status: "failed",
      pending_elicitations_count: 1,
      updated_at: 1,
    });
    const asking = cardOf(parent, askingFailed);
    expect(asking.column).toBe("Needs attention");
    expect(nestedAttentionLabel(asking)).toBe("1 needs attention");
  });

  it("still rolls up an older nested turn parked on a terminal prompt, and a lone head", () => {
    const columnOf = (c: Conversation) => statusBucket(c, false, false);
    const parent = { ...row("parent", 1, true), status: "idle", updated_at: 200 } as Conversation;
    const parked = {
      ...row("parked", 2, true),
      status: "running",
      blocked_on: "permission prompt",
      updated_at: 100,
    } as Conversation;
    const [card] = kanbanColumns([parent, parked], columnOf).get("Needs attention")!;
    expect(card.attentionMembers).toEqual([parked]);
    expect(nestedAttentionLabel(card)).toBe("1 needs attention");

    const lone = { ...row("parent", 1, true), status: "failed", updated_at: 1 } as Conversation;
    const [head] = kanbanColumns([lone], columnOf).get("Needs attention")!;
    expect(head.members).toEqual([lone]);
    expect(nestedAttentionLabel(head)).toBeNull();
  });

  it("keeps a failed head in Needs attention without a nested note", () => {
    const failedHead = {
      ...row("parent", 1, true),
      status: "failed",
      updated_at: 100,
    } as Conversation;
    const newer = { ...row("nested", 2, true), status: "idle", updated_at: 200 } as Conversation;
    const columnOf = (c: Conversation): StatusBucket =>
      c.status === "failed" ? "Needs attention" : "Done";
    const [card] = kanbanColumns([failedHead, newer], columnOf).get("Needs attention")!;
    expect(card.conversation.id).toBe("parent");
    expect(nestedAttentionLabel(card)).toBeNull();
  });

  it("moves cards only between Unread and Done", () => {
    const card = (column: StatusBucket) => ({
      conversation: row("a", 1),
      members: [],
      column,
      attentionMembers: [],
    });
    expect(kanbanDropAction(card("Unread"), "Done")).toBe("mark_read");
    expect(kanbanDropAction(card("Done"), "Unread")).toBe("mark_unread");
    expect(kanbanDropAction(card("Unread"), "Working")).toBeNull();
    expect(kanbanDropAction(card("Done"), "Draft")).toBeNull();
    expect(kanbanDropAction(card("Needs attention"), "Done")).toBeNull();
  });

  it("never drops a muted session into Unread", () => {
    const muted = { ...row("a", 1), labels: { [MUTED_LABEL_KEY]: "1" } } as Conversation;
    expect(
      kanbanDropAction(
        { conversation: muted, members: [muted], column: "Done", attentionMembers: [] },
        "Unread",
      ),
    ).toBeNull();
    // Clearing unread output stays available.
    expect(
      kanbanDropAction(
        { conversation: muted, members: [muted], column: "Unread", attentionMembers: [] },
        "Done",
      ),
    ).toBe("mark_read");
  });

  it("keeps cards with any session matching the search, ignoring case and padding", () => {
    const titled = (id: string, title: string) => ({ id, title }) as Conversation;
    const card = (...members: Conversation[]) => ({
      conversation: members[0],
      members,
      column: "Done" as const,
      attentionMembers: [],
    });
    const lone = card(titled("a", "Fix login bug"));
    const withNested = card(titled("b", "Refactor"), titled("c", "Add LOGIN test"));
    const unrelated = card(titled("d", "Update docs"));
    const cards = [lone, withNested, unrelated];

    expect(filterKanbanCards(cards, "  login ")).toEqual([lone, withNested]);
    expect(filterKanbanCards(cards, "missing")).toEqual([]);
    expect(filterKanbanCards(cards, " ")).toEqual(cards);
  });

  it("adds runs shared with the viewer to the default automation board only", () => {
    const session = (id: string, fields: Partial<Conversation>) =>
      ({ id, created_at: 1, owner: "viewer", ...fields }) as Conversation;
    const own = session("own", { project_id: "automation" });
    const ownArchived = session("own_archived", { project_id: "automation", archived: true });
    const sharedRun = session("shared_run", {
      owner: "teammate",
      labels: { [SCHEDULED_TASK_LAUNCH_LABEL_KEY]: "task" },
    });
    const sharedChat = session("shared_chat", { owner: "teammate" });
    const automation = { id: "automation", name: DEFAULT_AUTOMATION_PROJECT };
    const ids = (rows: Conversation[]) => rows.map((conversation) => conversation.id);

    expect(
      ids(projectBoardRows([own, ownArchived], [own, sharedRun, sharedChat], automation, "viewer")),
    ).toEqual(["own", "shared_run"]);
    expect(
      ids(projectBoardRows([], [sharedRun], { id: "other", name: "Other project" }, "viewer")),
    ).toEqual([]);
  });

  it("reports only newly created rows as arrivals, once each", () => {
    const known = new Set(["seen"]);
    const rows = [row("seen", 990), row("new", 990), row("paged_in", 100)];
    expect(takeArrivals(rows, known, 1000)).toEqual(["new"]);
    expect(known).toEqual(new Set(["seen", "new", "paged_in"]));
    expect(takeArrivals(rows, known, 1000)).toEqual([]);
  });

  it("resolves human-readable harness labels from wrapper, subagent wrapper, harness, or agent", () => {
    expect(
      sessionHarnessLabel({
        id: "a",
        labels: { "omnigent.wrapper": "claude-code-native-ui" },
      } as unknown as Conversation),
    ).toBe("Claude Code");
    expect(
      sessionHarnessLabel({
        id: "b",
        labels: { "omnigent.wrapper": "codex-native-ui-subagent" },
      } as unknown as Conversation),
    ).toBe("Codex");
    expect(sessionHarnessLabel({ id: "c", harness: "cursor" } as Conversation)).toBe("Cursor");
    expect(sessionHarnessLabel({ id: "d", harness: "pi" } as Conversation)).toBe("Pi");
    expect(sessionHarnessLabel({ id: "e", agent_name: "polly" } as Conversation)).toBe("Polly");
    expect(explicitSessionHarnessLabel({ id: "f" } as Conversation)).toBeNull();
    expect(sessionHarnessLabel({ id: "f" } as Conversation)).toBe("Other");
  });

  it("parses role and orchestration labels cleanly", () => {
    expect(
      sessionRoleLabel({
        id: "a",
        labels: { [ROLE_LABEL_KEY]: "orchestrator" },
      } as unknown as Conversation),
    ).toBe("Orchestrator");
    expect(
      sessionRoleLabel({
        id: "b",
        labels: { [ROLE_LABEL_KEY]: "code-reviewer" },
      } as unknown as Conversation),
    ).toBe("Code Reviewer");
    expect(sessionRoleLabel({ id: "c", labels: { [ROLE_LABEL_KEY]: "  " } } as unknown as Conversation)).toBeNull();
    expect(sessionRoleLabel({ id: "d" } as Conversation)).toBeNull();

    expect(
      sessionOrchestrationInfo({
        id: "a",
        labels: {
          [ORCHESTRATED_BY_LABEL_KEY]: "orch_1",
          [ORCHESTRATOR_TITLE_LABEL_KEY]: "Ship v2",
        },
      } as unknown as Conversation),
    ).toEqual({ orchestratorId: "orch_1", orchestratorTitle: "Ship v2" });
    expect(
      sessionOrchestrationInfo({
        id: "b",
        labels: { [ORCHESTRATED_BY_LABEL_KEY]: "orch_2" },
      } as unknown as Conversation),
    ).toEqual({ orchestratorId: "orch_2", orchestratorTitle: null });
    expect(sessionOrchestrationInfo({ id: "c" } as Conversation)).toBeNull();
  });

  it("lists distinct harnesses on a card head-first and orders board harness options canonically", () => {
    const claudeHead = {
      id: "head",
      labels: { "omnigent.wrapper": "claude-code-native-ui" },
    } as unknown as Conversation;
    const claudeChild = {
      id: "c2",
      labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
    } as unknown as Conversation;
    const codexChild = { id: "c3", harness: "codex-native" } as Conversation;
    const piLone = { id: "pi", harness: "pi" } as Conversation;
    const familyCard = {
      conversation: claudeHead,
      members: [claudeHead, claudeChild, codexChild],
      column: "Working" as const,
      attentionMembers: [],
    };
    const piCard = {
      conversation: piLone,
      members: [piLone],
      column: "Done" as const,
      attentionMembers: [],
    };

    expect(cardHarnesses(familyCard).map((entry) => ({ label: entry.label, isHead: entry.isHead }))).toEqual([
      { label: "Claude Code", isHead: true },
      { label: "Codex", isHead: false },
    ]);

    const options = boardHarnessOptions([piCard, familyCard]);
    expect(options.map((option) => ({ label: option.label, count: option.count }))).toEqual([
      { label: "Claude Code", count: 1 },
      { label: "Codex", count: 1 },
      { label: "Pi", count: 1 },
    ]);

    // When countedCards is narrowed by search, all board harnesses remain listed with updated counts.
    const narrowed = boardHarnessOptions([piCard, familyCard], [piCard]);
    expect(narrowed.map((option) => ({ label: option.label, count: option.count }))).toEqual([
      { label: "Claude Code", count: 0 },
      { label: "Codex", count: 0 },
      { label: "Pi", count: 1 },
    ]);
  });

  it("surfaces harness names in nestedAttentionLabel and falls back cleanly for many harnesses", () => {
    const head = {
      ...row("head", 1, true),
      labels: { "omnigent.wrapper": "claude-code-native-ui" },
      status: "idle",
      updated_at: 100,
    } as Conversation;
    const mkAttention = (id: string, fields: Partial<Conversation>) =>
      ({ ...row(id, 2, true), updated_at: 200, ...fields }) as Conversation;
    const cardWith = (...attentionMembers: Conversation[]) => ({
      conversation: head,
      members: [head, ...attentionMembers],
      column: "Needs attention" as const,
      attentionMembers,
    });

    expect(
      nestedAttentionLabel(
        cardWith(mkAttention("a", { harness: "codex-native", status: "running", pending_elicitations_count: 1 })),
      ),
    ).toBe("Codex needs attention");
    expect(
      nestedAttentionLabel(cardWith(mkAttention("a", { harness: "codex-native", status: "failed" }))),
    ).toBe("Codex failed");
    expect(
      nestedAttentionLabel(
        cardWith(
          mkAttention("a", { harness: "codex-native", status: "running", pending_elicitations_count: 1 }),
          mkAttention("b", { harness: "codex", status: "running", pending_elicitations_count: 1 }),
        ),
      ),
    ).toBe("2 Codex need attention");
    expect(
      nestedAttentionLabel(
        cardWith(
          mkAttention("a", { harness: "codex-native", status: "failed" }),
          mkAttention("b", { harness: "cursor", status: "failed" }),
        ),
      ),
    ).toBe("Codex, Cursor failed");
    expect(
      nestedAttentionLabel(
        cardWith(
          mkAttention("a", { harness: "codex-native", status: "running", pending_elicitations_count: 1 }),
          mkAttention("b", { harness: "codex", status: "running", pending_elicitations_count: 1 }),
          mkAttention("c", { harness: "cursor", status: "running", pending_elicitations_count: 1 }),
        ),
      ),
    ).toBe("3 need attention (Codex, Cursor)");
    expect(
      nestedAttentionLabel(
        cardWith(
          mkAttention("a", { harness: "codex-native", status: "running", pending_elicitations_count: 1 }),
          mkAttention("b", { harness: "cursor", status: "running", pending_elicitations_count: 1 }),
          mkAttention("c", { harness: "pi", status: "running", pending_elicitations_count: 1 }),
        ),
      ),
    ).toBe("3 need attention");
  });

  it("composes harness filter with search query, matching nested member harnesses", () => {
    const claudeHead = {
      id: "a",
      title: "Orchestrate auth",
      labels: { "omnigent.wrapper": "claude-code-native-ui" },
    } as unknown as Conversation;
    const codexChild = {
      id: "b",
      title: "Write auth tests",
      harness: "codex-native",
    } as Conversation;
    const cursorLone = {
      id: "c",
      title: "Fix auth styles",
      harness: "cursor",
    } as Conversation;
    const familyCard = {
      conversation: claudeHead,
      members: [claudeHead, codexChild],
      column: "Working" as const,
      attentionMembers: [],
    };
    const cursorCard = {
      conversation: cursorLone,
      members: [cursorLone],
      column: "Done" as const,
      attentionMembers: [],
    };

    expect(filterKanbanCards([familyCard, cursorCard], "", "Codex")).toEqual([familyCard]);
    expect(filterKanbanCards([familyCard, cursorCard], "styles", "Codex")).toEqual([]);
    expect(filterKanbanCards([familyCard, cursorCard], "auth", "Cursor")).toEqual([cursorCard]);
  });
});
