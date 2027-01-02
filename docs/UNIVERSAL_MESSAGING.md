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

Every remote message is wrapped in a defanged `<omni_remote_message>` envelope
with provenance. The builder receives no bot memory or project digest.

## Channel settings and management

- `GET /v1/bots/{bot_id}/channels` — list destinations.
- `POST /v1/bots/{bot_id}/channels` — configure/reactivate a destination.
- `PATCH /v1/bots/{bot_id}/channels/{channel_id}` — update `content_visibility`,
  attachment limits, `session_scope`, `require_tool_approval`,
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
- No background delivery worker is started: callers or deployment wiring drive
  `attempt_due_deliveries` / `attempt_delivery` with an injected transport.
- No UI changes are included in this server-side pilot.
