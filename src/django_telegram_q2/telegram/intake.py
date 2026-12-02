"""Intake buffer layer — accumulates Telegram events before Job creation."""

import logging
from datetime import timedelta
from typing import Any

from aiogram.types import Message, Update
from aiogram.utils.serialization import deserialize_telegram_object_to_python
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from django_q.tasks import schedule

from .models import Bot, IntakeBuffer, Job, TelegramUpdateReceipt
from .updates import extract_message

logger = logging.getLogger(__name__)


def accept_telegram_update(bot: Bot, update: Update) -> bool:
    """Accept a Telegram update exactly once across webhook and polling intake."""
    message = extract_message(update)
    if message is None:
        return False

    with transaction.atomic():
        _, created = TelegramUpdateReceipt.objects.get_or_create(
            bot=bot,
            update_id=update.update_id,
        )
        if not created:
            return False

        accept_telegram_message(bot, message, update)
    return True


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


def _lock_or_create_buffer(
    bot_id: int,
    chat_id: int,
    user_id: int,
    update_payload: dict[str, Any],
    message_id: int,
    message_date: int,
) -> tuple[IntakeBuffer, bool]:
    """Return the subscriber's open buffer and whether this call created it.

    Two webhook or polling workers can accept messages of the same subscriber
    concurrently. The partial unique constraint allows only one open buffer,
    so a losing insert waits for the winner and then appends to the winning
    buffer instead of creating a second sequence.
    """
    buffer = _lock_open_buffer(bot_id, chat_id, user_id)
    if buffer is not None:
        return buffer, False

    try:
        # The savepoint keeps a unique-constraint failure from poisoning the
        # caller's transaction, which still contains the update receipt.
        with transaction.atomic():
            buffer = IntakeBuffer.objects.create(
                bot_id=bot_id,
                chat_id=chat_id,
                user_id=user_id,
                updates=[update_payload],
                message_count=1,
                message_id=message_id,
                last_message_ts=message_date,
                last_received_at=timezone.now(),
            )
    except IntegrityError:
        # The concurrent transaction committed an open buffer for the same
        # subscriber. Its row is visible once the unique index releases us.
        buffer = _lock_open_buffer(bot_id, chat_id, user_id)
        if buffer is None:
            raise
        return buffer, False
    return buffer, True


def accept_telegram_message(
    bot: Bot,
    message: Message,
    update: Update,
) -> IntakeBuffer:
    """Accumulate a Telegram event into its subscriber's intake buffer.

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
    from_user = message.from_user
    if from_user is None:
        raise ValueError(
            "Telegram message has no sender; a subscriber cannot be identified"
        )
    chat_id = message.chat.id
    user_id = from_user.id
    message_id = message.message_id
    message_date = int(message.date.timestamp())
    # ``model_dump`` cannot serialize aiogram's ``Default`` sentinels, so use
    # the SDK's own JSON-compatible dumper. It resolves unset defaults and
    # omits null fields; every non-null value Telegram sent is preserved.
    update_payload: dict[str, Any] = deserialize_telegram_object_to_python(
        update,
        include_api_method_name=False,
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
                buffer = IntakeBuffer.objects.create(
                    bot_id=bot.pk,
                    chat_id=chat_id,
                    user_id=user_id,
                    updates=[update_payload],
                    message_count=1,
                    message_id=message_id,
                    last_message_ts=message_date,
                    last_received_at=timezone.now(),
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
