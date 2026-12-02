"""Intake buffer layer — accumulates Telegram events before Job creation."""

import logging
from datetime import timedelta
from typing import Any

from aiogram.types import Message, Update
from aiogram.utils.serialization import deserialize_telegram_object_to_python
from django.conf import settings
from django.db import transaction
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


def accept_telegram_message(
    bot: Bot,
    message: Message,
    update: Update,
) -> IntakeBuffer:
    """Accumulate a Telegram event into the intake buffer for the given bot/chat.

    Groups consecutive messages within TELEGRAM_INTAKE_DEBOUNCE_SECONDS
    into one buffer. Messages beyond the interval trigger an immediate
    flush of the old buffer into a Job before creating a new buffer.

    The original update is stored unchanged; grouping only appends it to the
    buffer, preserving arrival order.
    """
    debounce = getattr(settings, "TELEGRAM_INTAKE_DEBOUNCE_SECONDS", 10)
    chat_id = str(message.chat.id)
    message_date = int(message.date.timestamp())
    # ``model_dump`` cannot serialize aiogram's ``Default`` sentinels, so use
    # the SDK's own JSON-compatible dumper. It resolves unset defaults and
    # omits null fields; every non-null value Telegram sent is preserved.
    update_payload: dict[str, Any] = deserialize_telegram_object_to_python(
        update,
        include_api_method_name=False,
    )

    with transaction.atomic():
        buffer = (
            IntakeBuffer.objects.select_for_update()
            .filter(bot=bot, chat_id=chat_id, flushed_at__isnull=True)
            .first()
        )

        if buffer is None:
            buffer = IntakeBuffer.objects.create(
                bot=bot,
                chat_id=chat_id,
                updates=[update_payload],
                message_count=1,
                reply_to_message_id=message.message_id,
                last_message_ts=message_date,
                last_received_at=timezone.now(),
            )
        elif message_date - buffer.last_message_ts <= debounce:
            buffer.updates = [*buffer.updates, update_payload]
            buffer.message_count += 1
            buffer.last_message_ts = message_date
            buffer.last_received_at = timezone.now()
            buffer.save(
                update_fields=(
                    "updates",
                    "message_count",
                    "last_message_ts",
                    "last_received_at",
                )
            )
        else:
            _flush_intake(buffer)
            buffer = IntakeBuffer.objects.create(
                bot=bot,
                chat_id=chat_id,
                updates=[update_payload],
                message_count=1,
                reply_to_message_id=message.message_id,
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
    """Close the buffer and create a Job from its accumulated events."""
    Job.objects.create(
        bot=buffer.bot,
        reply_target=str(buffer.chat_id),
        reply_to_message_id=buffer.reply_to_message_id,
        raw_input=list(buffer.updates),
    )
    buffer.flushed_at = timezone.now()
    buffer.save(update_fields=("flushed_at", "updated_at"))
