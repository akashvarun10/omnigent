# Universal messaging

Universal messaging lets a verified user continue the same bot conversation
from a supported messaging channel. The feature is gated by the default-off
`universal_messaging` release flag:

```sh
OMNIGENT_FEATURES=universal_messaging omnigent server
```

While the flag is off, every `/v1/bots/{bot_id}/channels*`,
`/v1/messaging/*` route answers 404 and no messaging table is read or written.
The schema migration `m40a1b2c3d4e` (parent `3fd1939f09ed`) is additive and can
deploy before the flag is turned on. Older servers ignore the tables.

## Pilot scope

The pilot accepts text-only messages in a private channel. Each remote thread
maps to a separate bot session, never the bot's private Home Chat, unless a 1:1
DM channel explicitly opts into `session_scope: "home"`. Private bot memory,
shared profile entries, project digests and tool internals are never included in
remote message envelopes. Rich content and outbound alerts belong to follow-up
work after identity boundaries are validated.

## Provider adapters

Every provider implements the same contract in
`omnigent/messaging/contracts.py`:

- `verify_inbound` checks the provider signature or shared secret.
- `parse_inbound` returns normalized verified events: messages, edits, replies,
  attachments, delivery receipts and actions.
- `format_outbound` renders a provider API request preview without network I/O.
- `capabilities` reports native edits, replies, attachments, receipts, text
  limits, attachment limits and documented provider limitations.

Supported adapters:

| Provider | Verification | Native edits | Native replies | Delivery receipts |
| --- | --- | --- | --- | --- |
| Slack | `X-Slack-Signature` HMAC-SHA256 with 5-minute replay window | Yes (`message_changed`) | Yes (thread timestamps) | No native receipt; explicit receipt fixture supported |
| Telegram | `X-Telegram-Bot-Api-Secret-Token` | Yes (`edited_message`) | Yes (`reply_to_message`) | No native receipt; fixture supported |
| Discord | Ed25519 `X-Signature-Ed25519` + timestamp | Yes (`MESSAGE_UPDATE`) | Yes (message reference) | No read receipts |
| WhatsApp | `X-Hub-Signature-256` HMAC-SHA256; GET `hub.verify_token` | No (delivered as new message) | Yes (`context.message_id`) | Yes (`statuses`) |

### Setup

Set the provider secret or key in the server environment before enabling the
flag. Secrets are read per request so rotating them takes effect without a
restart.

- **Slack:** point Event Subscriptions at
  `/v1/messaging/webhooks/slack` and set
  `OMNIGENT_MESSAGING_SLACK_SIGNING_SECRET`. The existing Socket Mode
  `omnigent-slack` integration remains separate.
- **Telegram:** set the webhook to `/v1/messaging/webhooks/telegram` with
  `secret_token` matching `OMNIGENT_MESSAGING_TELEGRAM_WEBHOOK_SECRET`.
- **Discord:** set the Interactions Endpoint URL to
  `/v1/messaging/webhooks/discord` and set
  `OMNIGENT_MESSAGING_DISCORD_PUBLIC_KEY`. Ordinary message ingestion needs the
  privileged Message Content intent or a bot/gateway process feeding the
  adapter; the HTTP endpoint verifies interactions and gateway-shaped message
  fixtures.
- **WhatsApp:** point the Cloud API webhook at
  `/v1/messaging/webhooks/whatsapp`, set
  `OMNIGENT_MESSAGING_WHATSAPP_APP_SECRET` and
  `OMNIGENT_MESSAGING_WHATSAPP_VERIFY_TOKEN`.

### Outbound text replies (Slack and Telegram pilot)

Outbound replies are opt-in per channel with `replies_enabled: true`. When
enabled, a completed turn in a remote-mapped session automatically enqueues a
thread-bound text reply to the channel that started the conversation. The
production transport sends Slack `chat.postMessage` (or `chat.update`) with
`OMNIGENT_MESSAGING_SLACK_BOT_TOKEN` and Telegram `sendMessage` (or
`editMessageText`) with `OMNIGENT_MESSAGING_TELEGRAM_BOT_TOKEN`. Tokens are read
from the environment at send time; tests use `httpx.MockTransport` and never
perform real provider calls.

Discord and WhatsApp advertise `outbound_text_replies: false` in their adapter
capabilities and reject enabling outbound replies; their limitations say
outbound replies are not wired. The preview formatter still renders their
request shape for destination previews only.

A lazily started delivery worker sends due replies while the
`universal_messaging` flag is on. It stops itself and unregisters reply hooks
when the flag turns off, and starts again on the next messaging trigger when
the flag is on. Transient failures retry with provider `Retry-After` or bounded
backoff; permanent failures and exhausted retries are terminal. Before every
attempt the worker rechecks the feature flag, channel status, pairing status
and `replies_enabled`, marking stale deliveries `denied` with `access_revoked`
or `channel_disconnected` instead of sending. Disconnecting or revoking a
channel also denies its pending deliveries.

