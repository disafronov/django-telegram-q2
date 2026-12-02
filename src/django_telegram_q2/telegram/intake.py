"""Intake buffer layer — accumulates Telegram events before Job creation.

Plain text messages are debounced through a per-subscriber ``IntakeBuffer``.
Bot commands and callback queries bypass debouncing: they flush the open
buffer of their subscriber and become a Job of their own immediately. Both
kinds of intake still share the FIFO sequences, because a Job is created only
under the subscriber's intake lock.
"""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
from typing import Any, Literal

from aiogram.types import CallbackQuery, Message, Update
from aiogram.utils.serialization import deserialize_telegram_object_to_python
from django.db import IntegrityError, connection, transaction
from django.utils import timezone
from django_q.tasks import schedule

from .models import Bot, IntakeBuffer, Job, TelegramUpdateReceipt
from .updates import (
    command_entity,
    extract_callback_query,
    extract_message,
    is_command_for_bot,
)

logger = logging.getLogger(__name__)

# Bounded retry for a concurrent first-buffer insert. Every attempt waits on
# the database, and a conflicting intake transaction is short: either it keeps
# the buffer open (visible on the next attempt) or it flushed it immediately
# (the slot is free again). Exhaustion means pathological contention; the event
# is rejected so the transport can retry the update.
BUFFER_CREATE_ATTEMPTS = 3

# Outcome of one intake attempt. ``accepted`` and ``duplicate`` mean the event
# is handled; ``ignored`` means it is deliberately not for this bot; only
# ``unavailable`` asks the transport to retry, because the Bot state could not
# be confirmed at intake time.
IntakeResult = Literal["accepted", "duplicate", "ignored", "unavailable"]


def accept_telegram_update(
    bot: Bot,
    update: Update,
    *,
    webhook_secret: str | None = None,
) -> IntakeResult:
    """Accept a Telegram event exactly once across webhook and polling intake.

    The Bot row is re-read inside the intake transaction instead of trusting
    the caller's instance, so the authorization (when a webhook secret is
    given), the identity gate, the command matching, and the recorded event all
    observe the same committed state. A stale instance can therefore not accept
    an event after the token changed or the identity was invalidated. The
    shared Bot lock still lets several subscribers of one bot be accepted
    together, and no Telegram call runs under it.

    Only events that can be attributed to a subscriber are accepted: text
    messages (plain or commands addressed to this bot) and callback queries
    carrying a chat message.
    """
    message = extract_message(update)
    callback_query = extract_callback_query(update)
    if message is None and callback_query is None:
        return "ignored"

    with transaction.atomic():
        current = _current_bot(bot.pk, webhook_secret)
        if current is None or not current.credentials_confirmed:
            logger.info(
                "Bot %s: identity is not confirmed, refusing update %d",
                bot.pk,
                update.update_id,
            )
            return "unavailable"

        accept = _plan_acceptance(current, update, message, callback_query)
        if accept is None:
            return "ignored"

        _, created = TelegramUpdateReceipt.objects.get_or_create(
            bot=current,
            update_id=update.update_id,
        )
        if not created:
            return "duplicate"

        accept()
    return "accepted"


def _current_bot(bot_pk: int, webhook_secret: str | None) -> Bot | None:
    """Return the Bot row as it is now, authorized by *webhook_secret* if given.

    The row is read under a shared lock that lasts until the intake transaction
    ends, so a token change, a disable, an identity invalidation, or a webhook
    secret rotation cannot commit between this check and the recorded event.
    Several intakes of one bot hold the lock together, so subscribers of the
    same bot stay independent.
    """
    _share_lock_bot(bot_pk)
    bots = Bot.objects.filter(pk=bot_pk, enabled=True)
    if webhook_secret is not None:
        bots = bots.filter(webhook_secret=webhook_secret)
    return bots.first()


