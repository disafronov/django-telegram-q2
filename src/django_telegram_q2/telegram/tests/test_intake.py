from unittest.mock import patch

from aiogram.types import Update
from django.test import TestCase

from ..intake import accept_telegram_update
from ..models import Bot, TelegramUpdateReceipt


class TelegramUpdateIntakeTests(TestCase):
    def test_receipt_rolls_back_when_buffer_intake_fails(self):
        bot = Bot.objects.create(
            name="intake-bot",
            telegram_api_token="telegram-token",
        )
        update = Update.model_validate(
            {
                "update_id": 100,
                "message": {
                    "message_id": 7,
                    "date": 1700000000,
                    "chat": {"id": 42, "type": "private"},
                    "text": "hello",
                },
            }
        )

        with patch(
            "django_telegram_q2.telegram.intake.accept_telegram_message",
            side_effect=RuntimeError("intake failed"),
        ):
            with self.assertRaisesRegex(RuntimeError, "intake failed"):
                accept_telegram_update(bot, update)

        self.assertFalse(TelegramUpdateReceipt.objects.exists())

    def test_ignores_unsupported_update(self):
        bot = Bot.objects.create(
            name="intake-bot",
            telegram_api_token="telegram-token",
        )

        self.assertFalse(accept_telegram_update(bot, Update(update_id=100)))
        self.assertFalse(TelegramUpdateReceipt.objects.exists())
