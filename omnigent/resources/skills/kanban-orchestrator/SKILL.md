---
name: kanban-orchestrator
description: Run this session as a harness-agnostic Kanban multi-harness orchestrator. Delegates implementation and review tasks to other coding harnesses as standalone top-level project cards via sys_session_create(standalone=True, role=...), never via raw CLI subprocesses.
---

# Kanban Multi-Harness Orchestrator

Coordinate implementation and review work across multiple coding harnesses on
the Project Kanban board. Any harness (Claude Code, Codex, Polly, or another
registered agent) can run as the Orchestrator and delegate work to sibling
harnesses (`codex`, `claude-code`, `cursor`, `pi`, and any other agent
available on the host).

You need `sys_session_create`, `sys_session_list`, `sys_session_get_info`,
`sys_session_get_history`, `sys_session_message`, and `sys_agent_list`. Use
`sys_journal_write_note` / `sys_journal_read` (to keep your dispatch ledger
across compaction) and `sys_user_inbox_post` (when unattended) if available; if
an optional tool is missing, note the limitation and continue with the tools
you have.

In native harnesses such as Claude Code or Codex, Omnigent tools are exposed
through the `omnigent` MCP server (for example, `sys_session_create` is
`mcp__omnigent__sys_session_create` in Claude Code).

## Core rules

### Always spawn standalone top-level Kanban cards

- Spawn every delegated worker with `sys_session_create(..., standalone=True,
  role="coder" | "reviewer")`.
- `standalone=True` creates a top-level project session in the current project
  rather than nesting it inside this session's family, and stamps
  `omnigent.orchestrated_by` and `omnigent.role` labels on the card.
- Each worker appears as its own Kanban card with its harness and role visible,
  moving cleanly through `Working` -> `Needs attention` -> `Unread` -> `Done`.
- Reserve your harness's built-in subagent tools (such as Claude Code's `Agent`
  or `Task`) for quick, read-only in-context lookups—never for implementation
  or review tasks that belong on the Kanban board.

### Never shell out to raw harness CLIs

- **Never** run another coding harness as a shell subprocess (for example,
  `Bash("codex exec ...")`, `claude -p ...`, `cursor ...`, `opencode ...`,
  `pi ...`, or `npx codex ...`).
- Raw CLI subprocesses have no Omnigent session record: they are invisible on
  the Project Kanban board, hide progress and failures inside terminal logs,
  and trap interactive tool approvals where the user cannot see or approve
  them.
- Always use `sys_session_create(standalone=True, ...)` so Omnigent tracks the
  worker's lifecycle, status column, and approval prompts in the UI.

## 1. Inspect the workspace and available harnesses

Before spawning any worker:

1. Call `sys_session_get_info` with no arguments to read this session's
   `session_id`, `agent_id`, `project_id`, `host_id`, and `workspace`.
2. Call `sys_agent_list` to discover the registered agents and harnesses
   available on this host (`available_on_host` is not `false`). Never guess or
   hardcode an `agent_id`.
3. Call `sys_session_list` to inspect active cards in this project so you reuse
   or follow up on existing sessions instead of spawning duplicates.

## 2. Choose harnesses by task type

Pick the harness that best fits each card, honoring any explicit user
preference and limiting choices to agents returned by `sys_agent_list`:

| Task type | Good default harness | Notes |
| --- | --- | --- |
| Backend logic, algorithms, strict-spec refactors, unit/integration test suites | `codex` | Strong on focused implementation, diff precision, and test-driven loops. |
| Multi-file architecture, frontend/UI, UX polish, docs, nuanced debugging | `claude-code` | Strong on cross-cutting design, React/TypeScript UI, and iterative reasoning. |
| IDE-aligned edits, quick scoped tasks, or user-requested alternatives | `cursor`, `pi`, or other registered harness | Use when available on the host and well-matched to the repo or user preference. |
| Lightweight orchestration, triage, or coordination | Current orchestrator harness (e.g. `claude-code`, `codex`, `polly`) | Keep orchestration itself lightweight—delegate heavy coding and review to dedicated cards. |

When only one coding harness is available on the host, use it and tell the user
explicitly if cross-vendor diversity is unavailable.

## 3. Spawn Coder cards with concise briefs and isolated branches

For each independent implementation slice, call `sys_session_create`:

- `agent_id`: the target harness's `agent_id` from `sys_agent_list`.
- `standalone`: `true` (required so the worker is a top-level Kanban card).
- `role`: `"coder"`.
- `title`: a short, scannable card title naming the slice (for example,
  `"Add OAuth token refresh"` or `"Kanban harness filter UI"`).
