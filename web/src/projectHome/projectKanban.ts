import type { Conversation } from "@/hooks/useConversations";
import { AGENT_DISPLAY_ORDER } from "@/lib/agentGrouping";
import { harnessDisplayName } from "@/lib/agentLabels";
import {
  nativeCodingAgentForSession,
  nativeCodingAgentForSubagentWrapper,
  WRAPPER_LABEL_KEY,
} from "@/lib/nativeCodingAgents";
import { canFlagUnread } from "@/lib/sessionMute";
import { sessionFamilyGroups } from "@/lib/sessionFamilies";
import {
  conversationDisplayLabel,
  dedupeConversationsById,
  filterConversations,
  isSharedAutomationRun,
  sessionInSidebarFolder,
  STATUS_BUCKETS,
  type StatusBucket,
} from "@/shell/sidebarNav";

export const ROLE_LABEL_KEY = "omnigent.role";
export const ORCHESTRATED_BY_LABEL_KEY = "omnigent.orchestrated_by";
export const ORCHESTRATOR_TITLE_LABEL_KEY = "omnigent.orchestrator_title";
export const EXECUTION_LABEL_KEY = "omnigent.execution";
export const OFFLOAD_REASON_LABEL_KEY = "omnigent.offload_reason";

export interface KanbanCard {
  /** The family's head row, or the lone session. */
  conversation: Conversation;
  /** Every session the card stands for, head first. */
  members: Conversation[];
  column: StatusBucket;
  /** Nested members that put the card in Needs attention when its head doesn't need it. */
  attentionMembers: Conversation[];
  /** The family head's title on a nested session's own card; absent otherwise. */
  familyHeadLabel?: string;
}

export interface SessionOrchestrationInfo {
  orchestratorId: string;
  orchestratorTitle: string | null;
}

export interface SessionExecutionInfo {
  target: "local" | "remote";
  offloadReason: string | null;
  label: string;
}

export interface CardHarnessEntry {
  label: string;
  conversation: Conversation;
  isHead: boolean;
}

export interface BoardHarnessOption {
  label: string;
  count: number;
  sample: Conversation;
}

/**
 * Human-readable harness/agent name for a session when explicitly known
 * (native wrapper, subagent wrapper, harness id, or agent name); null otherwise.
 */
export function explicitSessionHarnessLabel(conversation: Conversation): string | null {
  const native =
    nativeCodingAgentForSession(conversation) ??
    nativeCodingAgentForSubagentWrapper(conversation.labels?.[WRAPPER_LABEL_KEY]);
  if (native) return native.displayName;
  return harnessDisplayName(conversation.harness, conversation.agent_name);
}

/** Human-readable harness name for a session, falling back to "Other". */
export function sessionHarnessLabel(conversation: Conversation): string {
  return explicitSessionHarnessLabel(conversation) ?? "Other";
}