def _share_lock_bot(bot_pk: int) -> None:
    """Take PostgreSQL's shared row lock on the Bot for this transaction.

    ``select_for_update()`` offers only exclusive modes, so the shared lock is
    one parameterized statement. The lock lets concurrent intakes of different
    subscribers of one bot proceed together, while any ``UPDATE`` of the row —
    token, identity, ``enabled``, or ``webhook_secret`` — waits until they
    commit. That is what keeps the state check and the recorded event one
    consistent decision.

    SQLite has no row locks: its writers are serialized by the database, so the
    consistency comes from the transaction model, not from this statement. The
    lock is taken before the intake work and released when the transaction
    ends; no Telegram call runs under it.
    """
    if connection.vendor == "postgresql":  # pragma: no cover - backend specific
        table = connection.ops.quote_name(Bot._meta.db_table)
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT id FROM {table} WHERE id = %s FOR SHARE",  # nosec B608
                [bot_pk],
            )


def _plan_acceptance(
    bot: Bot,
    update: Update,
    message: Message | None,
    callback_query: CallbackQuery | None,
) -> Callable[[], object] | None:
    """Return the intake action for the event, or ``None`` to ignore it."""
    if message is not None:
        if command_entity(message) is None:
            return partial(accept_telegram_message, bot, message, update)
        if not is_command_for_bot(message, bot.telegram_usernames):
            return None
        chat_id, user_id, message_id = _subscriber_ids(message)
        return partial(
            accept_direct_event,
            bot,
            update,
            chat_id=chat_id,
            user_id=user_id,
            message_id=message_id,
            event_ts=int(message.date.timestamp()),
        )

    if callback_query is not None:
        chat_id, user_id, message_id, event_ts = _callback_ids(callback_query)
        return partial(
            accept_direct_event,
            bot,
            update,
            chat_id=chat_id,
            user_id=user_id,
            message_id=message_id,
            event_ts=event_ts,
        )

    # The caller returns "ignored" for an update without a supported event.
    return None  # pragma: no cover


def _subscriber_ids(message: Message) -> tuple[int, int, int]:
    """Return the ``(chat_id, user_id, message_id)`` subscriber identifiers."""
    from_user = message.from_user
    if from_user is None:
        raise ValueError(
            "Telegram message has no sender; a subscriber cannot be identified"
        )
    return message.chat.id, from_user.id, message.message_id


def _callback_ids(callback_query: CallbackQuery) -> tuple[int, int, int, int]:
    """Return the subscriber, message, and timestamp of a callback query.

    The caller passes a query returned by ``extract_callback_query``, which
    already guarantees a sender and a message. The user is the one who pressed
    the button, not the sender of the message carrying the keyboard.
    """
    source = callback_query.message
    if source is None:  # pragma: no cover - filtered by extract_callback_query
        raise ValueError("Callback query does not identify a chat message")
    return (
        source.chat.id,
        callback_query.from_user.id,
        source.message_id,
        _message_timestamp(source.date),
    )


def _lock_open_buffer(bot_id: int, chat_id: int, user_id: int) -> IntakeBuffer | None:
    """Lock and return the open buffer of one subscriber, if any.

    Only the buffer row is locked; the joined Bot row stays read-only so the
    lock order (Bot -> IntakeBuffer -> Job) is preserved and subscribers of one
    bot remain independent.
    """
    return (
        IntakeBuffer.objects.select_for_update(of=("self",))
        .select_related("bot")
        .filter(
            bot_id=bot_id,
            chat_id=chat_id,
            user_id=user_id,
            flushed_at__isnull=True,
        )
        .first()
    )


def _create_open_buffer(
    bot_id: int,
    chat_id: int,
    user_id: int,
    update_payload: dict[str, Any],
    message_id: int,
    message_date: int,
) -> IntakeBuffer:
    """Create the open buffer of a subscriber holding one event.

    ``last_received_at`` is the acceptance time that decides grouping and flush
    readiness; ``last_message_ts`` keeps the Telegram time for observability.
    The acceptance time is taken at creation, after the open-buffer lookup
    found no row to lock.
    """
    return IntakeBuffer.objects.create(
        bot_id=bot_id,
        chat_id=chat_id,
        user_id=user_id,
        updates=[update_payload],
        message_count=1,
        message_id=message_id,
        last_message_ts=message_date,
        last_received_at=timezone.now(),
    )


