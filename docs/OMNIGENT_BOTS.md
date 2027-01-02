# Omnigent Bots Guide (Jarvis & Specialist Fleet)

**Omnigent Bots** adds persistent, named AI personas to Omnigent—anchored by **Jarvis** (`Chief of Staff`)—with a focused three-pane workspace, structured role templates, scoped memory, project digests, and guarded bot-to-bot delegation.

> [!NOTE]
> Bots **reuse the exact same underlying harness runtimes** as regular Omnigent sessions (Claude Code, Codex, Antigravity, Pi, and any other configured agent/harness). There is no separate bot LLM engine: a bot adds persistent identity, instructions, linked projects, scoped memory, and handoff guardrails on top of standard Omnigent conversations.

For system sequence details, see the interactive Archify diagram at [`docs/architecture/omnigent-bots-handoff.html`](architecture/omnigent-bots-handoff.html) (static SVG: [`omnigent-bots-handoff.svg`](architecture/omnigent-bots-handoff.svg)).

---

## Core Concepts

### Jarvis (`Chief of Staff`)
On first load (`GET /v1/bots`), Omnigent automatically seeds **Jarvis** as the primary bot (`primary_bot_id` in the `preferences` table under `bots.v1.*`). Jarvis acts as your orchestrator:

- Reviews active work and linked project digests.
- Creates new specialist bots directly when asked (via `sys_bot_create`) or when you click **`+`** in the Bots sidebar.
- Delegates focused subtasks to specialists via `sys_bot_message` and synthesizes their outputs back to you.

### Role Templates (`GET /v1/bots/templates`)
Clicking **`+`** opens the Create Bot dialog (`web/src/components/bots/CreateBotDialog.tsx`) with 6 built-in templates defined in `omnigent/server/bot_context.py`:

| Template ID | Default Name | Title | Avatar | Focus |
| :--- | :--- | :--- | :--- | :--- |
| `engineering` | Engineering Specialist | Software Engineer | `bolt` | Plans, implements, debugs, and verifies minimal code changes |
| `code-reviewer` | Code Reviewer | Staff Code Reviewer | `lens` | Audits diffs for bugs, regressions, edge cases, and security |
| `researcher` | Research Specialist | Technical Researcher | `compass` | Synthesizes codebases, trade-offs, and primary docs into memos |
| `product-pm` | Product Manager | Product Lead | `grid` | Turns ambiguous goals into specs, milestones, and release notes |
| `security-auditor` | Security Auditor | Security Engineer | `shield` | Audits trust boundaries, authz, injection paths, and data leaks |
| `ops-triage` | Ops Triage | Reliability Engineer | `pulse` | Triages alerts, stuck runs, flaky pipelines, and incidents |

Each template ships with tailored instructions and starter prompts; all fields remain editable after creation.

---

## Runtime Selection: Live Sync vs `Switch harness…`

Each bot binds to a harness/agent, model, and reasoning effort just like a session:

- **Same-harness changes (live sync):** Updating the model override or reasoning effort within the bot's current harness syncs via `PATCH /v1/bots/{bot_id}` without losing thread continuity.
- **Cross-harness changes (`Switch harness…`):** Moving a bot from e.g. Claude Code to Codex or Antigravity opens `BotRuntimeSwitchDialog.tsx` and calls `POST /v1/bots/{bot_id}/switch-runtime`, spawning a fresh backing session on the target harness while carrying over the bot's identity, instructions, memory, and context digest.

---

## Built-in Bot Tools & Delegation

When running inside a bot session, agents have access to 7 built-in tools from `omnigent/tools/builtins/bots.py`:

| Tool Name | Purpose |
| :--- | :--- |
| `sys_bot_list` | Inspect the user's bot roster, titles, linked projects, and peer allowlists |
| `sys_bot_create` | Create a new specialist bot (with slug, title, instructions, allowlist, hop cap) |
| `sys_bot_update` | Update a bot's metadata, instructions, linked projects, or peer settings |
| `sys_bot_message` | Delegate a message/task to another bot (subject to allowlist, hop depth, and rate limit) |
| `sys_bot_project_context` | Fetch a sanitized context digest for a linked project |
| `sys_bot_memory_read` | Read scoped memory entries belonging to the bot |
| `sys_bot_memory_write` | Persist durable notes/decisions to the bot's scoped memory |

Users can also trigger delegation directly from the UI via the **Delegate** dialog (`BotMessageDialog.tsx` → `POST /v1/bots/{bot_id}/message`) and inspect cross-bot history via `BotActivityStrip.tsx` (`GET /v1/bots/{bot_id}/exchanges`).

---

## 3-Way Context Handoff

1. **Bot ↔ Bot (`POST /v1/bots/{bot_id}/message` / `sys_bot_message`):**
   Delivers a structured task inside an `<omnigent_bot_envelope>` wrapper with defanged content and increments `omnigent.bot.hop_depth`. Exchange outcomes are recorded in the bot exchange log.
