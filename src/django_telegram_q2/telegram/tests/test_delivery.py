from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import patch

from aiogram.exceptions import TelegramServerError
from aiogram.methods import SendMessage
from aiogram.types import Update
from aiogram.utils.serialization import deserialize_telegram_object
from asgiref.sync import async_to_sync
from django.test import TestCase
from django.test.utils import override_settings

from ..models import Bot, Job, JobAttachment
from ..tasks import telegram_deliver

_TOKEN = "123456:ABC-DEF1234abcdef"


def method_payload(method) -> dict:
    """Serialize a TelegramMethod for storage in Job.raw_output."""
    return deserialize_telegram_object(method).data


class FakeBot:
    """Minimal Bot replacement that records methods and can fail."""

    def __init__(self, fail_on: int | None = None) -> None:
        self.methods = []
        self.fail_on = fail_on

    async def __call__(self, method):
        self.methods.append(method)
        if self.fail_on is not None and len(self.methods) == self.fail_on:
            raise TelegramServerError(method, "api down")


def fake_run_bot(bot: FakeBot):
    """Return a run_bot replacement that executes the action with *bot*."""

    def _run(_token, action):
        return async_to_sync(action)(bot)

    return _run


class TelegramDeliveryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.now = datetime.now(dt_timezone.utc)
        cls.bot = Bot.objects.create(
            name="delivery-bot",
            telegram_api_token=_TOKEN,
        )

    def _job(self, methods: list | None = None, **overrides) -> Job:
        values = {
            "bot": self.bot,
            "reply_target": "123",
            "reply_to_message_id": 456,
            "raw_input": [],
            "raw_output": (
                [method_payload(method) for method in methods]
                if methods is not None
                else []
            ),
            "processing_started_at": self.now,
            "processing_finished_at": self.now,
        }
        values.update(overrides)
        return Job.objects.create(**values)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_delivers_methods_sequentially(self, run_bot):
        first = SendMessage(chat_id=123, text="first")
        second = SendMessage(chat_id=123, text="second")
        job = self._job([first, second])
        fake_bot = FakeBot()
        run_bot.side_effect = fake_run_bot(fake_bot)

        telegram_deliver(job_pk=job.pk)

        self.assertEqual(fake_bot.methods, [first, second])
        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 2)
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertIsNone(job.delivery_error)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_delivers_remaining_sequence_in_one_run_bot_call(self, run_bot):
        first = SendMessage(chat_id=123, text="first")
        second = SendMessage(chat_id=123, text="second")
        job = self._job([first, second])
        fake_bot = FakeBot()
        run_bot.side_effect = fake_run_bot(fake_bot)

        telegram_deliver(job_pk=job.pk)

        run_bot.assert_called_once()
        self.assertEqual(fake_bot.methods, [first, second])

    @patch("django_telegram_q2.telegram.tasks._persist_delivery_cursor")
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_persists_cursor_before_next_operation(self, run_bot, persist_cursor):
        events = []

        class EventBot:
            async def __call__(self, method):
                events.append(("operation", method.text))

        def record_cursor(job_pk, cursor):
            events.append(("cursor", cursor))

        persist_cursor.side_effect = record_cursor
        first = SendMessage(chat_id=123, text="first")
        second = SendMessage(chat_id=123, text="second")
        job = self._job([first, second])
        run_bot.side_effect = fake_run_bot(EventBot())

        telegram_deliver(job_pk=job.pk)

        self.assertEqual(
            events,
            [
                ("operation", "first"),
                ("cursor", 1),
                ("operation", "second"),
                ("cursor", 2),
            ],
        )

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_empty_method_list_finishes_without_api_call(self, run_bot):
        job = self._job([])

        telegram_deliver(job_pk=job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 0)
        self.assertIsNotNone(job.delivery_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_resumes_from_saved_cursor(self, run_bot):
        first = SendMessage(chat_id=123, text="first")
        second = SendMessage(chat_id=123, text="second")
        job = self._job([first, second], delivery_cursor=1)
        fake_bot = FakeBot()
        run_bot.side_effect = fake_run_bot(fake_bot)

        telegram_deliver(job_pk=job.pk)

        self.assertEqual(fake_bot.methods, [second])
        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 2)
        self.assertIsNotNone(job.delivery_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_failure_keeps_cursor_at_last_success(self, run_bot):
        first = SendMessage(chat_id=123, text="first")
        second = SendMessage(chat_id=123, text="second")
        job = self._job([first, second])
        fake_bot = FakeBot(fail_on=2)
        run_bot.side_effect = fake_run_bot(fake_bot)

        with self.assertRaisesRegex(TelegramServerError, "api down"):
            telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 1)
        self.assertIn("api down", job.delivery_error)
        self.assertIsNotNone(job.delivery_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_retry_after_failure_does_not_repeat_confirmed_operations(self, run_bot):
        first = SendMessage(chat_id=123, text="first")
        second = SendMessage(chat_id=123, text="second")
        job = self._job([first, second], delivery_cursor=1)
        fake_bot = FakeBot()
        run_bot.side_effect = fake_run_bot(fake_bot)

        telegram_deliver(job_pk=job.pk)

        self.assertEqual(fake_bot.methods, [second])
        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 2)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_restore_error_is_recorded_as_delivery_error(self, run_bot):
        job = self._job(raw_output=[{"method": "unknownMethod"}])

        with self.assertRaisesRegex(ValueError, "Unknown aiogram method"):
            telegram_deliver(job_pk=job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertIn("Unknown aiogram method", job.delivery_error)
        self.assertIsNotNone(job.delivery_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_attachments_survive_delivery_retry(self, run_bot):
        job = self._job([SendMessage(chat_id=123, text="hello")])
        attachment = JobAttachment.objects.create(
            job=job,
            attach_id="keep-me",
            filename="keep.txt",
            content=b"keep",
            file="",
        )
        fake_bot = FakeBot()
        run_bot.side_effect = fake_run_bot(fake_bot)

        telegram_deliver(job_pk=job.pk)

        self.assertTrue(JobAttachment.objects.filter(pk=attachment.pk).exists())

    def test_deliver_by_pk_skips_already_delivered_job(self):
        job = self._job([SendMessage(chat_id=123, text="done")])
        Job.objects.filter(pk=job.pk).update(
            delivery_started_at=self.now,
            delivery_finished_at=self.now,
        )

        with patch("django_telegram_q2.telegram.tasks.run_bot") as run_bot:
            telegram_deliver(job_pk=job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.delivery_finished_at, self.now)

    def test_deliver_by_pk_returns_when_job_not_found(self):
        with patch("django_telegram_q2.telegram.tasks.run_bot") as run_bot:
            telegram_deliver(job_pk=9999)

        run_bot.assert_not_called()

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_deliver_by_pk_skips_job_not_ready_for_delivery(self, run_bot):
        job = Job.objects.create(
            bot=self.bot,
            reply_target="123",
            raw_input=[],
            processing_started_at=self.now,
        )

        telegram_deliver(job_pk=job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertIsNone(job.delivery_started_at)
        self.assertIsNone(job.delivery_finished_at)
        self.assertIsNone(job.delivery_error)

    def test_deliver_poll_returns_when_no_jobs(self):
        with patch("django_telegram_q2.telegram.tasks.run_bot") as run_bot:
            telegram_deliver()

        run_bot.assert_not_called()

    @override_settings(Q2_DELIVERY_STALE_JOB_SECONDS=60)
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_deliver_poll_retries_stale_delivery(self, run_bot):
        stale_started_at = self.now - timedelta(seconds=61)
        job = self._job(
            [SendMessage(chat_id=123, text="output")],
            delivery_started_at=stale_started_at,
        )
        fake_bot = FakeBot()
        run_bot.side_effect = fake_run_bot(fake_bot)

        telegram_deliver()

        self.assertEqual(len(fake_bot.methods), 1)
        job.refresh_from_db()
        self.assertGreater(job.delivery_started_at, stale_started_at)
        self.assertEqual(job.delivery_cursor, 1)
        self.assertIsNotNone(job.delivery_finished_at)

    @override_settings(Q2_DELIVERY_STALE_JOB_SECONDS=60)
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_deliver_poll_keeps_fresh_delivery_claimed(self, run_bot):
        job = self._job(
            [SendMessage(chat_id=123, text="output")],
            delivery_started_at=self.now,
        )

        telegram_deliver()

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.delivery_started_at, self.now)
        self.assertIsNone(job.delivery_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_cursor_beyond_operation_list_finishes(self, run_bot):
        job = self._job([], delivery_cursor=5)

        telegram_deliver(job_pk=job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertIsNotNone(job.delivery_finished_at)

    @patch("django_telegram_q2.telegram.worker.Worker.process")
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_delivery_does_not_run_application_worker(self, run_bot, process):
        job = self._job([SendMessage(chat_id=123, text="hello")])
        fake_bot = FakeBot()
        run_bot.side_effect = fake_run_bot(fake_bot)

        telegram_deliver(job_pk=job.pk)

        process.assert_not_called()
        self.assertEqual(len(fake_bot.methods), 1)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_deliver_sends_processing_error_as_message(self, run_bot):
        class ErrorBot:
            def __init__(self):
                self.kwargs = None

            async def send_message(self, **kwargs):
                self.kwargs = kwargs

        job = self._job(
            processing_error="Something went wrong",
            raw_output=None,
            reply_to_message_id=None,
        )
        error_bot = ErrorBot()
        run_bot.side_effect = fake_run_bot(error_bot)

        telegram_deliver(job_pk=job.pk)

        self.assertEqual(error_bot.kwargs["chat_id"], "123")
        self.assertEqual(error_bot.kwargs["text"], "Something went wrong")
        self.assertIsNone(error_bot.kwargs["reply_to_message_id"])
        self.assertFalse(error_bot.kwargs["allow_sending_without_reply"])
        job.refresh_from_db()
        self.assertIsNotNone(job.delivery_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_deliver_raises_when_send_fails(self, run_bot):
        class ErrorBot:
            async def send_message(self, **kwargs):
                raise TelegramServerError(SendMessage(chat_id=1, text="x"), "api down")

        job = self._job(
            processing_error="Something went wrong",
            raw_output=None,
        )
        run_bot.side_effect = fake_run_bot(ErrorBot())

        with self.assertRaisesRegex(TelegramServerError, "api down"):
            telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertIn("api down", job.delivery_error)
        self.assertIsNotNone(job.delivery_finished_at)

    def test_accept_message_stores_native_update(self):
        from ..intake import accept_telegram_message

        update = Update.model_validate(
            {
                "update_id": 100,
                "message": {
                    "message_id": 456,
                    "date": 1700000000,
                    "chat": {"id": 999, "type": "private"},
                    "text": "stored",
                },
            }
        )

        buffer = accept_telegram_message(self.bot, update.message, update)

        self.assertEqual(buffer.reply_to_message_id, 456)
        self.assertEqual(
            [Update.model_validate(item) for item in buffer.updates],
            [update],
        )