def _lock_or_create_buffer(
    bot_id: int,
    chat_id: int,
    user_id: int,
    update_payload: dict[str, Any],
    message_id: int,
    message_date: int,
) -> tuple[IntakeBuffer, bool]:
    """Return the subscriber's open buffer and whether this call created it.

    Two webhook or polling workers can accept events of the same subscriber
    concurrently. The partial unique constraint allows only one open buffer,
    so the losing insert waits for the winner and then either finds the winning
    buffer to append to or finds that a non-debounced event already flushed it,
    in which case it retries against the current state.

    The open buffer row doubles as the per-subscriber intake lock: every event,
    buffered or not, passes through it, which is what keeps Job creation
    ordered by ``(created_at, id)`` for concurrent direct events and buffered
    messages.
    """
    attempt = 0
    while True:
        buffer = _lock_open_buffer(bot_id, chat_id, user_id)
        if buffer is not None:
            return buffer, False

        try:
            # The savepoint keeps a unique-constraint failure from poisoning
            # the caller's transaction, which still contains the update receipt.
            with transaction.atomic():
                buffer = _create_open_buffer(
                    bot_id,
                    chat_id,
                    user_id,
                    update_payload,
                    message_id,
                    message_date,
                )
        except IntegrityError:
            attempt += 1
            if attempt >= BUFFER_CREATE_ATTEMPTS:
                logger.warning(
                    "Intake: could not serialize Job creation for subscriber "
                    "(bot=%s, chat=%s, user=%s)",
                    bot_id,
                    chat_id,
                    user_id,
                )
                raise
            continue
        return buffer, True


def accept_telegram_message(
    bot: Bot,
    message: Message,
    update: Update,
) -> IntakeBuffer:
    """Accumulate a plain text message into its subscriber's intake buffer.

    The subscriber is ``(bot, chat, user)``. With a positive
    ``Bot.intake_debounce_seconds``, consecutive messages within that interval
    are grouped into one buffer; a message beyond it flushes the old buffer
    into a Job before starting a new one. With the default of zero, every
    accepted Update becomes its own Job immediately: the buffer is created,
    flushed, and never kept open, so no delayed flush is scheduled.

    Grouping and flush readiness use the same local acceptance clock
    (``last_received_at``), recorded after the subscriber's buffer lock. The
    Telegram ``message.date`` is informational and never decides a boundary,
    so a delayed event cannot close a buffer early. Because acceptance is a
    local event, transport timing can affect grouping; the package does not
    claim identical grouping for the same messages received at different
    times. Messages of different users in the same group chat never share a
    buffer, and ``message_id`` always points at the most recently accepted
    message.

    The original update is stored unchanged; grouping only appends it to the
    buffer, preserving arrival order.
    """
    chat_id, user_id, message_id = _subscriber_ids(message)
    message_date = int(message.date.timestamp())
    update_payload = _update_payload(update)
    debounce = bot.intake_debounce_seconds

    if debounce == 0:
        # Zero debounce still goes through the buffer row: it is the
        # per-subscriber serialization point that keeps FIFO order even when
        # two workers accept the subscriber's first Events concurrently.
        return _flush_direct_event(
            bot.pk,
            chat_id,
            user_id,
            update_payload,
            message_id,
            message_date,
        )

    with transaction.atomic():
        buffer, created = _lock_or_create_buffer(
            bot.pk,
            chat_id,
            user_id,
            update_payload,
            message_id,
            message_date,
        )

        if not created:
            # Take the acceptance time after the buffer lock. A concurrent
            # intake that waited here must not be able to move the last
            # acceptance time backward.
            received_at = timezone.now()
            if not buffer.is_due(received_at):
                buffer.updates = [*buffer.updates, update_payload]
                buffer.message_count += 1
                buffer.message_id = message_id
                buffer.last_message_ts = message_date
                buffer.last_received_at = received_at
                buffer.save(
                    update_fields=(
                        "updates",
                        "message_count",
                        "message_id",
                        "last_message_ts",
                        "last_received_at",
                    )
                )
            else:
                _flush_intake(buffer)
                buffer = _create_open_buffer(
                    bot.pk,
                    chat_id,
                    user_id,
                    update_payload,
                    message_id,
                    message_date,
                )

    from django_q.models import Schedule as QSchedule

    next_run = buffer.last_received_at + timedelta(seconds=debounce)
    # q2's schedule() has incomplete stubs — mypy cannot infer the lambda arg type
    transaction.on_commit(
        lambda pk=buffer.pk, at=next_run: schedule(  # type: ignore[misc]
            "django_telegram_q2.telegram.tasks._flush_due_buffer",
            pk,
            schedule_type=QSchedule.ONCE,
            next_run=at,
        )
    )

    return buffer


