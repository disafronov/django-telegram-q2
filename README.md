# django-telegram-q2

A reusable Django app that turns a Telegram bot into a durable, queue-backed
pipeline: inbound events are buffered, turned into `Job` records, processed by
a worker you supply, and the result is delivered back to the chat — all driven by
[django-q2](https://github.com/django-q2/django-q2) task scheduling.

```text
Telegram ──► intake (webhook or polling) ──► IntakeBuffer (debounced Update list)
                                                   │
                                                   ▼
                                     Job (JSON Update list) ──► processing worker (your code)
                                                                        │
                                                                        ▼
                                                      raw_output (TelegramMethod list) + JobAttachment
                                                                        │
                                              telegram_deliver ◄────────┘
                                                   │
                                                   ▼
                                              Telegram
```

## Features

- **At-least-once, resumable pipeline.** Every message becomes a `Job` with
  explicit `processing_*` / `delivery_*` timestamps and database-level
  check constraints, so a crashed worker or dropped task is safe to retry.
  Delivery retries may produce duplicates after an ambiguous interruption.
- **Per-subscriber FIFO.** Jobs of one subscriber — `(bot, chat, user)` —
  are processed and delivered in creation order through two independent
  sequences. Different subscribers, and processing versus delivery, run in
  parallel without global locks.
- **ACK before processing.** The service reaction is a real pipeline stage: a
  Q2 chain runs `telegram_ack` first, and `ready_for_processing()` additionally
  requires the persisted `ack_finished_at`. A failed reaction call never blocks
  processing. The lifecycle continues with a separate `telegram_ack_cleanup`
  stage: a second chain removes the service reaction after processing and
  before delivery, and `ready_for_delivery()` requires
  `ack_cleanup_finished_at`.
- **Commands and callback queries.** Plain text, Telegram bot commands, and
  inline keyboard callbacks all become native aiogram `Update` payloads in
  `Job`s. Commands are recognised by Telegram's `bot_command` entity and
  matched against the bot's own usernames; callback queries are acknowledged
  with `answerCallbackQuery`. Only plain text is debounced — every event still
  follows the same processing and delivery sequences.
- **Native aiogram events.** `Job.raw_input` and `IntakeBuffer.updates` store
  the original Telegram updates as JSON payloads produced by aiogram's own
  serializer. No custom event classes, extracted-text fallbacks, or
  package-specific event types are used.
- **Native aiogram methods out.** `Worker.process()` returns
  `aiogram.methods.TelegramMethod` instances. The package serializes them,
  persists them before delivery, and executes them through the same aiogram
  `Bot` used for transport — no package-specific response types.
- **Durable attachments.** `BufferedInputFile` payloads are stored in
  `JobAttachment` rows (database binary or Django Storage) and reattached to
  methods at delivery time. File IDs and URL strings stay plain strings.
- **Resumable delivery.** `Job.delivery_cursor` records the next operation to
  execute, so retrying delivery resumes after the last confirmed Telegram call
  instead of repeating the whole sequence.
- **Automatic retry for temporary failures.** Flood control, network, and
  Telegram 5xx errors are retried with capped exponential backoff and positive
  jitter; a Telegram `retry_after` is always honored. Retries are scheduled as
  one-off Q2 tasks, so a backoff never occupies a worker. Terminal errors stop
  immediately and keep the saved cursor.
- **Idempotent intake.** Durable per-bot update receipts deduplicate Telegram
  retries across both webhook and polling transport paths before buffering.
- **Webhook *and* long-polling ingest.** `telegram_setup` heals/registers the
  webhook and transparently falls back to polling when Telegram reports errors
  or the public `BASE_URL` is unavailable. The two never race (a `409` from
  Telegram is tolerated).
- **Event debouncing.** Each `Bot` controls its own window through
  `intake_debounce_seconds`. A positive value groups consecutive plain messages
  of one subscriber into a single `Job` as an ordered list of unmodified
  aiogram `Update` objects, so a multi-line thought is processed as one unit
  without losing event data. The default `0` turns grouping off: every accepted
  Update becomes its own `Job` immediately.
- **Encrypted secrets at rest.** Bot API tokens and webhook secrets are stored
  with deterministic AES-SIV encryption (`FIELD_ENCRYPTION_KEY`), while still
  allowing exact-match lookups.
- **Shipped admin + migrations.** `Bot` and `Job` are registered with the
  admin, including "retry job", "retry delivery" and "rotate webhook secret"
  actions. `Job` is read-only in the admin except for deletion, which follows
  the standard `delete_job` permission; deleting a Job cascades to its
  attachments and removes Storage files after commit. `IntakeBuffer` is an
  internal staging model and is not registered. Migrations are included.
- **Zero worker assumptions.** The package owns transport and scheduling; you
  implement `process()` and point `Q2_PROCESSING_FUNC` at it.

## Requirements

- Python **3.11**, **3.12**, **3.13**, or **3.14**
- Django **>= 5.2, < 6.0**
- django-q2 **>= 1.11.1, < 2.0** (and its broker — Redis/ORM/…). The ACK →
  processing and ACK cleanup → delivery chains need `async_chain` and result
  saving; see [ACK before processing](#ack-before-processing).
- `cryptography`, and `aiogram` **>= 3.34** (declared as dependencies); the
  bot identity comes from the SDK's `getMe` result, which reports the
  active usernames in that version
- **PostgreSQL recommended** for production (the pipeline relies on
  `SELECT … SKIP LOCKED`; SQLite works for local development and tests).

## Installation

```console
uv add django-telegram-q2
# or
pip install django-telegram-q2
```

## Quick start

### 1. Apps and URLs

```python
# settings.py
INSTALLED_APPS = [
    # … Django apps …
    "django_q",                       # django-q2
    "django_telegram_q2.telegram",    # this app (app label: "telegram")
]

# urls.py
from django.urls import include, path

urlpatterns = [
    path("", include("django_telegram_q2.telegram.urls")),  # exposes /webhook/
]
```

The webhook endpoint is exposed at `/webhook/` (no `app_name` namespace).

### 2. Configure django-q2

The package schedules its work through django-q2, so a `Q_CLUSTER` config is
required. See the django-q2 docs for broker options (Redis/ORM/etc.) and run a
cluster (`manage.py qcluster`).

### 3. Required settings

```python
import os

# 32-byte key, hex-encoded (64 hex chars).
# Generate: python -c "import secrets; print(secrets.token_bytes(32).hex())"
os.environ["FIELD_ENCRYPTION_KEY"] = "…64-hex-chars…"

# Public base URL used to register webhooks. Leave empty to use polling only.
BASE_URL = "https://bot.example.com"

# Processing function — dotted path to a callable taking one int (job_pk).
Q2_PROCESSING_FUNC = "myproject.workers.process_job"

# Managed Q2 schedule intervals (in minutes).
Q2_TELEGRAM_SETUP_MINUTES = 5
Q2_TELEGRAM_INGEST_MINUTES = 1
Q2_TELEGRAM_DELIVER_MINUTES = 1
Q2_TELEGRAM_INTAKE_FLUSH_MINUTES = 1
Q2_PROCESSING_MINUTES = 1

# Webhook health management.
WEBHOOK_COOLDOWN_SECONDS = 300
WEBHOOK_FALLBACK_PENDING_THRESHOLD = 100

# How long a claimed-but-unfinished Job stays stuck before being reset (seconds).
Q2_PROCESSING_STALE_JOB_SECONDS = 3600
Q2_DELIVERY_STALE_JOB_SECONDS = 3600

# Attachment storage: "database" (default) or "storage".
TELEGRAM_ATTACHMENT_STORAGE_BACKEND = "database"

# Django STORAGES alias used when the backend is "storage".
TELEGRAM_ATTACHMENT_STORAGE = "default"

# Optional delivery retry policy (defaults shown). MAX_RETRIES counts retries
# after the initial attempt; 0 disables automatic retries for temporary errors.
TELEGRAM_DELIVERY_MAX_RETRIES = 5
TELEGRAM_DELIVERY_RETRY_BASE_SECONDS = 30
TELEGRAM_DELIVERY_RETRY_MAX_SECONDS = 600
TELEGRAM_DELIVERY_RETRY_JITTER = 0.2
```

### 4. Migrate

```console
python manage.py migrate
```

Migrations for the `telegram` app are shipped, so no `makemigrations` is needed
for the package models.

## Models

| Model | Purpose |
| --- | --- |
| `Bot` | One Telegram bot: encrypted `telegram_api_token`, the native `telegram_bot_id` and `telegram_usernames` fetched from `getMe`, per-bot `intake_debounce_seconds` and `ack_reaction`, `webhook_secret`, poll `telegram_update_offset`, webhook state. |
| `TelegramUpdateReceipt` | Internal idempotency receipt keyed by bot and Telegram `update_id`. |
| `Job` | One pipeline execution: `raw_input` (JSON list of aiogram `Update` payloads) → `raw_output` (JSON list of aiogram `TelegramMethod` payloads; NULL only until processing finishes; for a processing failure it is the error message) + `processing_error` → delivery state. `bot_id` + `chat_id` + `user_id` identify the subscriber, `message_id` is the last accepted message, `ack_finished_at` records that the ACK attempt finished, `ack_reaction` snapshots the service reaction it actually set, `ack_cleanup_finished_at` records that the cleanup attempt finished, `delivery_cursor` tracks the next operation to execute, `delivery_attempt_count` counts failed attempts for that operation, and `delivery_next_retry_at` is the earliest allowed retry. Carries DB-level check constraints and partial indexes for queue queries. |
| `JobAttachment` | Durable `BufferedInputFile` content keyed by `attach://` identifier and scoped to its `Job`; stores bytes either in a `BinaryField` or through a `FileField`/Django Storage. |
| `IntakeBuffer` | Mutable accumulator of consecutive events before a `Job` is created; one open buffer per subscriber (`bot` + `chat_id` + `user_id`). `message_id` points at the most recently appended message, and `updates` holds the ordered JSON payload list. |

`Job.objects` is a `JobQuerySet` with `ready_for_processing()`,
`awaiting_ack()`, `awaiting_ack_cleanup()`, `stale_processing(cutoff)`,
`ready_for_delivery()` and `stale_delivery(cutoff)` for queue queries.

## How the pipeline runs

1. **Intake.** Either the `/webhook/` view (when a webhook is registered) or
   `telegram_ingest` (long-polling) calls `accept_telegram_update`. It atomically
   records `(bot, update_id)` and ignores an update already accepted through
   either transport. Three kinds of events are supported, all as native
   `aiogram.types.Update`:

   - a plain text message enters the debounce buffer of its subscriber —
     `(bot, chat_id, user_id)`, all native Telegram numeric identifiers;
   - a message carrying a `bot_command` entity addressed to this bot flushes
     that buffer and becomes a `Job` of its own;
   - a callback query carrying a chat message flushes that buffer and becomes a
     `Job` of its own, attributed to the user who pressed the button.

   Messages of different users in one group chat get separate buffers and
   separate Jobs. Plain text within the owning Bot's
   `intake_debounce_seconds` of the previous accepted message is appended to
   the open buffer and advances its `message_id`; otherwise the buffer is
   flushed into a `Job` first. The interval is a silence window after the last
   accepted message and runs on the local acceptance clock
   (`IntakeBuffer.last_received_at`), recorded after the subscriber's buffer
   lock. Telegram `message.date` is informational and never decides a boundary,
   so delayed delivery cannot close a buffer early. Because acceptance is a
   local event, the same messages may group differently when they reach the
   transport at different times; the package does not claim identical grouping
   across those timings. With `intake_debounce_seconds = 0` every accepted
   Update becomes its own `Job` immediately and no delayed flush is scheduled.
   Commands and callback queries are never debounced, so the preceding buffer
   always becomes an earlier `Job` and the next plain message starts a new
   buffer. A buffered message is never dropped when the setting changes: the
   periodic flush and the next message apply the current value to the open
   buffer. The stored payload is the original update unchanged; grouping only
   appends it in arrival order. A bot whose `telegram_usernames` is still empty
   accepts no events.
2. **ACK → processing.** A `post_save` signal on the new `Job` enqueues one Q2
   chain — `telegram_ack(job_pk)` followed by `Q2_PROCESSING_FUNC(job_pk)` —
   from `transaction.on_commit()`. Processing starts only after the ACK
   attempt returned, and `Worker.run` additionally refuses any Job whose
   `ack_finished_at` is still empty. `Worker.run` restores the stored payloads
   into native `aiogram.types.Update` objects, calls your `process()`,
   serializes the returned `TelegramMethod` list and attachments, and only then
   persists `processing_finished_at`. A serialization failure is stored as
   `processing_error`, so no delivery of a partially written result occurs.
3. **ACK cleanup → delivery.** A second signal enqueues one Q2 chain —
   `telegram_ack_cleanup(job_pk)` followed by `telegram_deliver(job_pk)` — and
   hands the next processing-ready Job of the same subscriber to Q2. Cleanup
   removes the service reaction from the Job's source message and must finish
   before delivery: `ready_for_delivery()` requires
   `ack_cleanup_finished_at`, and a database constraint rejects a delivery
   claim without it.
4. **Delivery.** `telegram_deliver` restores the stored methods and their
   `BufferedInputFile` attachments, then executes them sequentially through
   `run_bot()`. After each confirmed Telegram call it advances
   `Job.delivery_cursor`. A processing error uses the same persistent
   sequence: `raw_output` holds only the error message. Temporary Bot API failures
   (`TelegramRetryAfter`, `TelegramNetworkError`, `TelegramServerError`) are
   retried with exponential backoff: the failed-attempt counter and the next
   retry time are stored on the Job, and a one-off Q2 `Schedule.ONCE` re-runs
   `telegram_deliver` after the delay. Other failures are terminal: they record
   `delivery_error`, count the failed attempt, clear the retry time, mark the
   attempt finished, and re-raise. A claimed delivery that ends without either
   a result or an error is
   reset after `Q2_DELIVERY_STALE_JOB_SECONDS` and retried by the periodic
   delivery task. This is at-least-once delivery: an interruption between a
   successful Telegram call and the cursor update may repeat that operation.

### Bot identity and command matching

Telegram recognises a command only at the start of the message text and marks it
with a `bot_command` `MessageEntity`. The package uses that entity exclusively:
a `bot_command` entity at offset `0` makes the message a command, and a text that
merely starts with `/` without the entity stays a plain message. The entity also
delimits the command token, so a username suffix and arguments never have to be
guessed. The original update is never modified: the username and arguments stay
in the stored text, and interpreting them is the application's job.

`Bot.telegram_bot_id` holds the native Telegram identifier of the bot the record
is bound to, and `Bot.telegram_usernames` holds the usernames it answers to, both
reported by the installed aiogram version's `getMe` (`Bot.me()` for the id,
`Bot.usernames()` for the main username followed by the active ones). The id is
NULL until the first successful identity fetch: nothing is derived from a token
before Telegram confirmed it. Usernames are stored in their original spelling;
only the comparison is case-insensitive. Credentials count as confirmed only
when both halves are present: a non-NULL `telegram_bot_id` and a non-empty
`telegram_usernames`. `Bot.credentials_confirmed` expresses that rule in Python
and `Bot.confirmed_credentials_q()` expresses it for ORM queries, so intake,
polling, ACK, delivery, and the webhook lifecycle apply the same check. A bot
without a confirmed identity may only answer `getMe`: no event is accepted and
no other Telegram call is made for it. The command rules
are:

- `/start` and `/start argument` are commands for the bot that received them;
- `/start@bot_username` is accepted only when the username is one of the bot's
  usernames;
- a command addressed to another bot is ignored before any `IntakeBuffer` row or
  `Job` is created, and it does not consume the update receipt;
- a message without a `bot_command` entity, including one with an entity at a
  non-zero offset, is a plain text message.

`telegram_setup` fetches the identity for every enabled bot, regardless of
whether the bot uses a webhook or polling. `telegram_ingest` additionally
fetches it when a bot has no identity yet, before it polls. The rules are
deliberate about failure:

- the first successful `getMe` binds the record to that Telegram bot id and
  stores its usernames;
- a later `getMe` that reports the same bot id replaces the stored usernames;
- a temporary `getMe` failure keeps the last confirmed identity, so an API
  hiccup never disables an identified bot;
- an empty username list is stored as an empty list and blocks intake and every
  other Telegram call of the pipeline, because commands cannot be matched and
  the token is not proven to belong to this bot;
- changing `telegram_api_token` clears `telegram_usernames` but keeps
  `telegram_bot_id`, so no event is accepted until the new token is confirmed
  for the same bot.

The identity is read-only in the Django admin. There is no separate periodic
identity task; the existing `telegram_setup` schedule refreshes it. No Bot row
lock is held while `getMe` or a webhook API call runs.

**Rotating the token vs. changing the bot.** A `Bot` row is one Telegram bot,
not a set of credentials:

- **Rotating the token of the same bot** is allowed. The confirmation is
  cleared, the next `getMe` reports the stored `telegram_bot_id`, and the new
  usernames are stored. The poll offset, `webhook_secret`, webhook timestamps,
  update receipts, Jobs, and intake buffers are all kept; the next
  `telegram_setup` cycle re-registers the webhook with the new token.
- **A token of another Telegram bot is refused.** `getMe` reports a different
  bot id, the stored `telegram_bot_id` and usernames are not overwritten, the
  confirmed usernames are cleared, and the mismatch is logged without the token.
  Intake, polling, webhook registration, ACK, and delivery all stay blocked, so
  no event and no outgoing operation is performed with the other bot's token.
  Restoring the correct token confirms the identity again. Use a separate `Bot`
  row for a different Telegram bot; the package never moves a record between
  bots and never transfers history between them.

Before the first successful `getMe` the record has no identity yet: the id is
NULL and the token is not used by the pipeline. Only the identity fetch itself
runs for such a bot — `telegram_setup` calls `getMe` every cycle, and
`telegram_ingest` calls it before polling. The webhook answers `503`, polling is
skipped, ACK leaves the attempt unfinished, and delivery neither claims nor
executes a Job until `getMe` reports the bot id and a username. For an existing
row created before `telegram_bot_id` was introduced, the first `telegram_setup`
cycle binds the id, which unblocks the record automatically.

### Per-subscriber FIFO sequences

A subscriber is the composite key `(bot_id, chat_id, user_id)`. Chat and user
identifiers come directly from the native aiogram objects: `chat_id` is the
Telegram chat id (negative for groups and channels), `user_id` is the sender's
Telegram user id, and `message_id` is the last accepted message. For a callback
query `chat_id` and `message_id` come from the message carrying the keyboard,
while `user_id` is the user who pressed the button — not the sender of that
message. Events that cannot be attributed to a subscriber — a message without
`from_user`, or an inline callback query that only carries `inline_message_id`
and no chat — are ignored at intake instead of being stored under a fabricated
identifier. There is no separate subscriber model; the key is a database index
on `Job` and `IntakeBuffer`.

Each subscriber owns two independent logical sequences, both ordered by
`(created_at, id)`:

- **Processing.** A Job is claimable only after every earlier Job of the same
  subscriber has finished processing, including one that ended with
  `processing_error`. Processing does not wait for the previous Job's delivery.
- **Delivery.** A Job is claimable only after its own processing and ACK
  cleanup are finished, every earlier Job of the same subscriber has finished
  delivery, and the existing readiness rules hold (`delivery_next_retry_at`
  included). An earlier Job whose processing is unfinished blocks delivery too.
  A terminal delivery failure finishes the stage; a temporary failure keeps it
  unfinished, so later Jobs wait for the retry.

The same predicates (`Job.objects.ready_for_processing()` and
`ready_for_delivery()`) are used by direct `job_pk` calls, the periodic
`telegram_deliver` / processing polls, stale-claim recovery, scheduled delivery
retries, and admin retry actions. They are correlated `Exists` checks over the
partial indexes `tg_job_fifo_processing_idx` and `tg_job_fifo_delivery_idx`, so
the database decides the order rather than the Django Q2 broker.

Concurrency relies on row locking. Claims use `select_for_update()` with
`skip_locked=True` and `of=("self",)`: only the Job row is locked, so the joined
`Bot` row never serializes unrelated subscribers that share the bot. A locked or
already-claimed earlier Job still blocks its successors because the FIFO
predicate depends on committed stage completion, not on whether a row is
locked. A second guard excludes a subscriber whose same stage is already claimed
by another Job, so a reopened historical Job cannot run in parallel with a Job
that is currently in flight. Intake creation is
serialized per subscriber by the partial unique constraint on open buffers plus
a lock on the subscriber's newest Job, so an earlier Job cannot become visible
after a later Job was already claimed. Commands and callback queries pass
through the same open buffer row — they lock or create it, flush it, and create
their own buffer that is flushed in the same transaction — which is what keeps
their Job creation ordered against a concurrent plain message and against
another direct event. There are no global processing or delivery locks:
different users of one chat, one user across chats, and one user across bots are
independent.

When a stage finishes (success, processing error, or terminal delivery error),
`transaction.on_commit()` hands the next ready Job of that subscriber to Q2
through the existing task functions. A temporary delivery failure schedules only
its own retry and does not advance the delivery sequence. Repeated or stale
hand-offs are harmless: each task re-checks the readiness predicates, and the
periodic tasks remain the backstop when an immediate hand-off is lost.

Retrying a historical Job from the admin reopens it at its original position.
Later Jobs that already finished stay finished; they are not reordered or
re-run. Any later Job that is still unfinished waits for the reopened Job,
because FIFO is defined by Job creation order. `created_at` is never rewritten
and no additional sequence numbers exist.

Admin retries are transactional and take the same subscriber sequence locks as
claims and Job creation. A Job whose processing or delivery stage still holds a
claim is skipped, and its attachments are kept. Retrying for processing skips a
Job with an active processing **or** delivery claim; retrying for delivery skips
a Job with an active delivery claim. A crashed claim is skipped until stale
recovery releases it. The admin message reports how many Jobs were reopened and
how many were skipped.

SQLite used by the default test run ignores `select_for_update()`, so the
ordering tests prove predicate and hand-off logic, not row-level concurrency.
Concurrent-claim behavior is provided by PostgreSQL, where the locks and
`SKIP LOCKED` are effective.

### ACK before processing

Creating a Job schedules **one** django-q2 chain, from
`transaction.on_commit()`:

```text
telegram_ack(job_pk)  ->  Q2_PROCESSING_FUNC(job_pk)
```

django-q2 enqueues the next chain element from its monitor after the previous
task result is saved, so processing is queued only after the ACK attempt
returned. This requires `Q_CLUSTER["save_limit"] >= 0` (the default) and tasks
enqueued without `save=False`: with a negative save limit, django-q2 skips
saving a successful result and therefore never enqueues the next chain element.
The package requires django-q2 `>= 1.11.1`, the version whose chain
implementation and result saving are covered by its tests.

The chain is a scheduling aid, not the guarantee.
`JobQuerySet.ready_for_processing()` requires
`ack_finished_at IS NOT NULL`, and that predicate is shared by direct
`job_pk` calls, the periodic processing poll, FIFO hand-off, stale-claim
recovery, and the admin retry action. A chain that is lost, duplicated, or
reordered can therefore delay processing, but never let it bypass the ACK.

A plain message or command is acknowledged with the owning Bot's
`ack_reaction` on its source message. An empty value disables the service
reaction without cancelling the ACK stage: the attempt still finishes and keeps
its place before processing. A callback query is acknowledged with a native
`answerCallbackQuery` that carries only the callback query identifier: no
automatic text, no alert, no reaction on a message that holds an inline
keyboard. That answer is independent of `ack_reaction`, and it does not wait for
earlier Jobs of the subscriber: FIFO governs processing and delivery, not the
acknowledgement of an event.

`Job.ack_finished_at` records that the **attempt** finished, whatever its
outcome:

- the reaction was set, or the callback query was answered;
- the Bot API call failed (logged, not raised);
- the Bot's `ack_reaction` is empty, so no reaction was set;
- the Job has no `message_id` to react to;
- the cleanup stage already finished, so a stale ACK task must not revive the
  reaction.

When the reaction call succeeds, the ACK task stores the exact emoji in
`Job.ack_reaction`. That snapshot is what the separate cleanup stage uses, so
clearing or changing `Bot.ack_reaction` after the acknowledgement can neither
leave the service reaction behind nor remove a reaction the package never set.

There is no ACK attempt counter, no ACK error field, and no separate ACK queue:
one auxiliary attempt per Job is enough, and business processing never depends
on Telegram accepting the acknowledgement.

The ACK task locks the Job row with `select_for_update(skip_locked=True)` before
touching the message. A duplicate or concurrent execution finds the row already
claimed or already acknowledged and does nothing, so one Job gets at most one
reaction call. The row stays locked while the Bot API call runs; that is a
single short auxiliary request. A concurrent claim skips the row through the
existing `SKIP LOCKED` rule, and an admin retry waits for the ACK transaction
like for any other open claim. Intake of the *same* subscriber also briefly
waits when it flushes a buffer that must lock the newest Job, so the price of
the exclusivity is one resolved Bot API call per subscriber, not a global
lock.

**Recovery.** If a chain is lost (for example, the worker died between
executing the ACK task and saving its result), the periodic processing poll
re-plans the chain for every `Job.objects.awaiting_ack()` row. Only the
processing head of each subscriber queue is returned: a later Job cannot be
processed before the head anyway, and this keeps recovery from enqueueing one
chain per pending Job on every poll. A re-planned chain runs the ACK attempt
again only when `ack_finished_at` is still empty; a Job whose ACK already
finished is handed to processing without repeating it.

### ACK cleanup before delivery

Processing completion schedules a second chain from `transaction.on_commit()`:

```text
telegram_ack_cleanup(job_pk)  ->  telegram_deliver(job_pk)
```

`telegram_ack_cleanup` removes the reaction that the ACK attempt actually set
from the Job's own source message. It runs only after
`processing_finished_at` is recorded and finishes the attempt before any
delivery claim. The chain is again a scheduling aid, not the guarantee:
`ready_for_delivery()` requires `ack_cleanup_finished_at IS NOT NULL`, and the
`tg_job_delivery_started_requires_ack_cleanup` constraint rejects a delivery
claim without it. A lost, duplicated, or reordered chain can delay delivery but
never start it before the cleanup or run cleanup after delivery began.

The task follows the ACK attempt's rules:

- it locks only the Job row (`select_for_update(skip_locked=True)` with
  `of=("self",)`), so the Bot row and other subscribers stay available;
- it uses the saved `Job.ack_reaction`, never the current `Bot.ack_reaction`;
- it removes the reaction only from `(Job.chat_id, Job.message_id)`;
- an empty snapshot, a missing `message_id`, or a callback query finishes the
  attempt without any Telegram call;
- a Bot without a confirmed identity leaves the attempt unfinished, and the
  delivery poll re-plans the chain after confirmation;
- a Telegram error is logged and still finishes the attempt; it never blocks
  the processing result, the error message, or later delivery;
- `ack_cleanup_finished_at` records that the **attempt** finished, whatever its
  outcome, and makes a duplicate or late task idempotent. A late task cannot
  remove a reaction that the application set during delivery, because delivery
  could not start before the attempt finished and the finished state short-
  circuits every replay.

`raw_output` never contains a service reaction removal. Only the operations
returned by the application are stored, and an application `SetMessageReaction`
— whether a set or an explicit removal — is an ordinary delivery operation with
the normal cursor, retry, and terminal-failure rules.

**Recovery.** If the cleanup result is lost, the periodic `telegram_deliver`
poll re-plans `ACK cleanup → delivery` for `Job.objects.awaiting_ack_cleanup()`.
Only the delivery head of each subscriber is selected, so recovery does not
enqueue one duplicate chain per pending Job on every cycle. No dedicated
cleanup scheduler is added.

`telegram_setup`, `telegram_ingest`, `telegram_deliver`,
`telegram_flush_intake_buffers` and your processing function are all managed
**Q2 schedules** created on `post_migrate` and protected from admin drift (any
edit is reverted, any delete is recreated) via `pre_save`/`post_delete`
handlers.

Telegram Bot API calls, incoming update deserialization, and outgoing method
serialization are delegated to [aiogram](https://github.com/aiogram/aiogram).
Incoming payloads are produced by aiogram's JSON-compatible object dumper and
restored with `Update.model_validate`. Outgoing methods are serialized with
`deserialize_telegram_object()`, which adds the concrete `"method"` name; the
package restores them through a registry built from `aiogram.methods.__all__`
and `TelegramMethod.model_validate()`. Field aliases, nested objects, enums,
`Default` sentinels, and Telegram timestamps stay SDK-native. Each synchronous
Q2 task opens a short-lived event loop and a dedicated aiogram `Bot` session,
then closes the session before returning — no dispatcher, background process,
or persistent event loop is started.

## Implementing a worker

Subclass `django_telegram_q2.telegram.worker.Worker` and implement `process()`.
The worker receives `bot_id` and the restored, ordered `aiogram.types.Update`
objects — never ORM models or Telegram `Bot` instances. It returns native
`aiogram.methods.TelegramMethod` instances (or an empty list for a successful
result with no outgoing operations):

```python
# myproject/workers.py
from aiogram.methods import SendDocument, SendMessage
from aiogram.methods.base import TelegramMethod
from aiogram.types import BufferedInputFile, ReplyParameters, Update

from django_telegram_q2.telegram.worker import Worker


class EchoWorker(Worker):
    # Optional: restrict which Jobs are polled, and what to select_related.
    poll_filters: dict = {}
    poll_select_related: tuple[str, ...] = ()
    pk_select_related: tuple[str, ...] = ()

    def process(
        self,
        *,
        bot_id: int,
        updates: list[Update],
    ) -> tuple[list[TelegramMethod] | None, str | None]:
        texts = [
            update.message.text
            for update in updates
            if update.message is not None and update.message.text is not None
        ]
        if not texts:
            return [], None

        message = next(
            update.message for update in updates if update.message is not None
        )
        chat_id = message.chat.id
        reply_to = message.message_id
        answer = "\n".join(texts)

        # Return (methods, None) on success,
        # return (None, "error message") on a handled error (no re-raise),
        # or raise on an unexpected failure (re-raised by run()).
        if len(answer) <= 4096:
            return [
                SendMessage(
                    chat_id=chat_id,
                    text=answer,
                    reply_parameters=ReplyParameters(message_id=reply_to),
                )
            ], None

        return [
            SendDocument(
                chat_id=chat_id,
                document=BufferedInputFile(
                    answer.encode("utf-8"),
                    filename="response.txt",
                ),
                caption="Response is attached as a text file.",
                reply_parameters=ReplyParameters(message_id=reply_to),
            )
        ], None


def process_job(job_pk: int) -> None:
    EchoWorker().run(job_pk)
```

Multiple operations are executed in order; the example below sends a message
and then a document:

```python
return [
    SendMessage(chat_id=chat_id, text="Generating the report…"),
    SendDocument(
        chat_id=chat_id,
        document=BufferedInputFile(report_bytes, filename="report.pdf"),
        caption="Report",
    ),
], None
```

```python
# settings.py
Q2_PROCESSING_FUNC = "myproject.workers.process_job"
```

`Worker.run` handles Job selection, locking (`skip_locked`), transaction
management, stale-Job reset, deserializing `raw_input` into `Update` objects,
serializing the returned methods (including attachments), and persisting the
outcome before delivery is scheduled. Deserialization and serialization
failures are recorded on the `Job` as `processing_error` inside the same
error-handling block as worker failures.

## Attachments and supported InputFile types

The package supports:

- Telegram `file_id` strings;
- plain URL strings (Telegram downloads the file itself);
- `aiogram.types.BufferedInputFile`.

`BufferedInputFile` content is stored in `JobAttachment`, keyed by the
`attach://` identifier generated by aiogram. The original filename is kept.
At delivery time the package restores `attach://` references using the aiogram
method field annotations, including nested `SendMediaGroup.media` lists and
other nested file parameters. Only genuine file fields are resolved: an
ordinary text or caption value that happens to look like `attach://...` keeps
its literal value, even if an attachment with that identifier exists.

`FSInputFile`, `URLInputFile`, and arbitrary `InputFile` subclasses are **not**
supported as durable attachments: their content depends on a local path, a
remote URL, or custom behavior that cannot be reproduced from JSON. Returning
one raises an explicit serialization error; the Job records `processing_error`
and nothing is silently dropped. For those cases, return a file ID or URL
string instead, or implement a custom storage decision outside this package.

### Attachment storage backends

Two write backends are available:

```python
# Store bytes in the database (default).
TELEGRAM_ATTACHMENT_STORAGE_BACKEND = "database"

# Store bytes through Django Storage.
TELEGRAM_ATTACHMENT_STORAGE_BACKEND = "storage"
TELEGRAM_ATTACHMENT_STORAGE = "default"  # alias from settings.STORAGES
```

With `storage`, configure a dedicated alias if desired:

```python
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "attachments": {
        "BACKEND": "myproject.storage.ExternalStorage",
    },
}
TELEGRAM_ATTACHMENT_STORAGE_BACKEND = "storage"
TELEGRAM_ATTACHMENT_STORAGE = "attachments"
```

The backend choice affects only new writes. Each storage-backed attachment
records the Django Storage alias that was used to write its file in
`JobAttachment.storage_alias`. Reading and deleting that file always uses the
saved alias, so changing `TELEGRAM_ATTACHMENT_STORAGE` later does not make
existing attachments unreachable. `JobAttachment` enforces exactly one
populated storage field — and a saved alias for external files — both in
`clean()` and through a database check constraint; `b""` is valid database
content and is distinct from `NULL`.

Keep every previously used storage alias configured in `settings.STORAGES` for
as long as attachments written through it exist. The package can use a saved
alias only if Django can still resolve it; removing an alias makes the files
written with it unreadable and undeletable through the package.

For distributed deployments using `storage`, every web/worker/delivery process
must resolve the same storage aliases to shared storage with the same
credentials. A local `FileSystemStorage` path is not shared between hosts; use
the database backend or a shared external backend.

### Delivery replay and consistency limits

A Job that finished processing always has `raw_output`; the database enforces
this for successful results and failures alike, and an empty list is a valid
sequence. `processing_error` is only an explanation and is never needed to make
a Job deliverable.

`Job.delivery_cursor` is the index of the next operation, for a successful
result and for a processing error alike. Delivery restores only the operations
from the cursor onward and, within them, loads only the
attachments those operations actually reference. An attachment belonging to an
already delivered operation is neither loaded nor required on retry. The
remaining operations run in one `run_bot()` call over a single aiogram `Bot`
session; the cursor is persisted after each confirmed Telegram call and before
the next operation. On a temporary error the sequence stops, the confirmed
progress is kept, and the retry policy below decides whether to schedule
another attempt.

### Service reaction cleanup

The service reaction is a separate lifecycle stage, not part of application
output. When processing finishes, the `ACK cleanup → delivery` chain removes
the reaction that the ACK attempt set, records `ack_cleanup_finished_at`, and
only then lets delivery start. The rules for the source message identified by
`Job.chat_id` and `Job.message_id`:

- the cleanup is planned from `Job.ack_reaction`, the snapshot of what the ACK
  attempt actually set; a later change to `Bot.ack_reaction` has no effect;
- an empty snapshot means the package sets no reaction, so cleanup makes no
  Telegram call and finishes the attempt;
- a callback query is acknowledged with `answerCallbackQuery` and gets no
  reaction cleanup;
- a Job without `message_id` has nothing to clean up and finishes the attempt;
- a Bot without a confirmed identity keeps the attempt unfinished; the
  delivery poll re-plans it after `getMe` confirms the token.

A Telegram error while removing the reaction is logged and still finishes the
attempt. It has no retry policy of its own and never blocks the processing
result or the error message: delivery proceeds when the attempt is recorded,
regardless of the API result. This is deliberate; the cleanup is auxiliary and
the business result stays authoritative.

`raw_output` stores only what the application returned. An application
`SetMessageReaction` on the source message — a set or an explicit removal — is
an ordinary delivery operation: it runs after the cleanup, in application
order, with the same cursor tracking, automatic retry policy, and terminal
failure semantics as every other method. The package no longer inspects
application reactions, appends a removal, or reorders them.

Late and duplicate cleanup tasks are idempotent. Delivery cannot be claimed
until `ack_cleanup_finished_at` is set, and a duplicate sees the finished state
and returns without touching the message, so a reaction the application set
during delivery is never removed.

**Upgrade note.** Existing Jobs were processed when the removal was still part
of `raw_output`. Migration `0014_job_ack_cleanup_finished_at` marks every
already processed Job as cleanup-finished and leaves its stored operation list,
cursor, and retry state unchanged. It does not try to distinguish service
operations from application operations and never deletes data. If a processed
Job lacks a finished ACK or a stored sequence, the migration aborts instead of
guessing; see [Upgrading to 2.0](#upgrading-to-20).

### Automatic delivery retries

Only documented temporary Bot API errors are retried: `TelegramRetryAfter`,
`TelegramNetworkError`, and `TelegramServerError`. Every other exception —
including serialization, method-restoration, and missing-attachment errors — is
terminal and is never retried automatically. The exception type alone decides;
error text is never inspected. The same policy applies to every operation of a
`processing_error` sequence, including the error message.

`TELEGRAM_DELIVERY_MAX_RETRIES` counts retries after the initial attempt, and
`0` disables automatic retries. After the n-th failed attempt the delay is

```text
delay = min(max_seconds, base_seconds * 2 ** (n - 1))
delay = min(max_seconds, delay + random.uniform(0, delay * jitter))
```

A Telegram `retry_after` is a lower bound on the final delay: the next attempt
may be scheduled later than `max_seconds` but never earlier than Telegram
requested.

The counter belongs to the operation at `delivery_cursor`, not to the whole
Job. Confirming an operation advances the cursor and clears the counter, the
next retry time, and `delivery_error` in the same atomic update, so every
operation gets its own retry budget. The counter is read back from the database
when a failure is handled, because the Job instance was loaded before delivery
started and still holds the previous operation's value. On a temporary failure
the claim is released (`delivery_started_at` is cleared), the sanitized error
and the next retry time are stored, and a `Schedule.ONCE` row for
`telegram_deliver(job_pk)` is created in the same transaction. The Q2 worker is
not blocked during the backoff, and the handled failure returns normally so the
broker does not re-enqueue the task immediately.

The counter always means "failed attempts of the operation at the cursor".
A terminal failure counts its own attempt as well: with
`TELEGRAM_DELIVERY_MAX_RETRIES = 5` the Job ends with `6` after the budget is
exhausted, a permanent first failure leaves `1`, and `MAX_RETRIES = 0` leaves
`1` after a single failed delivery. Terminal failures still set
`delivery_error` and `delivery_finished_at`, schedule no retry, and keep the
cursor, so a manual retry resumes from the same point.

Jobs with a retry time in the future are invisible to delivery: the direct
`telegram_deliver(job_pk)` call, the periodic delivery task, and stale-claim
recovery all use the same readiness predicate. The periodic task stays the
backstop if a scheduled retry is lost or never runs. Django Admin "retry
delivery" keeps the cursor and attachments and resets the counter and retry
time; "retry job" additionally resets the cursor and deletes the previous
result and attachments. A leftover retry schedule cannot bypass these rules
because readiness is re-checked when the task runs.

A crash between a successful Telegram call and the cursor update can repeat
that operation; the package does not promise exactly-once delivery. A crash can
also happen after delivery but before `delivery_finished_at` is written, causing
a full resume from the cursor (already-completed operations before the cursor
are skipped).

For the database backend, attachments and the serialized result are written in
one transaction. Django Storage operations are not part of a database
transaction: files are written first, database rows are committed second, and
files created before a failed database commit are compensated (deleted). If
compensation itself fails, or a process crashes between the storage write and
the database commit/compensation, an orphan file can remain. There is no
periodic orphan-file cleanup task; reconcile storage separately if required.
Deleting a `Job` deletes attachment rows through `CASCADE`; physical Storage
files are deleted after the database deletion transaction commits, using the
alias saved on each attachment. Django Admin deletion uses the standard
`delete_job` permission check; `Job` creation and editing remain disabled.

Attachments are not deleted automatically after successful delivery; they
follow the normal `Job` lifecycle (including any project-specific cleanup).

## Webhook vs polling

- Set `BASE_URL` to a publicly reachable HTTPS URL. `telegram_setup` registers
  the webhook (with the per-bot `webhook_secret` sent as the
  `X-Telegram-Bot-Api-Secret-Token` header, which the view verifies).
- Both transports request the same `allowed_updates = ["message",
  "callback_query"]`. Commands are ordinary messages with a `bot_command`
  entity, so they need no separate update type. A webhook registered by an
  earlier release with only `["message"]` is treated as unhealthy and
  registered again, so callback queries are delivered without manual action.
- If `BASE_URL` is empty, or Telegram reports a webhook error / too many pending
  updates, the app deletes the webhook and falls back to `telegram_ingest`
  long-polling. After `WEBHOOK_COOLDOWN_SECONDS` it retries webhook
  registration.
- `telegram_ingest` polls only for bots whose identity is confirmed; it fetches
  a missing identity first and skips the bot when `getMe` fails. Updates fetched
  by a long poll are accepted only if, at commit time, the bot is still
  enabled, still uses the token the request was made with, and still has an
  identity. Otherwise the batch is dropped and the offset is not advanced, so
  nothing is accepted under a token that changed while the request was in
  flight. The Bot row is not locked while `getUpdates` runs.
- The view rejects any request without a matching secret header with `404`. The
  intake re-reads the Bot row inside its own transaction under a PostgreSQL
  `FOR SHARE` row lock and re-checks the secret, the enabled flag, and the
  identity, so a stale instance cannot accept an event after a token change or
  an identity invalidation. The lock lasts until the intake transaction ends;
  several intakes of one bot hold it together, so subscribers stay independent,
  while any update of the row — token, identity, `enabled`, or
  `webhook_secret` — waits for them to commit. Authorization, the identity
  check, and the recorded event therefore observe one state. SQLite has no row
  locks and relies on its transaction model instead. No Telegram call runs under
  the lock. When the current state does not authorize the event, the view
  answers `503`, which makes Telegram redeliver it after `telegram_setup` stored
  the current identity, instead of confirming and losing the update.

## Settings reference

| Setting | Required | Default | Description |
| --- | --- | --- | --- |
| `Q2_PROCESSING_FUNC` | yes | — | Dotted path to the processing entry function `(job_pk: int) -> None`. |
| `Q2_TELEGRAM_SETUP_MINUTES` | yes | — | Interval for `telegram_setup` (webhook health). |
| `Q2_TELEGRAM_INGEST_MINUTES` | yes | — | Interval for `telegram_ingest` (polling). |
| `Q2_TELEGRAM_DELIVER_MINUTES` | yes | — | Interval for `telegram_deliver` (drain deliveries). |
| `Q2_TELEGRAM_INTAKE_FLUSH_MINUTES` | yes | — | Interval for the intake-buffer safety flush. |
| `Q2_PROCESSING_MINUTES` | yes | — | Interval for your processing schedule. |
| `WEBHOOK_COOLDOWN_SECONDS` | yes | — | Quiet period after falling back to polling before retrying webhook. |
| `WEBHOOK_FALLBACK_PENDING_THRESHOLD` | yes | — | `pending_update_count` above which the webhook is considered unhealthy. |
| `Q2_PROCESSING_STALE_JOB_SECONDS` | yes | — | Age after which a claimed-but-unfinished Job is reset for retry. |
| `Q2_DELIVERY_STALE_JOB_SECONDS` | yes | — | Age after which a claimed-but-unfinished delivery is reset for retry. |
| `TELEGRAM_ATTACHMENT_STORAGE_BACKEND` | no | `database` | Attachment write backend: `database` or `storage`. |
| `TELEGRAM_ATTACHMENT_STORAGE` | no | `default` | Django `STORAGES` alias used when the attachment backend is `storage`. |
| `TELEGRAM_DELIVERY_MAX_RETRIES` | no | `5` | Retries after the initial delivery attempt; `0` disables automatic retries. |
| `TELEGRAM_DELIVERY_RETRY_BASE_SECONDS` | no | `30` | Base delay for the exponential delivery backoff. |
| `TELEGRAM_DELIVERY_RETRY_MAX_SECONDS` | no | `600` | Cap for the exponential delivery backoff. |
| `TELEGRAM_DELIVERY_RETRY_JITTER` | no | `0.2` | Positive jitter fraction (`0`–`1`) added to each delay. |
| `BASE_URL` | no | `""` | Public base URL for webhook registration (empty ⇒ polling only). |

### Bot settings

These are fields on each `Bot` record, editable in the Django admin. They are
not global settings: different bots may use different windows and reactions.

| Bot field | Default | Description |
| --- | --- | --- |
| `intake_debounce_seconds` | `0` | Non-negative seconds for grouping consecutive plain messages of one subscriber into one `Job`. `0` makes every accepted Update its own `Job` immediately. |
| `ack_reaction` | `""` | Emoji set on the source message during ACK. Empty disables the reaction but not the ACK stage. |

| Env var | Required | Description |
| --- | --- | --- |
| `FIELD_ENCRYPTION_KEY` | yes | 32/48/64-byte key (64/96/128 hex chars), hex-encoded, for AES-SIV field encryption. |

## Upgrading to 2.0

Version 2.0 is a breaking release: the input contract now uses native aiogram
events instead of extracted prompt text. Supported events are plain text
messages, Telegram bot commands, and callback queries from inline keyboards.

- `Job.raw_input` is a `JSONField` containing a list of serialized
  `aiogram.types.Update` payloads.
- `IntakeBuffer.text` is replaced by `IntakeBuffer.updates`, an equivalent
  ordered JSON list.
- `Job.raw_output` is now a `JSONField` containing serialized
  `TelegramMethod` payloads; `[]` means a successful result with no
  application operations. It stores only what the application returned: the
  service ACK reaction is removed by a separate cleanup stage, not appended to
  this list. A processing failure stores only the error message here;
  `processing_error` remains the explanation of the failure. `raw_output` is
  NULL only until processing finishes: a finished Job always stores a list,
  possibly empty.
- `Job.reply_target` is renamed to `Job.chat_id` and is a native
  `BigIntegerField`; `Job.reply_to_message_id` is renamed to `Job.message_id`.
  `Job.user_id` and `IntakeBuffer.user_id` are added, and `IntakeBuffer.chat_id`
  becomes a `BigIntegerField`. The subscriber key is `(bot, chat_id, user_id)`.
- `Job.delivery_cursor` tracks the next outgoing operation.
- `JobAttachment` stores `BufferedInputFile` bytes either in the database or in
  Django Storage.
- `Worker.process()` now receives `bot_id` and `updates: list[Update]` and
  returns `tuple[list[TelegramMethod] | None, str | None]` instead of
  `(raw_output: str | None, error: str | None)`.
- `documents.py` and automatic HTML/Markdown/plain-text response formatting are
  removed. The worker decides which methods to return.

Existing text rows cannot be converted into aiogram updates or methods without
inventing events that Telegram never sent. Migration
`0004_aiogram_update_payloads` **aborts** when `telegram_job` or
`telegram_intakebuffer` contains any rows. Migration
`0005_job_attachments_and_method_output` additionally refuses to convert a
non-null legacy `Job.raw_output`; it never drops legacy data silently and never
fabricates `Update` or `TelegramMethod` objects. Migration
`0006_jobattachment_storage_alias` adds `JobAttachment.storage_alias` and
backfills existing external attachments with the alias currently configured in
`TELEGRAM_ATTACHMENT_STORAGE`. Keep that alias (and any alias used before this
release) configured while those files exist. Migration
`0007_job_delivery_retries` adds `Job.delivery_attempt_count` and
`Job.delivery_next_retry_at` and widens the stale-delivery index so a crashed
retry attempt is still recovered; existing Jobs start with no retry state.
`0008_subscriber_fifo` renames the Job/IntakeBuffer reply columns to native
`chat_id` / `message_id`, adds `user_id`, and replaces the intake uniqueness,
readiness, and FIFO indexes. The migration **aborts** when `telegram_job` or
`telegram_intakebuffer` still contains rows, because the old columns did not
store the sender and message identifiers and cannot be converted without
inventing them. This is the same preparation already required by
`0004_aiogram_update_payloads`: archive or delete those rows before migrating.
`0009_job_ack_finished_at` adds `Job.ack_finished_at`, backfills every existing
Job with its `created_at`, and replaces the readiness indexes with
ACK-aware ones. Backfilling marks pre-existing Jobs as already acknowledged,
because they never went through the ACK → processing chain: they keep their
historical behaviour, get no new reaction, and are not blocked by the new
readiness rule. Jobs created after the upgrade start unacknowledged; their first
chain run sets the field.
`0010_unified_delivery_output` replaces
`tg_job_processing_finished_requires_result_or_error` with
`tg_job_processing_finished_requires_output`, so a finished Job must have a
stored delivery sequence even when it failed; it also aligns
`tg_job_delivery_started_requires_output` and `tg_job_ready_delivery_idx` with
that invariant. The migration **aborts** if any Job finished processing with a
NULL `raw_output` (only possible with an intermediate 2.0 build, because the
documented 1.x upgrade starts from an empty Job table). It never fabricates or
deletes rows: archive, delete, or reset those Jobs and rerun migrate.
`0011_bot_telegram_usernames` adds `Bot.telegram_usernames`, the list of
usernames reported by `getMe`. `0012_bot_telegram_bot_id` adds
`Bot.telegram_bot_id`, the native identifier of the Telegram bot the record is
bound to. Neither migration derives an identity from unverified data: existing
rows keep `telegram_bot_id` NULL and their current usernames, and the first
`telegram_setup` cycle after the upgrade calls `getMe` once per enabled bot to
bind the id and confirm the token. Until that cycle completes, an existing row
is blocked: the webhook answers `503`, polling is skipped, and ACK and delivery
wait, because confirmation now requires the bound id as well as the usernames.
Make sure the tokens in
the database are the tokens of the bot each row is meant to represent before
that first confirmation: the first successful `getMe` adopts the bot id, and a
later token of another Telegram bot is refused and has to be replaced with a
new `Bot` row instead.

`0013_bot_intake_and_ack_settings` adds
`Bot.intake_debounce_seconds`, `Bot.ack_reaction`, and the `Job.ack_reaction`
snapshot. The two Bot fields default to `0` and `""`, and the migration does not
copy the removed global `TELEGRAM_INTAKE_DEBOUNCE_SECONDS` /
`TELEGRAM_ACK_REACTION` values: configure each Bot after the upgrade. Existing
open intake buffers are not dropped; the periodic flush or the next message
applies the Bot's new window. Jobs acknowledged before the migration have an
empty `Job.ack_reaction` and therefore get no automatic reaction cleanup.

`0014_job_ack_cleanup_finished_at` adds
`Job.ack_cleanup_finished_at` and moves the service reaction removal out of
delivery into a separate task between processing and delivery. The migration
marks every already processed Job as cleanup-finished, because its old
`raw_output` already contains the removal (or the reaction was owned by the
application). It leaves `raw_output`, `delivery_cursor`, attachments, and retry
state untouched, never inspects the stored operations heuristically, and never
deletes rows. If a Job finished processing without a finished ACK attempt or
without a stored delivery sequence, the migration **aborts**: such a row can
only come from an intermediate build or a manual edit and cannot be converted
without guessing whether a removal was already stored or executed. Archive,
delete, or reset those Jobs and rerun migrate. Jobs that are still processing
when the new code starts are scheduled through the new
`ACK cleanup → delivery` chain.

Recommended upgrade order:

1. Stop all running application instances, including Django web processes and
   `qcluster`, to prevent new database writes during the upgrade.
2. Back up the database.
3. Export or archive any `telegram_job` / `telegram_intakebuffer` rows you need
   to retain, then delete those rows. `telegram_bot` and
   `telegram_update_receipt` are not affected and may be left in place.
4. Deploy the 2.0 code.
5. Run `python manage.py migrate`.
6. Update each worker to the `process(*, bot_id, updates) -> (methods, error)`
   signature. `updates` may contain commands and callback queries as well as
   plain messages; filtering them is the application's responsibility.
7. Set `intake_debounce_seconds` and `ack_reaction` on every `Bot` record to
   replace the removed global settings. The defaults (`0` and `""`) disable
   grouping and the service reaction.
8. Restart `qcluster` and leave `telegram_setup` enabled: the first cycle stores
   the bot identity that command matching and intake require.

If you prefer a clean cutover and do not need historical pipeline rows, step 3
can be a plain `DELETE` after the backup. If you need an audit trail, keep the
exported legacy rows outside the pipeline tables; 2.0 does not read them.
Attachments created by 2.0 follow the `Job` lifecycle and are not removed by
the migration.

## Development

This repository ships its own dev tooling:

```console
make install      # install deps + pre-commit hooks
make lint         # black, isort, flake8, mypy, bandit
make test         # pytest with 100% branch coverage
make dead-code    # vulture
make audit        # pip-audit
make all          # lint → test → dead-code
```

Tests run against SQLite in-memory by default, and against PostgreSQL when
`DATABASE_HOST` is set (e.g. via `compose.yml`). SQLite ignores row locks, so
the concurrency tests in `test_concurrency.py` are skipped there and only run
on PostgreSQL.

<!-- refactor: deps -->