/** Formatted role pill text from `omnigent.role` (e.g. "coder" → "Coder"); null if absent. */
export function sessionRoleLabel(conversation: Conversation): string | null {
  const raw = conversation.labels?.[ROLE_LABEL_KEY]?.trim();
  if (!raw) return null;
  return raw.replace(/[-_]+/g, " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
}

/** Orchestration metadata from `omnigent.orchestrated_by` (and optional title); null if ad-hoc. */
export function sessionOrchestrationInfo(
  conversation: Conversation,
): SessionOrchestrationInfo | null {
  const orchestratorId = conversation.labels?.[ORCHESTRATED_BY_LABEL_KEY]?.trim();
  if (!orchestratorId) return null;
  const orchestratorTitle = conversation.labels?.[ORCHESTRATOR_TITLE_LABEL_KEY]?.trim() || null;
  return { orchestratorId, orchestratorTitle };
}

/** Execution target & offload badge metadata from `omnigent.execution` / `omnigent.offload_reason`. */
export function sessionExecutionInfo(conversation: Conversation): SessionExecutionInfo | null {
  const rawTarget = conversation.labels?.[EXECUTION_LABEL_KEY]?.trim().toLowerCase();
  if (rawTarget !== "remote" && rawTarget !== "local") return null;
  const rawReason = conversation.labels?.[OFFLOAD_REASON_LABEL_KEY]?.trim() || null;
  if (rawTarget === "local") {
    return { target: "local", offloadReason: null, label: "Local" };
  }
  if (rawReason?.startsWith("cpu_")) {
    const pct = rawReason.slice(4);
    return { target: "remote", offloadReason: rawReason, label: `Remote · Offloaded (CPU ${pct})` };
  }
  if (rawReason?.startsWith("workers_")) {
    const count = rawReason.slice(8);
    return {
      target: "remote",
      offloadReason: rawReason,
      label: `Remote · Offloaded (${count} local workers)`,
    };
  }
  return { target: "remote", offloadReason: rawReason, label: "Remote" };
}

/**
 * Distinct harnesses represented on a card, head first followed by any
 * additional harnesses from nested members in member order.
 */
export function cardHarnesses(card: KanbanCard): CardHarnessEntry[] {
  const members = card.members.length > 0 ? card.members : [card.conversation];
  const seen = new Set<string>();
  const entries: CardHarnessEntry[] = [];
  for (let i = 0; i < members.length; i++) {
    const member = members[i];
    const label = sessionHarnessLabel(member);
    if (seen.has(label)) continue;
    seen.add(label);
    entries.push({ label, conversation: member, isHead: i === 0 });
  }
  return entries;
}

function harnessSortRank(label: string): number {
  const index = AGENT_DISPLAY_ORDER.indexOf(label);
  return index === -1 ? AGENT_DISPLAY_ORDER.length : index;
}

/**
 * Distinct harnesses present across the board, in canonical display order, with
 * card counts (computed from `countedCards` when supplied so counts reflect active search).
 */
export function boardHarnessOptions(
  cards: readonly KanbanCard[],
  countedCards: readonly KanbanCard[] = cards,
): BoardHarnessOption[] {
  const samples = new Map<string, Conversation>();
  for (const card of cards) {
    for (const entry of cardHarnesses(card)) {
      if (!samples.has(entry.label)) samples.set(entry.label, entry.conversation);
    }
  }
  const counts = new Map<string, number>();
  for (const card of countedCards) {
    for (const entry of cardHarnesses(card)) {
      counts.set(entry.label, (counts.get(entry.label) ?? 0) + 1);
    }
  }
  return [...samples.entries()]
    .map(([label, sample]) => ({ label, count: counts.get(label) ?? 0, sample }))
    .sort(
      (a, b) =>
        harnessSortRank(a.label) - harnessSortRank(b.label) || a.label.localeCompare(b.label),
    );
}

/**
 * A nested member that failed before the family's latest activity: it keeps
 * its own Failed state but no longer holds the whole family in Needs attention.
 */
function isStaleNestedFailure(member: Conversation, members: readonly Conversation[]): boolean {
  if (member.status !== "failed" || (member.pending_elicitations_count ?? 0) > 0) return false;
  // Status changes do not advance updated_at. Some failures have no recorded
  // timestamp, so keep those visible rather than guessing their age.
  const failedAt = Number(member.labels?.["omnigent.last_task_error_at"]);
  if (!Number.isFinite(failedAt) || failedAt <= 0) return false;
  const latestActivity = Math.max(failedAt, member.updated_at);
  return members.some((other) => other !== member && other.updated_at > latestActivity);
}

/**
 * The title of the family a nested row belongs to: its representative's, even
 * when that row isn't loaded. Null for a family head or a lone session.
 */
function nestedFamilyHeadLabel(
  row: Conversation,
  families: ReadonlyMap<string, Conversation[]>,
): string | null {
  const family = row.family!;
  const head = families.get(family.id)![0];
  if (family.representative_id === null)
    return head === row ? null : conversationDisplayLabel(head);
  if (row.id === family.representative_id) return null;
  return head.id === family.representative_id
    ? conversationDisplayLabel(head)
    : family.representative_title || null;
}

/** The board's left-to-right lanes, so a finished turn moves right into Unread beside Done. */
export const KANBAN_COLUMNS: readonly StatusBucket[] = [
  "Draft",
  "Needs attention",
  "Working",
  "Unread",
  "Done",
];

/**
 * The board's unarchived sessions, filed as the sidebar folder files them: the
 * viewer's own project sessions and, on the default automation board, other
 * users' runs shared with the viewer from the sidebar's loaded rows.
 */
export function projectBoardRows(
  projectRows: readonly Conversation[],
  loadedRows: readonly Conversation[],
  project: { id: string | null; name: string },
  viewerId: string | null,
): Conversation[] {
  const sharedRuns = loadedRows.filter((row) => isSharedAutomationRun(row, viewerId));
  const directRows = dedupeConversationsById([...projectRows, ...sharedRuns]).filter(
    (row) => !row.archived && sessionInSidebarFolder(row, project, viewerId, true),
  );
  if (directRows.length === 0) return directRows;

  const projectSessionIds = new Set(directRows.map((row) => row.id));
  const projectFamilyIds = new Set(
    directRows.map((row) => row.family?.id).filter((id): id is string => Boolean(id)),
  );
  const nestedRows = loadedRows.filter(
    (row) =>
      !row.archived &&
      !projectSessionIds.has(row.id) &&
      ((row.parent_session_id != null && projectSessionIds.has(row.parent_session_id)) ||
        (row.family?.id != null && projectFamilyIds.has(row.family.id))),
  );
  return dedupeConversationsById([...directRows, ...nestedRows]);
}

/**
 * One card per family (or lone session) in the sidebar's Status-grouping columns,
 * keeping the rows' order. A family sits in its most urgent member's column,
 * except that a nested failure older than the family's latest activity doesn't count.
 * With `nestedCards`, every session gets its own card in its own column instead.
 */
export function kanbanColumns(
  rows: readonly Conversation[],
  columnOf: (row: Conversation) => StatusBucket,
  { nestedCards = false }: { nestedCards?: boolean } = {},
): Map<StatusBucket, KanbanCard[]> {
  const columns = new Map<StatusBucket, KanbanCard[]>(KANBAN_COLUMNS.map((column) => [column, []]));
  const families = sessionFamilyGroups(rows);
  if (nestedCards) {
    for (const row of rows) {
      const familyHeadLabel = row.family ? nestedFamilyHeadLabel(row, families) : null;
      const column = columnOf(row);
      columns.get(column)!.push({
        conversation: row,
        members: [row],
        column,
        attentionMembers: [],
        ...(familyHeadLabel !== null ? { familyHeadLabel } : {}),
      });
    }
    return columns;
  }
  const placed = new Set<string>();
  for (const row of rows) {
    if (placed.has(row.id)) continue;
    const members = row.family ? families.get(row.family.id)! : [row];
    for (const member of members) placed.add(member.id);
    const [head, ...nested] = members;
    const headColumn = columnOf(head);
    const counted = nested.flatMap((member) => {
      const bucket = columnOf(member);
      return bucket === "Needs attention" && isStaleNestedFailure(member, members)
        ? []
        : [{ member, bucket }];
    });
    const column =
      STATUS_BUCKETS[
        Math.min(
          STATUS_BUCKETS.indexOf(headColumn),
          ...counted.map(({ bucket }) => STATUS_BUCKETS.indexOf(bucket)),
        )
      ];
    const attentionMembers =
      headColumn === "Needs attention"
        ? []
        : counted.filter(({ bucket }) => bucket === "Needs attention").map(({ member }) => member);
    columns.get(column)!.push({ conversation: head, members, column, attentionMembers });
  }
  return columns;
}

/**
 * The card's note, beside "N nested", on nested sessions that put it in Needs attention.
 * Surfaces explicit harness names (e.g. "Codex needs attention", "Codex failed") so
 * cross-harness blockers inside a family are visible without opening the card.
 */
export function nestedAttentionLabel(card: KanbanCard): string | null {
  const count = card.attentionMembers.length;
  if (count === 0) return null;
  const onlyFailures = card.attentionMembers.every(
    (member) => member.status === "failed" && (member.pending_elicitations_count ?? 0) === 0,
  );
  const memberHarnesses = card.attentionMembers.map(explicitSessionHarnessLabel);
  const allKnown = memberHarnesses.every((label): label is string => label !== null);
  const distinctHarnesses = [
    ...new Set(memberHarnesses.filter((label): label is string => label !== null)),
  ];

  if (allKnown && distinctHarnesses.length === 1) {
    const harness = distinctHarnesses[0];
    if (count === 1) {
      return onlyFailures ? `${harness} failed` : `${harness} needs attention`;
    }
    return onlyFailures ? `${count} ${harness} failed` : `${count} ${harness} need attention`;
  }
  if (allKnown && distinctHarnesses.length === 2) {
    const joined = distinctHarnesses.join(", ");
    if (count === 2) {
      return onlyFailures ? `${joined} failed` : `${joined} need attention`;
    }
    return onlyFailures ? `${count} failed (${joined})` : `${count} need attention (${joined})`;
  }
  return onlyFailures ? `${count} failed` : `${count} need${count === 1 ? "s" : ""} attention`;
}

/**
 * Cards with any session matching the search (title or id) and, when supplied,
 * matching the selected harness filter across any member of the card.
 */
export function filterKanbanCards(
  cards: readonly KanbanCard[],
  searchQuery: string,
  harnessFilter: string | null = null,
): KanbanCard[] {
  return cards.filter((card) => {
    if (
      harnessFilter !== null &&
      !cardHarnesses(card).some((entry) => entry.label === harnessFilter)
    ) {
      return false;
    }
    return filterConversations(card.members, searchQuery).length > 0;
  });
}

/** How recently a session must have been created to count as a new arrival. */
export const KANBAN_ARRIVAL_WINDOW_S = 60;

/**
 * Ids of rows that just joined the board, adding them to `known`. Older rows
 * revealed by paging, or seen before, don't count.
 *
 * :param rows: The board's current rows.
 * :param known: Ids already on the board; updated in place.
 * :param nowS: The current time, in epoch seconds.
 * :returns: The newly arrived ids, in row order.
 */
export function takeArrivals(
  rows: readonly Conversation[],
  known: Set<string>,
  nowS: number,
): string[] {
  const arrivals: string[] = [];
  for (const row of rows) {
    if (known.has(row.id)) continue;
    known.add(row.id);
    if (nowS - row.created_at <= KANBAN_ARRIVAL_WINDOW_S) arrivals.push(row.id);
  }
  return arrivals;
}

export type KanbanDropAction = "mark_read" | "mark_unread";

/**
 * What dropping a card on a column does; null snaps it back. Columns follow live
 * session status, so only the read state can move a card: Unread ⇄ Done.
 */
export function kanbanDropAction(card: KanbanCard, target: StatusBucket): KanbanDropAction | null {
  if (card.column === "Unread" && target === "Done") return "mark_read";
  if (card.column === "Done" && target === "Unread" && canFlagUnread(card.conversation))
    return "mark_unread";
  return null;
}