def accept_direct_event(
    bot: Bot,
    update: Update,
    *,
    chat_id: int,
    user_id: int,
    message_id: int,
    event_ts: int,
) -> None:
    """Create a Job for a single non-debounced event.

    Commands and callback queries still respect the per-subscriber FIFO order.
    The event takes the subscriber's intake lock through the same open buffer
    row as a debounced message, flushes any preceding buffer into an earlier
    Job, and only then creates its own Job with one update in ``raw_input``.
    """
    _flush_direct_event(
        bot.pk,
        chat_id,
        user_id,
        _update_payload(update),
        message_id,
        event_ts,
    )


def _flush_direct_event(
    bot_id: int,
    chat_id: int,
    user_id: int,
    update_payload: dict[str, Any],
    message_id: int,
    message_date: int,
) -> IntakeBuffer:
    """Flush any open buffer and create one Job for a single event.

    The same buffer row serializes direct events (commands, callback queries,
    and messages under a zero debounce) with buffered messages. A preceding
    open buffer always becomes an earlier Job, including one that was opened
    before the bot's debounce setting changed.
    """
    with transaction.atomic():
        buffer, created = _lock_or_create_buffer(
            bot_id,
            chat_id,
            user_id,
            update_payload,
            message_id,
            message_date,
        )
        if not created:
            _flush_intake(buffer)
            buffer = _create_open_buffer(
                bot_id,
                chat_id,
                user_id,
                update_payload,
                message_id,
                message_date,
            )
        _flush_intake(buffer)
    return buffer


def _update_payload(update: Update) -> dict[str, Any]:
    """Serialize one update with aiogram's JSON-compatible dumper.

    ``model_dump`` cannot serialize aiogram's ``Default`` sentinels, so the
    SDK's own dumper is used. It resolves unset defaults and omits null fields;
    every non-null value Telegram sent is preserved.
    """
    payload: dict[str, Any] = deserialize_telegram_object_to_python(
        update,
        include_api_method_name=False,
    )
    return payload


def _message_timestamp(date: datetime | int) -> int:
    """Return a message date as a Unix timestamp.

    A regular message carries a datetime; an inaccessible message carries the
    SDK's ``Literal[0]`` placeholder, which needs no conversion.
    """
    if isinstance(date, datetime):
        return int(date.timestamp())
    return int(date)


def _flush_intake(buffer: IntakeBuffer) -> None:
    """Close the buffer and create a Job from its accumulated events.

    The buffer row must already be locked by the caller, so the flush of one
    subscriber cannot race another flush of the same subscriber. The newest
    existing Job of the subscriber is locked as well: a Job created later only
    becomes visible after the earlier Job has committed, which keeps the FIFO
    ordering of ``(created_at, id)`` valid for concurrent creation.
    """
    _lock_subscriber_tail(buffer.bot_id, buffer.chat_id, buffer.user_id)
    Job.objects.create(
        bot_id=buffer.bot_id,
        chat_id=buffer.chat_id,
        user_id=buffer.user_id,
        message_id=buffer.message_id,
        raw_input=list(buffer.updates),
    )
    buffer.flushed_at = timezone.now()
    buffer.save(update_fields=("flushed_at", "updated_at"))


def _lock_subscriber_tail(bot_id: int, chat_id: int, user_id: int) -> None:
    """Lock the newest Job of the subscriber to serialize Job creation.

    Nothing is created when the subscriber has no Job yet; the partial unique
    constraint on open intake buffers already serializes the first Job, because
    a new subscriber must go through a buffer before a Job exists.
    """
    Job.objects.select_for_update().filter(
        bot_id=bot_id,
        chat_id=chat_id,
        user_id=user_id,
    ).order_by("-created_at", "-id").values_list("pk", flat=True).first()