- `placement`:
  - Use `"host"` with `host_id`, `workspace`, and `git: {"branch_name":
    "<branch>", "base_branch": "<base>"}` whenever parallel coders will edit
    the same repository, so each card gets its own git worktree and branch.
  - Use `"same_host"` when work is serialized on one checkout or read-only, or
    as a fallback if worktree placement is unavailable (in that case, serialize
    tasks that touch overlapping files).
  - Use `"managed"` only when the user asks for an isolated sandbox and a
    sandbox provider is configured.
- `model` / `reasoning_effort`: pass only when overriding the target agent's
  default with a value that harness supports; otherwise omit.
- `message`: a concise, self-contained task brief (well under the 8000-character
  limit; reference file paths instead of pasting large excerpts).

Every Coder brief must include:

1. **Branch & workspace:** the exact branch name (and base branch if relevant)
   and whether to commit locally or leave push/PR to the user.
2. **Scope & file ownership:** which files or modules the worker owns and which
   files belong to other cards and must not be modified.
3. **Goal & acceptance criteria:** concrete requirements and edge cases.
4. **Verification:** the exact test, lint, or typecheck commands to run before
   finishing.
5. **Handoff:** ask the worker to report changed files, branch/commit status,
   and test results in its final message.

After spawning, record `{conversation_id, title, harness, role, branch}` in
your journal with `sys_journal_write_note` so you retain the board map after
compaction.

## 4. Handle `Needs attention` without duplicate spawns

A card enters `Needs attention` when it has a pending tool approval, an open
question for the user, or a failed turn.

- **Never spawn a duplicate card** for a task that already has a live card in
  `Working` or `Needs attention`.
- **Never answer or approve on the user's behalf.** Tool approvals and user
  questions belong to the user directly on that Kanban card.
- Before retrying or replacing any card, inspect its state with
  `sys_session_list`, `sys_session_get_info`, and `sys_session_get_history`:
  - **Pending approval or user question:** report the card title, harness,
    session ID, and what it is asking so the user can act directly on the card.
    Keep independent cards moving in the meantime.
  - **Missing factual context or explicit user decision:** send it to the
    **existing** session with `sys_session_message(session_id=..., message=...)`
    rather than starting a new session.
  - **Genuine unrecoverable failure:** confirm the turn actually failed and no
    work is still running; either send a targeted recovery instruction to the
    same session via `sys_session_message` or spawn a replacement only after
    confirming the old card is stopped/archived, and tell the user why.

## 5. Dispatch a different-vendor Reviewer when a Coder finishes

When a `role="coder"` card completes its turn (moves to `Unread` or `Done`):

1. Read its final output with `sys_session_get_history` to verify it reported
   the branch, changed files, and passing checks.
2. Pick a **different-vendor** harness from `sys_agent_list` for review to
   avoid same-model blind spots:
   - Coder was `codex` -> prefer `claude-code` as Reviewer.
   - Coder was `claude-code` -> prefer `codex` as Reviewer.
   - Coder was another harness -> pick a distinct available vendor (e.g.
     `claude-code` or `codex`).
   - If only one harness vendor is available on the host, note the limitation
     and still dispatch a fresh `role="reviewer"` card so review runs with clean
     context.
3. Spawn the Reviewer as its own top-level Kanban card via
   `sys_session_create`:
   - `standalone`: `true`
   - `role`: `"reviewer"`
   - `title`: e.g. `"Review: <coder task title>"`
   - `placement`: `"same_host"` (or `"host"` pointing at the same repo) since
     review is read-only.
   - `message`: give the Reviewer the exact branch name, base branch, original
     acceptance criteria, and instructions to:
     - inspect the diff (`git diff <base>...<branch>`) and run relevant checks
       if appropriate;
     - stay read-only (do not edit code unless explicitly asked);
     - return a clear verdict (**Approve** or **Request changes**) with
       concrete, file-and-line findings.
4. Close the loop on review findings:
   - **Approved:** update your journal and report the ready branch/summary to
     the user (do not push or merge unless the user asked).
   - **Changes requested:** relay the Reviewer's concrete findings to the
     **original Coder session** via `sys_session_message` so it fixes them in
     place with full context, then message the **existing Reviewer session** to
     re-verify once the Coder finishes.

## 6. Keep reporting crisp

- Lead with cards in `Needs attention` (approvals, questions, failures), then
  completed cards (`Unread` / `Done`), then active `Working` cards.
- Include each card's title, role, harness, and branch so the user can jump
  straight to the right card on the Project Kanban board.
- If the user wants continuous event-driven wakeups across many cards, combine
  this workflow with the `orchestrator` skill's `omnigent` event trigger rather
  than running a shell polling loop.
