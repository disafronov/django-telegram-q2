"""Tests for bot webhook views."""

import json
from datetime import timedelta

from aiogram.types import Update
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from ..models import Bot, IntakeBuffer, Job, TelegramUpdateReceipt


class WebhookViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.raw_token = "123456:ABC-DEF1234abcdef"
        cls.bot = Bot.objects.create(
            name="webhook-bot",
            telegram_api_token=cls.raw_token,
            telegram_bot_id=111,
            telegram_usernames=["WebhookBot"],
            intake_debounce_seconds=10,
        )

    def _url(self) -> str:
        return reverse("webhook")

    def _post(self, data: dict, secret: str | None = None):
        if "message" in data and "update_id" not in data:
            data = {"update_id": getattr(self, "_update_id", 0) + 1, **data}
            self._update_id = data["update_id"]
        headers = {
            "HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN": (
                secret if secret is not None else self.bot.webhook_secret
            ),
        }
        return self.client.post(
            self._url(),
            data=json.dumps(data),
            content_type="application/json",
            **headers,
        )

    @staticmethod
    def _message(
        *,
        chat_id: int = 1,
        message_id: int = 10,
        date: int = 1700000000,
        text: str | None = None,
        entities: list[dict] | None = None,
    ) -> dict:
        message = {
            "message_id": message_id,
            "date": date,
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": 7, "is_bot": False, "first_name": "Alice"},
        }
        if text is not None:
            message["text"] = text
        if entities is not None:
            message["entities"] = entities
        return message

    @staticmethod
    def _callback(
        *,
        chat_id: int = 1,
        message_id: int = 10,
        user_id: int = 7,
        data: str = "payload",
        inaccessible: bool = False,
    ) -> dict:
        return {
            "id": "callback-1",
            "from": {"id": user_id, "is_bot": False, "first_name": "Alice"},
            "chat_instance": "chat-instance",
            "data": data,
            "message": {
                "chat": {"id": chat_id, "type": "private"},
                "message_id": message_id,
                "date": 0 if inaccessible else 1700000000,
            },
        }

    @staticmethod
    def _restored(payloads: list[dict]) -> list[Update]:
        return [Update.model_validate(payload) for payload in payloads]

    def test_requires_post(self):
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 405)

    def test_returns_400_on_invalid_json(self):
        response = self.client.post(
            self._url(), data="not json", content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)

    def test_returns_200_on_invalid_update_structure(self):
        response = self._post({"update_id": 1, "message": {}})
        self.assertEqual(response.status_code, 200)

    def test_skips_update_without_message(self):
        response = self._post({"update_id": 1})
        self.assertEqual(response.status_code, 200)

    def test_skips_unsupported_update_before_authentication(self):
        response = self._post(
            {"update_id": 1, "edited_message": self._message(text="hello")},
            secret="",
        )
        self.assertEqual(response.status_code, 200)

    def test_skips_update_without_text(self):
        response = self._post({"message": self._message()})
        self.assertEqual(response.status_code, 200)

    def test_accepts_command_message(self):
        response = self._post(
            {
                "message": self._message(
                    text="/start now",
                    entities=[{"type": "bot_command", "offset": 0, "length": 6}],
                )
            }
        )

        self.assertEqual(response.status_code, 200)
        job = Job.objects.get()
        restored = self._restored(job.raw_input)
        self.assertEqual(restored[0].message.text, "/start now")
        self.assertFalse(IntakeBuffer.objects.filter(flushed_at__isnull=True).exists())

    def test_accepts_callback_query(self):
        response = self._post({"update_id": 5, "callback_query": self._callback()})

        self.assertEqual(response.status_code, 200)
        job = Job.objects.get()
        restored = self._restored(job.raw_input)
        self.assertEqual(restored[0].callback_query.data, "payload")
        self.assertEqual((job.chat_id, job.user_id, job.message_id), (1, 7, 10))

    def test_accepts_callback_query_with_inaccessible_message(self):
        response = self._post(
            {
                "update_id": 5,
                "callback_query": self._callback(inaccessible=True),
            }
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(Job.objects.exists())

    def test_skips_inline_only_callback_query(self):
        callback = self._callback()
        del callback["message"]
        callback["inline_message_id"] = "inline-1"

        response = self._post({"update_id": 5, "callback_query": callback})

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Job.objects.exists())
        self.assertFalse(IntakeBuffer.objects.exists())

    def test_skips_command_for_another_bot(self):
        response = self._post(
            {
                "message": self._message(
                    text="/start@OtherBot",
                    entities=[{"type": "bot_command", "offset": 0, "length": 14}],
                )
            }
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Job.objects.exists())
        self.assertFalse(IntakeBuffer.objects.exists())
        self.assertFalse(TelegramUpdateReceipt.objects.exists())

    def test_token_change_makes_the_webhook_retryable(self):
        self.bot.telegram_api_token = "654321:NEW-TOKEN"
        self.bot.save()

        response = self._post({"message": self._message(text="hello")})

        self.assertEqual(response.status_code, 503)
        self.assertFalse(IntakeBuffer.objects.exists())
        self.assertFalse(TelegramUpdateReceipt.objects.exists())

    def test_returns_503_until_the_bot_identity_is_known(self):
        self.bot.telegram_usernames = []
        self.bot.save()

        response = self._post({"message": self._message(text="hello")})

        self.assertEqual(response.status_code, 503)
        self.assertFalse(IntakeBuffer.objects.exists())
        self.assertFalse(TelegramUpdateReceipt.objects.exists())

    def test_returns_503_until_the_bot_id_is_bound(self):
        self.bot.telegram_bot_id = None
        self.bot.save()

        response = self._post({"message": self._message(text="hello")})

        self.assertEqual(response.status_code, 503)
        self.assertFalse(IntakeBuffer.objects.exists())
        self.assertFalse(TelegramUpdateReceipt.objects.exists())

    def test_skips_blank_text(self):
        response = self._post({"message": self._message(text="   ")})
        self.assertEqual(response.status_code, 200)

    def test_returns_404_when_secret_missing(self):
        response = self._post(
            {"message": self._message(text="hello")},
            secret="",
        )
        self.assertEqual(response.status_code, 404)

    def test_returns_404_for_unknown_secret(self):
        response = self._post(
            {"message": self._message(text="hello")},
            secret="unknown-secret",
        )
        self.assertEqual(response.status_code, 404)

    def test_returns_404_when_bot_disabled(self):
        self.bot.enabled = False
        self.bot.save(update_fields=["enabled"])

        response = self._post({"message": self._message(text="hello")})
        self.assertEqual(response.status_code, 404)

    def test_creates_intake_buffer_for_valid_message(self):
        response = self._post(
            {
                "message": self._message(
                    chat_id=42,
                    message_id=99,
                    date=1700000000,
                    text="hello world",
                )
            }
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"ok")

        buffer = IntakeBuffer.objects.get()
        self.assertEqual(buffer.bot, self.bot)
        self.assertEqual(buffer.chat_id, 42)
        self.assertEqual(buffer.message_id, 99)
        restored = self._restored(buffer.updates)
        self.assertEqual(len(restored), 1)
        self.assertEqual(restored[0].message.text, "hello world")
        self.assertEqual(restored[0].message.chat.id, 42)
        self.assertEqual(restored[0].message.message_id, 99)
        self.assertEqual(buffer.last_message_ts, 1700000000)
        self.assertIsNotNone(buffer.last_received_at)
        self.assertIsNone(buffer.flushed_at)
        self.assertFalse(Job.objects.exists())

    def test_repeated_update_is_accepted_only_once(self):
        update = {
            "update_id": 100,
            "message": self._message(
                chat_id=42,
                message_id=99,
                date=1700000000,
                text="hello world",
            ),
        }

        first = self._post(update)
        second = self._post(update)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(TelegramUpdateReceipt.objects.count(), 1)
        buffer = IntakeBuffer.objects.get()
        restored = self._restored(buffer.updates)
        self.assertEqual([update.message.text for update in restored], ["hello world"])
        self.assertEqual(buffer.message_count, 1)

    def test_merges_consecutive_messages_into_one_buffer(self):
        self._post(
            {
                "message": self._message(
                    chat_id=7,
                    message_id=10,
                    date=1700000000,
                    text="first",
                )
            }
        )
        self._post(
            {
                "message": self._message(
                    chat_id=7,
                    message_id=11,
                    date=1700000005,
                    text="second",
                )
            }
        )

        self.assertEqual(IntakeBuffer.objects.count(), 1)
        buffer = IntakeBuffer.objects.get()
        restored = self._restored(buffer.updates)
        self.assertEqual(
            [update.message.text for update in restored],
            ["first", "second"],
        )
        self.assertEqual([update.update_id for update in restored], [1, 2])
        self.assertEqual(buffer.message_count, 2)
        self.assertEqual(buffer.message_id, 11)
        self.assertEqual(buffer.last_message_ts, 1700000005)
        self.assertIsNone(buffer.flushed_at)
        self.assertFalse(Job.objects.exists())

    def test_message_beyond_interval_creates_job(self):
        self._post(
            {
                "message": self._message(
                    chat_id=7,
                    message_id=10,
                    date=1700000000,
                    text="first",
                )
            }
        )
        # The debounce boundary is the local acceptance time, not message.date.
        IntakeBuffer.objects.update(
            last_received_at=timezone.now() - timedelta(seconds=20)
        )
        self._post(
            {
                "message": self._message(
                    chat_id=7,
                    message_id=11,
                    date=1700000020,
                    text="second",
                )
            }
        )

        self.assertEqual(
            IntakeBuffer.objects.filter(flushed_at__isnull=False).count(), 1
        )
        self.assertEqual(
            IntakeBuffer.objects.filter(flushed_at__isnull=True).count(), 1
        )
        flushed = IntakeBuffer.objects.get(flushed_at__isnull=False)
        flushed_updates = self._restored(flushed.updates)
        self.assertEqual(
            [update.message.text for update in flushed_updates],
            ["first"],
        )
        self.assertEqual(flushed.message_id, 10)
        job = Job.objects.get()
        job_updates = self._restored(job.raw_input)
        self.assertEqual([update.message.text for update in job_updates], ["first"])
        self.assertEqual(job.message_id, 10)
        open_buffer = IntakeBuffer.objects.get(flushed_at__isnull=True)
        open_updates = self._restored(open_buffer.updates)
        self.assertEqual(
            [update.message.text for update in open_updates],
            ["second"],
        )
        self.assertEqual(open_buffer.last_message_ts, 1700000020)