## Pairing and identity boundaries

1. The bot owner configures a destination with
   `POST /v1/bots/{bot_id}/channels` and creates a short-lived pairing code with
   `POST /v1/bots/{bot_id}/channels/{channel_id}/pairing-code`.
2. The messaging account sends `pair <code>` in that channel. The verified
   webhook consumes the single-use code and creates an explicit pairing for the
   provider workspace and external sender.
3. Inbound messages resolve the destination channel, the explicit pairing and
   the `(provider, workspace, channel, thread, pairing)` mapping to a bot
   session. Two users in the same group channel have separate pairings and
   session mappings even in one thread.
4. Before dispatch, the server reuses the existing owner-private session check
   (`require_owned_session`) and verifies the pairing belongs to the channel's
   bot and owner. Unpaired senders, revoked pairings and revoked channels are
   denied.
5. Non-home channel sessions are created with the bot no-memory label and the
   remote-channel label. Their system instructions omit private memory, core
   memory, shared profile, linked project digests and the bot roster; bot memory
   capture hooks skip them; and both `/v1/bots/*` and `/v1/memory/*` tool routes
   refuse a runner call from such a session. Only an explicit 1:1 DM channel
   with `session_scope: "home"` uses the bot's private Home Chat, and only after
   the owner's private-access grant is validated on creation and every dispatch.

Every remote message is wrapped in a defanged `<omni_remote_message>` envelope
with provenance. The builder receives no bot memory or project digest.

## Channel settings and management

- `GET /v1/bots/{bot_id}/channels` — list destinations.
- `POST /v1/bots/{bot_id}/channels` — configure/reactivate a destination.
- `PATCH /v1/bots/{bot_id}/channels/{channel_id}` — update `content_visibility`,
  attachment limits, `session_scope`, `replies_enabled`, `require_tool_approval`,
  `show_tool_details` and hourly delivery rate limit.
- `GET /v1/bots/{bot_id}/channels/{channel_id}/preview` — destination preview
  and provider capabilities/limitations; never sends.
- `DELETE /v1/bots/{bot_id}/channels/{channel_id}` — disconnect.
- `POST /v1/bots/{bot_id}/channels/{channel_id}/revoke` — revoke the channel and
  its sender pairings in that destination.
- `GET /v1/bots/{bot_id}/pairings` and
  `DELETE /v1/bots/{bot_id}/pairings/{pairing_id}` — list/revoke pairings.
- `GET /v1/bots/{bot_id}/channels/{channel_id}/deliveries` and
  `POST /v1/bots/{bot_id}/channels/{channel_id}/deliveries` — delivery ledger.
- `GET|POST /v1/messaging/webhooks/{provider}` — verified provider webhooks.

Content visibility strips `<private>`, `<private_memory>` and `<secret>` blocks
and, unless `show_tool_details` is on, `<tool_result>`/`<tool_call>` blocks from
outbound text. Remote actions require an explicit approval gate; when the server
has no approval gate configured, the action is denied (`approval_unavailable`).

## Delivery ledger

Outbound delivery attempts are persisted with an idempotency key and content
digest, attempts, next-attempt time, last error and provider message ID. A
rolling hourly per-channel limit rejects new deliveries with HTTP 429 and
`Retry-After`. Transient failures retry with the provider's `Retry-After` or
bounded exponential backoff; permanent failures are terminal. Provider message
IDs recorded by the ledger and bot-authored events are ignored on inbound to
prevent echo loops. Delivery receipts update the matching ledger entry without
changing its send status.

The default outbound transport performs no network calls and records a
retryable `outbound_transport_unavailable` result. Tests inject a recording
transport.

## Retention

- Inbound dedupe events expire after 7 days.
- Pairing codes expire after 10 minutes (max 1 hour requested).
- Terminal delivery ledger rows expire after 90 days.
- Deleting an account removes its messaging channels, pairings, codes, thread
  mappings, dedupe events and delivery rows in the account-deletion transaction.

## Known limitations

- Pilot text-only by default: inbound attachments are disabled until a channel
  enables them with bounded count, size and media types; outbound uploads are
  not implemented.
- Slack and Telegram do not provide native delivery receipts; their receipt
  parsing exists for fixtures/transports that add downstream receipts.
- Discord message ingestion over HTTP requires gateway-fixture payloads or a bot
  process; interactions are verified directly.
- WhatsApp has no native edits, one media attachment per message, 16 MB media
  cap, and business-initiated messages outside the 24-hour window need approved
  templates.
- Automatic replies are text-only and wired only for Slack and Telegram;
  Discord/WhatsApp expose previews and limitations but reject outbound replies.
  The worker starts lazily on messaging activity and stops when the flag turns
  off; no loop runs while the flag is off.
- Remote-channel sessions are memory/tool isolated; explicit owner DM Home Chat
  opt-in shares the private Home Chat session only with validated owner-private
  permissions.
- No UI changes are included in this server-side pilot.
