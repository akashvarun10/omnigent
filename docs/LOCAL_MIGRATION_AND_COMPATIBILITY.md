# Local Migration & Existing-Session Compatibility Guide

This guide confirms that switching your local Omnigent installation from stock PyPI Omnigent to **`akashvarun10/omnigent`** preserves every existing conversation, project, archived session, and transcript message untouched, and walks through a safe, reversible cutover on macOS or Linux.

---

## Existing-Session Compatibility Guarantee

### 1. Zero-Migration Schema Audit
Compared against upstream (`8608faf..origin/main`):

```text
git diff --stat 8608faf..origin/main -- omnigent/db/ omnigent/stores/ alembic/ omnigent/config/ omnigent/cli/

 omnigent/stores/bot_store.py                       | 1135 ++++++++++++++++++++
 omnigent/stores/conversation_store/__init__.py     |   21 +
 omnigent/stores/conversation_store/sqlalchemy_store.py |    3 +
 3 files changed, 1159 insertions(+)
```

- **Zero changes** to `omnigent/db/`, `alembic/`, `omnigent/config/`, or `omnigent/cli/`.
- **Zero new SQLite tables** or Alembic migrations are introduced.
- **Omnigent Bots isolation:** `omnigent/stores/bot_store.py` stores all bot state inside the existing `preferences` table under `bots.v1.*` keys (`bots.v1.roster`, `bots.v1.bot.bot_jarvis`, `bots.v1.lock`).
- **Additive conversation labels:** `conversation_store/__init__.py` only adds 5 server-owned label constants (`omnigent.bot.id`, `omnigent.bot.slug`, `omnigent.bot.thread_kind`, `omnigent.bot.exchange_id`, `omnigent.bot.hop_depth`), and `sqlalchemy_store.py` strips those labels when a conversation is forked so forked chats never masquerade as bot threads.

### 2. Empirical Legacy SQLite Compatibility Test
An isolated SQLite `chat.db` pre-populated with a legacy project (`legacy-webapp`), an active session with transcript messages, a project-linked session, and an archived session was opened directly through the upgraded `akashvarun10/omnigent` FastAPI app (with Jarvis auto-seeding triggered via `GET /v1/bots`, plus `GET /v1/harness-usage` and a non-destructive `POST /v1/sessions/{id}/handoff`):

```json
{
  "result": "PASS",
  "info_bots": true,
  "legacy_sessions_visible": 3,
  "archived_session_intact": true,
  "projects": [
    "legacy-webapp"
  ],
  "active_items_preserved": 2,
  "conversations_identical_after_bot_seed": true,
  "metadata_identical_after_bot_seed": true,
  "conversation_items_identical_after_bot_seed": true,
  "projects_identical_after_bot_seed": true,
  "bot_pref_keys": [
    "bots.v1.bot.bot_jarvis",
    "bots.v1.lock",
    "bots.v1.roster"
  ],
  "harness_usage_status": 200,
  "handoff_status": 201,
  "source_unchanged_after_handoff": true,
  "table_count": 42
}
```

Verified guarantees:
- All 42 SQLite tables stay unchanged in structure.
- `conversations`, `omnigent_conversation_metadata`, `conversation_items`, and `projects` remain **byte-for-byte identical** after Jarvis auto-seeds into `preferences`.
- Existing active, project-linked, and archived sessions and all transcript items load normally.
- `GET /v1/harness-usage` returns `200`.
- `POST /v1/sessions/{id}/handoff` returns `201` without mutating the source conversation or items.

### 3. Sidebar Kanban Note (`To-Do` and `Done` Collapsed by Default)
After switching over, **nothing is missing or deleted** if fewer sessions appear immediately in the sidebar:
- **Needs Attention** and **Working** are expanded by default.
- **To-Do** and **Done** start collapsed inside clean expandable folder rows—click either folder once to see every older or finished session.

---

## Safe Drop-In Cutover Runbook (macOS / Linux)

All machine-local state lives under `~/.omnigent` (see [`DATA_DIR_LAYOUT.md`](DATA_DIR_LAYOUT.md)). Replacing the CLI/server package leaves `~/.omnigent/chat.db`, `artifacts/`, `config.yaml`, `models/`, and `auth_tokens.json` intact.

### Step 1: Stop Stock Omnigent & Back Up `~/.omnigent`

```bash
omni stop
cp -a ~/.omnigent ~/.omnigent-backup-$(date +%Y%m%d-%H%M%S)
```

### Step 2 (Optional): Isolated Dry-Run Preview
To inspect the new UI and features without touching `~/.omnigent`, run against a temporary data directory using `OMNIGENT_DATA_DIR`:

```bash
OMNIGENT_DATA_DIR=/tmp/omnigent-preview omni start --no-open
# Or test against a copy of your real database:
cp -a ~/.omnigent /tmp/omnigent-preview
OMNIGENT_DATA_DIR=/tmp/omnigent-preview omni start --no-open
```

When finished testing, stop it (`OMNIGENT_DATA_DIR=/tmp/omnigent-preview omni stop`) and remove `/tmp/omnigent-preview`.

### Step 3: Clone/Pull the Fork, Build the Web UI, and Install Editable
The Vite production build compiles directly into `omnigent/server/static/web-ui` (configured in `web/vite.config.ts`), which the local FastAPI server serves to browsers, the macOS desktop app, and mobile clients:

```bash
# First time:
git clone https://github.com/akashvarun10/omnigent.git ~/Projects/omnigent-fork
cd ~/Projects/omnigent-fork

# Install web dependencies and build the bundled UI
npx -y pnpm@10 --filter web install --frozen-lockfile
npx -y pnpm@10 --filter web build

# Install the fork editable as your `omni` CLI
# (If you previously installed extras such as [antigravity], append them here.)
uv tool install --force --editable ~/Projects/omnigent-fork

# Start the local server and host daemon against your existing ~/.omnigent
omni start
```

Reopen the Omnigent desktop app (or refresh your mobile/browser client pointing at `http://localhost:6767`) so it picks up the newly served UI bundle and `/v1/bots`, `/v1/harness-usage`, `/v1/sessions/{id}/handoff`, and `/v1/sessions/{id}/checkpoints` APIs.

### Step 4: Pulling Future Fork Updates
Do **not** run `omni upgrade`—that checks and installs upstream PyPI releases, which would overwrite your editable fork install. Instead, update with:

```bash
cd ~/Projects/omnigent-fork
git pull origin main
npx -y pnpm@10 --filter web build
omni stop && omni start
```

### Step 5: Instant Rollback to Stock Omnigent
Because this fork makes zero database schema migrations, rolling back requires only reinstalling stock Omnigent from PyPI:

```bash
omni stop
uv tool install --force omnigent
omni start
```

If you also want to revert `preferences` (`bots.v1.*` keys) to the exact pre-cutover snapshot:

```bash
omni stop
rm -rf ~/.omnigent
cp -a ~/.omnigent-backup-<TIMESTAMP> ~/.omnigent
omni start
```
