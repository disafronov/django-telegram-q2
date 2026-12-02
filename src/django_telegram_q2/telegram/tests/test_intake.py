from unittest.mock import patch

from aiogram.types import Update
from django.db import IntegrityError
from django.test import TestCase

from ..intake import accept_telegram_message, accept_telegram_update
from ..models import Bot, IntakeBuffer, TelegramUpdateReceipt


def message_update(
    update_id: int,
    *,
    chat_id: int = 42,
    user_id: int | None = 7,
    message_id: int | None = None,
    date: int = 1700000000,
    text: str = "hello",
) -> Update:
    """Build a text update with an optional sender."""
    message: dict = {
        "message_id": message_id if message_id is not None else update_id,
        "date": date,
        "chat": {"id": chat_id, "type": "supergroup"},
        "text": text,
    }
    if user_id is not None:
        message["from"] = {
            "id": user_id,
            "is_bot": False,
            "first_name": "User",
        }
    return Update.model_validate({"update_id": update_id, "message": message})


class TelegramUpdateIntakeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="intake-bot",
            telegram_api_token="telegram-token",
        )

    def test_receipt_rolls_back_when_buffer_intake_fails(self):
        update = message_update(100)

        with patch(
            "django_telegram_q2.telegram.intake.accept_telegram_message",
            side_effect=RuntimeError("intake failed"),
        ):
            with self.assertRaisesRegex(RuntimeError, "intake failed"):
                accept_telegram_update(self.bot, update)

        self.assertFalse(TelegramUpdateReceipt.objects.exists())

    def test_ignores_unsupported_update(self):
        self.assertFalse(accept_telegram_update(self.bot, Update(update_id=100)))
        self.assertFalse(TelegramUpdateReceipt.objects.exists())

    def test_ignores_message_without_sender(self):
        update = message_update(100, user_id=None)

        self.assertFalse(accept_telegram_update(self.bot, update))
        self.assertFalse(TelegramUpdateReceipt.objects.exists())
        self.assertFalse(IntakeBuffer.objects.exists())

    def test_accept_message_rejects_message_without_sender(self):
        update = message_update(100, user_id=None)

        with self.assertRaisesRegex(ValueError, "no sender"):
            accept_telegram_message(self.bot, update.message, update)
        assert update.message is not None

    def test_separates_users_of_one_group_chat(self):
        accept_telegram_update(self.bot, message_update(100, user_id=1))
        accept_telegram_update(self.bot, message_update(101, user_id=2))

        buffers = IntakeBuffer.objects.order_by("user_id")
        self.assertEqual(
            list(buffers.values_list("chat_id", "user_id")),
            [(42, 1), (42, 2)],
        )
        self.assertEqual(buffers[0].message_count, 1)
        self.assertEqual(buffers[1].message_count, 1)

    def test_appends_and_tracks_the_latest_message_id(self):
        accept_telegram_update(
            self.bot,
            message_update(100, message_id=10, date=1700000000),
        )
        accept_telegram_update(
            self.bot,
            message_update(101, message_id=11, date=1700000005),
        )

        buffer = IntakeBuffer.objects.get()
        self.assertEqual(buffer.message_count, 2)
        self.assertEqual(buffer.message_id, 11)
        self.assertEqual(
            [Update.model_validate(item).update_id for item in buffer.updates],
            [100, 101],
        )
        self.assertEqual(buffer.last_message_ts, 1700000005)

    def test_concurrent_creation_appends_to_the_winning_buffer(self):
        accept_telegram_update(self.bot, message_update(100))
        winner = IntakeBuffer.objects.get()

        update = message_update(101, message_id=11, date=1700000005)
        with (
            patch(
                "django_telegram_q2.telegram.intake._lock_open_buffer",
                side_effect=[None, winner],
            ),
            patch(
                "django_telegram_q2.telegram.intake.IntakeBuffer.objects.create",
                side_effect=IntegrityError("duplicate open buffer"),
            ),
        ):
            buffer = accept_telegram_message(self.bot, update.message, update)

        self.assertEqual(buffer.pk, winner.pk)
        self.assertEqual(IntakeBuffer.objects.count(), 1)
        buffer.refresh_from_db()
        self.assertEqual(buffer.message_count, 2)
        self.assertEqual(buffer.message_id, 11)
        self.assertEqual(
            [Update.model_validate(item).update_id for item in buffer.updates],
            [100, 101],
        )

    def test_concurrent_creation_reraises_when_no_buffer_appears(self):
        update = message_update(100)

        with (
            patch(
                "django_telegram_q2.telegram.intake._lock_open_buffer",
                side_effect=[None, None],
            ),
            patch(
                "django_telegram_q2.telegram.intake.IntakeBuffer.objects.create",
                side_effect=IntegrityError("duplicate open buffer"),
            ),
        ):
            with self.assertRaises(IntegrityError):
                accept_telegram_message(self.bot, update.message, update)

        self.assertFalse(IntakeBuffer.objects.exists())
