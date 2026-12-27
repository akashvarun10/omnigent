// Kanban-style status segregation for sidebar thread lists (both inside
// project folders and in the outside-project Sessions list).

import type { ChildSessionInfo } from "@/hooks/useChildSessions";
import type { Conversation } from "@/hooks/useConversations";
import type { StatusBucket } from "./sidebarNav";

/** Adapt a ChildSessionInfo from useChildSessions into a Conversation-like object for harness/status/location rendering. */
export function childSessionAsConversation(
  child: ChildSessionInfo,
  parent: Pick<Conversation, "host_id">,
): Conversation {
  const failed = child.current_task_status === "failed" || Boolean(child.last_task_error);
  return {
    id: child.id,
    title: child.task_summary || child.title || child.session_name || child.id,
    status: failed ? "failed" : child.busy ? "running" : "idle",
    pending_elicitations_count: child.pending_elicitations_count,
    labels: child.labels,
    host_id: parent.host_id,
    created_at: 0,
    updated_at: 0,
  } as Conversation;
}

/** Display order for sidebar Kanban lanes: action-needed and active first, done last. */
export const SIDEBAR_KANBAN_BUCKETS: readonly StatusBucket[] = [
  "Needs attention",
  "Working",
  "Unread",
  "Draft",
  "Done",
] as const;

/** Lanes expanded by default in the sidebar; Done, Unread, and Draft start compressed. */
export const DEFAULT_EXPANDED_KANBAN_BUCKETS: ReadonlySet<StatusBucket> = new Set([
  "Needs attention",
  "Working",
]);

export function isKanbanLaneExpandedByDefault(bucket: StatusBucket): boolean {
  return DEFAULT_EXPANDED_KANBAN_BUCKETS.has(bucket);
}

/** Native Omnigent status dot tint for each Kanban lane header. */
export const SIDEBAR_KANBAN_DOT_CLASS: Record<StatusBucket, string> = {
  "Needs attention": "bg-warning",
  Working: "bg-session-active",
  Unread: "bg-brand-accent",
  Draft: "bg-muted-foreground/60",
  Done: "bg-success",
};

export interface SidebarKanbanGroup {
  bucket: StatusBucket;
  /** Top-level thread count shown beside the lane title (excludes nested family rows). */
  count: number;
  rows: Conversation[];
}

/**
 * Group already-ordered sidebar rows into non-empty Kanban status lanes.
 *
 * Nested session-family members stay attached to their family representative's
 * bucket so a family never splits across two lanes, and relative order within
 * each lane is preserved.
 */
export function groupRowsByKanbanStatus(
  rows: readonly Conversation[],
  getBucket: (row: Conversation) => StatusBucket,
): SidebarKanbanGroup[] {
  if (rows.length === 0) return [];

  const familyHeadById = new Map<string, Conversation>();
  for (const row of rows) {
    const familyId = row.family?.id;
    if (familyId && !familyHeadById.has(familyId)) {
      familyHeadById.set(familyId, row);
    }
  }

  const byBucket = new Map<StatusBucket, { count: number; rows: Conversation[] }>();
  for (const bucket of SIDEBAR_KANBAN_BUCKETS) {
    byBucket.set(bucket, { count: 0, rows: [] });
  }

  for (const row of rows) {
    const representative = row.family ? familyHeadById.get(row.family.id) : undefined;
    const isNested = representative !== undefined && representative.id !== row.id;
    const owner = isNested ? representative : row;
    const bucket = getBucket(owner);
    const entry = byBucket.get(bucket) ?? byBucket.get("Done")!;
    entry.rows.push(row);
    if (!isNested) {
      entry.count += 1;
    }
  }

  return SIDEBAR_KANBAN_BUCKETS.map((bucket) => {
    const entry = byBucket.get(bucket)!;
    return { bucket, count: entry.count, rows: entry.rows };
  }).filter((group) => group.rows.length > 0);
}