2. **Bot ↔ Project (`GET /v1/bots/{bot_id}/projects/{project_id}/context` / `sys_bot_project_context`):**
   Exposes only allowlisted project config keys (`workspace`, `icon`, `agent_id`, `model_override`) alongside sanitized session summaries—never raw secrets or unlinked projects.
3. **Bot ↔ Session (`POST /v1/bots/{bot_id}/handoff-session`):**
   Hands context between a bot thread and a standard Omnigent session (`status` or `transcript` mode) via `HandoffSessionDialog.tsx` without modifying the source conversation or its items.

---

## Scoped Memory & Inspector

The right-hand inspector (`web/src/components/bots/BotInspectorPanel.tsx`) exposes:

- **Identity & Runtime:** Name, title, instructions, avatar preset, current harness/model/effort, and `Switch harness…`.
- **Linked Projects:** Up to `50` linked projects (`MAX_LINKED_PROJECT_IDS = 50`).
- **Scoped Memory:** Key-value notes stored per bot via `GET/PUT/DELETE /v1/bots/{bot_id}/memory`, capped at `100` entries and `16,000` bytes per entry.
- **Exchanges & Threads:** Recent inter-bot delegation records and active sessions bound to the bot.

---

## Guardrails & Hard Caps

Enforced server-side in `omnigent/stores/bot_store.py` and `omnigent/server/bot_context.py`:

| Guardrail | Limit / Value |
| :--- | :--- |
| Max bots per user | `50` (`MAX_BOTS_PER_USER`) |
| Max memory entries per bot | `100` (`MAX_MEMORY_ENTRIES_PER_BOT`) |
| Max memory content size | `16,000` bytes (`MAX_MEMORY_CONTENT_BYTES`) |
| Max exchange log entries per user | `200` (`MAX_EXCHANGES_PER_USER`) |
| Max tracked thread session IDs per bot | `100` (`MAX_THREAD_SESSION_IDS`) |
| Max linked projects per bot | `50` (`MAX_LINKED_PROJECT_IDS`) |
| Max delegation hop depth | `2` (`MAX_BOT_HOP_DEPTH`, effective cap `min(bot.max_hop_depth, 2)`) |
| Max bot delegation hops per hour | `30` (`MAX_BOT_HOPS_PER_HOUR`) |
| Bot name / title / instructions caps | `120` / `200` / `32,000` chars |
| Envelope defanging | Escapes `</omnigent_bot_envelope>` and triple backticks in untrusted payloads |
| Provenance isolation | Server-owned `omnigent.bot.*` labels stripped automatically on session fork |

---

## REST API Reference (`omnigent/server/routes/bots.py`)

| Method & Path | Purpose |
| :--- | :--- |
| `GET /v1/bots` | List all bots (auto-seeds Jarvis on first call) |
| `GET /v1/bots/templates` | List the 6 built-in specialist templates |
| `POST /v1/bots` | Create a new bot (optionally from `template_id`) |
| `GET /v1/bots/{bot_id}` | Fetch full bot profile, sessions, and metadata |
| `PATCH /v1/bots/{bot_id}` | Update bot fields, linked projects, or same-harness model/effort |
| `DELETE /v1/bots/{bot_id}` | Remove a bot definition |
| `POST /v1/bots/{bot_id}/ensure-session` | Ensure a backing conversation exists for the bot |
| `POST /v1/bots/{bot_id}/switch-runtime` | Switch the bot to a different harness/runtime |
| `POST /v1/bots/{bot_id}/message` | Send a user or peer-delegated message to the bot |
| `POST /v1/bots/{bot_id}/handoff-session` | Hand off context between a bot and a regular session |
| `GET /v1/bots/{bot_id}/projects/{project_id}/context` | Return sanitized project digest for the bot |
| `GET / PUT / DELETE /v1/bots/{bot_id}/memory` | Read, upsert, or delete a scoped memory entry |
| `GET /v1/bots/{bot_id}/exchanges` | List recorded inter-bot delegation exchanges |

## Local Smart Routing

Set `smart_routing_provider: openai-gateway` in your server configuration, replacing
`openai-gateway` with the name of an existing OpenAI-compatible chat provider in
`providers`. It needs a base URL, a key or key reference, `wire_api: chat` and a
default model that returns JSON. Restart the server and check that
`GET /v1/info` reports `native_provider_routing: true`. Remove the setting and
restart to disable the integration. Explicit routing opt-out takes precedence.

Smart Routing sends up to 4,000 characters of the task, candidate model IDs and
the applicable runtime preference to this provider. Inference charges can apply.
Use a provider authorized to receive this information.

- In a new local session, select Smart Routing and describe the task. The router
  chooses from ready Claude Code, Codex, Pi, Antigravity and Hermes installations
  with a host-reported model catalog. Manual selections stay manual.
- For a bot, open **Switch runtime**, describe the task and select **Recommend**.
  Review the reason, then choose **Use suggestion** to populate the form.
  Only confirming the switch changes the session. Saved defaults are preferences.
- The usage dashboard's rolling rate-limit status excludes affected harnesses.
  Unknown quota, including Hermes, remains eligible. Cost is estimated by the
  judge. This feature does not enforce a billing limit.
