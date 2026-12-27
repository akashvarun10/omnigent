import { describe, expect, it } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import { statusBucket } from "./sidebarNav";
import {
  groupRowsByKanbanStatus,
  isKanbanLaneExpandedByDefault,
  SIDEBAR_KANBAN_BUCKETS,
} from "./sidebarKanbanGroups";

function makeConversation(overrides: Partial<Conversation> & { id: string }): Conversation {
  return {
    title: overrides.id,
    status: "idle",
    created_at: 1000,
    updated_at: 1000,
    ...overrides,
  } as Conversation;
}

describe("groupRowsByKanbanStatus", () => {
  it("groups rows in Kanban priority order and omits empty lanes", () => {
    const doneOld = makeConversation({ id: "done-1", status: "idle" });
    const working = makeConversation({ id: "work-1", status: "running" });
    const attention = makeConversation({
      id: "attn-1",
      status: "running",
      pending_elicitations_count: 1,
    });
    const doneNew = makeConversation({ id: "done-2", status: "idle" });

    const groups = groupRowsByKanbanStatus([doneOld, working, attention, doneNew], (row) =>
      statusBucket(row, false, false),
    );

    expect(groups.map((g) => [g.bucket, g.count, g.rows.map((r) => r.id)])).toEqual([
      ["Needs attention", 1, ["attn-1"]],
      ["Working", 1, ["work-1"]],
      ["Done", 2, ["done-1", "done-2"]],
    ]);
  });

  it("keeps nested family members glued to their representative head's bucket and excludes them from top-level count", () => {
    const head = makeConversation({
      id: "head-1",
      status: "running",
      family: { id: "fam-1" } as Conversation["family"],
    });
    const child = makeConversation({
      id: "child-1",
      status: "idle",
      parent_session_id: "head-1",
      family: { id: "fam-1" } as Conversation["family"],
    });
    const soloDone = makeConversation({ id: "solo-done", status: "idle" });

    const groups = groupRowsByKanbanStatus([head, child, soloDone], (row) =>
      statusBucket(row, false, false),
    );

    expect(groups.map((g) => [g.bucket, g.count, g.rows.map((r) => r.id)])).toEqual([
      ["Working", 1, ["head-1", "child-1"]],
      ["Done", 1, ["solo-done"]],
    ]);
  });

  it("supports Unread and Draft lanes in canonical order", () => {
    const unread = makeConversation({ id: "unread-1", status: "idle" });
    const draft = makeConversation({ id: "draft-1", status: "idle" });
    const done = makeConversation({ id: "done-1", status: "idle" });

    const groups = groupRowsByKanbanStatus([done, draft, unread], (row) =>
      statusBucket(row, row.id === "unread-1", row.id === "draft-1"),
    );

    expect(groups.map((g) => g.bucket)).toEqual(["Unread", "Draft", "Done"]);
    expect(SIDEBAR_KANBAN_BUCKETS).toEqual([
      "Needs attention",
      "Working",
      "Unread",
      "Draft",
      "Done",
    ]);
  });

  it("returns an empty array for no rows", () => {
    expect(groupRowsByKanbanStatus([], () => "Done")).toEqual([]);
  });

  it("expands only Needs attention and Working by default and collapses Done, Unread, and Draft", () => {
    expect(isKanbanLaneExpandedByDefault("Needs attention")).toBe(true);
    expect(isKanbanLaneExpandedByDefault("Working")).toBe(true);
    expect(isKanbanLaneExpandedByDefault("Unread")).toBe(false);
    expect(isKanbanLaneExpandedByDefault("Draft")).toBe(false);
    expect(isKanbanLaneExpandedByDefault("Done")).toBe(false);
  });
});
