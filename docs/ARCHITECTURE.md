# Architecture Overview (`akashvarun10/omnigent`)

This document describes the architecture of this fork on top of upstream Omnigent, with interactive [Archify](https://github.com/tt-a1i/archify) diagrams validated against repository source references (`finalize --quality showcase`, zero diagnostics).

## Interactive Archify Diagrams

### 1. Fork System Architecture

![Omnigent Fork System Architecture](architecture/omnigent-fork-architecture.svg)

- **Interactive HTML viewer:** [`docs/architecture/omnigent-fork-architecture.html`](architecture/omnigent-fork-architecture.html) (open locally in any browser — supports pan/zoom, node search, dependency tracing, and `Shift+E` offline editing)
- **Typed JSON IR source:** [`docs/architecture/omnigent-fork-architecture.architecture.json`](architecture/omnigent-fork-architecture.architecture.json) (30 verified repository references)

### 2. Omnigent Bots & 3-Way Context Handoff Sequence

![Omnigent Bots and 3-Way Context Handoff Sequence](architecture/omnigent-bots-handoff.svg)

- **Interactive HTML viewer:** [`docs/architecture/omnigent-bots-handoff.html`](architecture/omnigent-bots-handoff.html)
- **Typed JSON IR source:** [`docs/architecture/omnigent-bots-handoff.sequence.json`](architecture/omnigent-bots-handoff.sequence.json) (15 verified repository references)

### Regenerating Diagrams

If you update routes, stores, or boundaries, edit the `.json` IR files and re-run Archify:

```bash
node <archify>/archify/bin/archify.mjs finalize architecture \
  docs/architecture/omnigent-fork-architecture.architecture.json \
  docs/architecture/omnigent-fork-architecture.html \
  --repo-root . --quality showcase --json

node <archify>/archify/bin/export-svg.mjs \
  docs/architecture/omnigent-fork-architecture.html \
  docs/architecture/omnigent-fork-architecture.svg light
```

Repeat with `sequence` for `omnigent-bots-handoff.sequence.json`.

---

## Fork Subsystems & Verified Source Map

All fork features are strictly **additive** on top of Omnigent's existing SQLite schema (`omnigent/db/` and `alembic/` are unchanged from upstream). See [`LOCAL_MIGRATION_AND_COMPATIBILITY.md`](LOCAL_MIGRATION_AND_COMPATIBILITY.md) for the compatibility audit and empirical test results.

### 1. Omnigent Bots (Jarvis + Specialist Fleet)
Persistent named personas (anchored by **Jarvis**, the primary Chief of Staff) that reuse the exact same underlying harness runtimes as normal Omnigent sessions.

- **Store:** `omnigent/stores/bot_store.py` — persists bot roster, definitions, memory, and inter-bot exchange audit logs inside the existing `preferences` table under `bots.v1.*` keys (zero schema migrations).
- **Context & Guardrails:** `omnigent/server/bot_context.py` — defines the 6 role templates (`BOT_TEMPLATES`), prompt envelope defanging (`</omnigent_bot_envelope>` and triple-backtick escaping), safe project config whitelist (`workspace`, `icon`, `agent_id`, `model_override`), hop-depth enforcement (`MAX_BOT_HOP_DEPTH = 2`), and hourly rate cap (`MAX_BOT_HOPS_PER_HOUR = 30`).
- **API Router:** `omnigent/server/routes/bots.py`
  - `GET /v1/bots`, `POST /v1/bots`, `GET /v1/bots/templates`
  - `GET /v1/bots/{bot_id}`, `PATCH /v1/bots/{bot_id}`, `DELETE /v1/bots/{bot_id}`
  - `POST /v1/bots/{bot_id}/ensure-session`, `POST /v1/bots/{bot_id}/switch-runtime`
  - `POST /v1/bots/{bot_id}/message`, `POST /v1/bots/{bot_id}/handoff-session`
  - `GET /v1/bots/{bot_id}/projects/{project_id}/context`
  - `GET /v1/bots/{bot_id}/memory`, `PUT /v1/bots/{bot_id}/memory`, `DELETE /v1/bots/{bot_id}/memory`
  - `GET /v1/bots/{bot_id}/exchanges`
- **Built-in Agent Tools:** `omnigent/tools/builtins/bots.py` — `sys_bot_list`, `sys_bot_create`, `sys_bot_update`, `sys_bot_message`, `sys_bot_project_context`, `sys_bot_memory_read`, `sys_bot_memory_write`.
- **Session Labels:** `omnigent/stores/conversation_store/__init__.py` defines `omnigent.bot.id`, `omnigent.bot.slug`, `omnigent.bot.thread_kind`, `omnigent.bot.exchange_id`, and `omnigent.bot.hop_depth`. `omnigent/stores/conversation_store/sqlalchemy_store.py` strips these labels when a conversation is forked so forked user chats cannot masquerade as authoritative bot threads.
- **UI:** `web/src/pages/BotsPage.tsx`, `web/src/hooks/useBots.ts`, `web/src/lib/botsApi.ts`, and `web/src/components/bots/` (`BotAvatar.tsx`, `BotActivityStrip.tsx`, `BotInspectorPanel.tsx`, `BotMessageDialog.tsx`, `BotRuntimeSwitchDialog.tsx`, `CreateBotDialog.tsx`).

See [`OMNIGENT_BOTS.md`](OMNIGENT_BOTS.md) for the full operator guide.

### 2. Sidebar Kanban & Project Kanban Board
Organizes sessions (inside and outside projects) by live status using Omnigent's native aesthetic.

- **Sidebar Grouping:** `web/src/shell/sidebarKanbanGroups.ts`, `web/src/shell/Sidebar.tsx`, `web/src/shell/sessionRowMeta.tsx` — shows **Needs Attention** and **Working** expanded by default, while **To-Do** and **Done** start collapsed in clean expandable folders (one click reveals every session; nothing is hidden permanently or deleted). Two-line rows render the title above harness icon + execution target (local / cloud / host).
- **Project Board:** `web/src/projectHome/ProjectKanbanBoard.tsx`, `web/src/projectHome/projectKanban.ts` — Option B cards displaying nested multi-harness sub-cards with original harness logos.

### 3. On-Demand Execution Target & Antigravity Permission Modes
Lets users pick local vs subscription cloud offload per session and choose Antigravity permission presets.

- **Execution Picker:** `web/src/lib/onDemandExecution.ts`, `web/src/components/composer/OnDemandExecutionPicker.tsx`, `web/src/lib/projectExecutionPreferences.ts`, `web/src/projectHome/ProjectExecutionOffloadSection.tsx`.
- **Provider Policy Boundary:** Subscription cloud offload is strictly enabled only for **OpenAI Codex** (`Codex Cloud`) and **Google Antigravity** (`AGY Cloud`). **Claude Code** and **Pi** stay local-only (or user API key) in the UI and config contract.
- **Antigravity Native Bridge & Modes:** `omnigent/runtime/harnesses/antigravity_native/bridge.py` and `web/src/lib/nativeHarnessModes.ts` expose **Ask** (review), **Auto** (`--mode=auto` sandboxed safe edits), and **Turbo** (always-proceed).

### 4. 4-Harness Usage & Rate Limits Dashboard
Aggregates live concurrency, 5-hour rolling windows, and 7-day spend/limits across Codex, Claude Code, Antigravity, and Pi.

- **API:** `omnigent/server/routes/harness_usage.py` — `GET /v1/harness-usage`
- **UI:** `web/src/components/HarnessUsageDashboard.tsx`, `web/src/lib/harnessUsageApi.ts`, wired into Settings (`web/src/pages/SettingsPage.tsx`, `web/src/pages/settings/search/catalog/usage.ts`, `web/src/shell/settingsNav.tsx`).

### 5. Cross-Harness Session Handoff (Orca-Style)
Transfers context from an existing session into a fresh top-level session on any harness without mutating the source conversation.

- **API:** `omnigent/server/routes/sessions/routes_core.py` — `POST /v1/sessions/{source_id}/handoff` (supports `mode: "status" | "transcript"`, `agent_id`, `host_type`, `model_override`, `reasoning_effort`, `send_immediately`).
- **UI:** `web/src/shell/HandoffSessionDialog.tsx`, `web/src/components/composer/SessionHarnessPicker.tsx`, `web/src/shell/HeaderConversationMenu.tsx`, `web/src/shell/ChatHeader.tsx`.

### 6. Orca / T3Code Parity Workflow Tools
- **Hidden-Ref Worktree Checkpoints:** `omnigent/server/worktree_checkpoints.py`, `omnigent/server/routes/checkpoints.py` (`GET/POST /v1/sessions/{session_id}/checkpoints`, `POST /v1/sessions/{session_id}/checkpoints/{checkpoint_id}/restore`) store snapshots under hidden refs (`refs/omnigent/checkpoints/<safe_session_id>/<timestamp_ms>-<short_id>`), surfaced via `web/src/components/composer/WorktreeCheckpointButton.tsx`.
- **Race Harnesses:** `web/src/shell/RaceHarnessesDialog.tsx` launches the same prompt across multiple harnesses side by side.
- **Image Annotator:** `web/src/components/composer/ImageAnnotatorDialog.tsx` and `web/src/components/ComposerAttachments.tsx` let you annotate screenshots before attaching them to a turn.
- **Quota Auto-Continue:** `web/src/lib/quotaAutoContinue.ts` tracks rolling limit recovery so eligible runs can resume after transient rate windows clear.

### 7. Local Streaming Dictation (Cohere Transcribe 2 Nano GGUF / ONNX)
Server-side streaming speech-to-text keeping audio on the host.

- **Backend:** `omnigent/server/dictation.py`, `omnigent/server/dictation_gguf.py` (`transcribe.cpp` via `ctypes`, loading models from `~/.omnigent/models/dictation/cohere`), `omnigent/server/dictation_worker.py`, `omnigent/server/dictation_segmenter.py`.
- **WebSocket Route:** `omnigent/server/routes/dictation.py` — `WS /v1/dictation/stream`. Availability is probed lazily and reported via `dictation_available` on `/v1/info`.

---

## Trust & Isolation Invariants

| Invariant | How It Is Enforced |
| :--- | :--- |
| Zero DB schema drift | `omnigent/db/` and `alembic/` match upstream; bot data stays in `preferences` (`bots.v1.*`). |
| Unforgeable bot provenance | Server-owned `omnigent.bot.*` labels are stripped on session fork in `sqlalchemy_store.py`. |
| Prompt-injection resistance | Cross-bot & project context payloads pass through `_defang()` (neutralizing `</omnigent_bot_envelope>` and triple backticks) and `_SAFE_PROJECT_CONFIG_KEYS`. |
| Delegation loop protection | Enforced server-side via `MAX_BOT_HOP_DEPTH = 2` and `MAX_BOT_HOPS_PER_HOUR = 30`. |
| Provider policy boundary | Subscription cloud offload restricted to `codex` and `antigravity`; `claude` and `pi` remain local-only. |
| Non-destructive handoff | Both `/v1/sessions/{id}/handoff` and `/v1/bots/{id}/handoff-session` leave source conversations and items untouched. |
