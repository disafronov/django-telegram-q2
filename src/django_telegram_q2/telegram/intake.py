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
from typing import Any

from aiogram.types import CallbackQuery, Message, Update
from aiogram.utils.serialization import deserialize_telegram_object_to_python
from django.conf import settings
from django.db import IntegrityError, transaction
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


def accept_telegram_update(bot: Bot, update: Update) -> bool:
    """Accept a Telegram event exactly once across webhook and polling intake.

    Only events that can be attributed to a subscriber are accepted: text
    messages (plain or commands addressed to this bot) and callback queries
    carrying a chat message. A bot whose identity is not known accepts no
    events at all, because commands cannot be matched to it and a replaced
    token must not process events under a stale identity.
    """
    if not bot.telegram_usernames:
        logger.info(
            "Bot %s: no Telegram identity yet, refusing update %d",
            bot.pk,
            update.update_id,
        )
        return False

    message = extract_message(update)
    callback_query = extract_callback_query(update)

    accept: Callable[[], object]
    if message is not None:
        if command_entity(message) is not None:
            if not is_command_for_bot(message, bot.telegram_usernames):
                return False
            chat_id, user_id, message_id = _subscriber_ids(message)
            accept = partial(
                accept_direct_event,
                bot,
                update,
                chat_id=chat_id,
                user_id=user_id,
                message_id=message_id,
                event_ts=int(message.date.timestamp()),
            )
        else:
            accept = partial(accept_telegram_message, bot, message, update)
    elif callback_query is not None:
        chat_id, user_id, message_id, event_ts = _callback_ids(callback_query)
        accept = partial(
            accept_direct_event,
            bot,
            update,
            chat_id=chat_id,
            user_id=user_id,
            message_id=message_id,
            event_ts=event_ts,
        )
    else:
        return False

    with transaction.atomic():
        _, created = TelegramUpdateReceipt.objects.get_or_create(
            bot=bot,
            update_id=update.update_id,
        )
        if not created:
            return False

        accept()
    return True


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
    """Lock and return the open buffer of one subscriber, if any."""
    return (
        IntakeBuffer.objects.select_for_update()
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
    """Create the open buffer of a subscriber holding one event."""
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
    so a losing insert waits for the winner and then either finds the winning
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

    The subscriber is ``(bot, chat, user)``. Consecutive messages within
    ``TELEGRAM_INTAKE_DEBOUNCE_SECONDS`` are grouped into one buffer; a message
    beyond the interval flushes the old buffer into a Job before starting a new
    one. Messages of different users in the same group chat never share a
    buffer, and ``message_id`` always points at the most recently accepted
    message.

    The original update is stored unchanged; grouping only appends it to the
    buffer, preserving arrival order.
    """
    debounce = getattr(settings, "TELEGRAM_INTAKE_DEBOUNCE_SECONDS", 10)
    chat_id, user_id, message_id = _subscriber_ids(message)
    message_date = int(message.date.timestamp())
    update_payload = _update_payload(update)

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
            if message_date - buffer.last_message_ts <= debounce:
                buffer.updates = [*buffer.updates, update_payload]
                buffer.message_count += 1
                buffer.message_id = message_id
                buffer.last_message_ts = message_date
                buffer.last_received_at = timezone.now()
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

    # q2's schedule() has incomplete stubs — mypy cannot infer the lambda arg type
    transaction.on_commit(
        lambda pk=buffer.pk: schedule(  # type: ignore[misc]
            "django_telegram_q2.telegram.tasks._flush_due_buffer",
            pk,
            schedule_type=QSchedule.ONCE,
            next_run=timezone.now() + timedelta(seconds=debounce),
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
    update_payload = _update_payload(update)

    with transaction.atomic():
        buffer, created = _lock_or_create_buffer(
            bot.pk,
            chat_id,
            user_id,
            update_payload,
            message_id,
            event_ts,
        )
        if not created:
            # Preceding plain messages must become an earlier Job.
            _flush_intake(buffer)
            buffer = _create_open_buffer(
                bot.pk,
                chat_id,
                user_id,
                update_payload,
                message_id,
                event_ts,
            )
        _flush_intake(buffer)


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
