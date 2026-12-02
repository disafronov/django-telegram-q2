from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import patch

from aiogram.exceptions import TelegramServerError
from aiogram.methods import SendDocument
from aiogram.types import BufferedInputFile, Update
from django.test import TestCase
from django.test.utils import override_settings

from ..models import Bot, Job
from ..tasks import telegram_deliver

_TOKEN = "123456:ABC-DEF1234abcdef"


class TelegramDeliveryTests(TestCase):
    """Test Telegram delivery method selection."""

    @classmethod
    def setUpTestData(cls):
        cls.now = datetime.now(dt_timezone.utc)
        cls.bot = Bot.objects.create(
            name="delivery-bot",
            telegram_api_token=_TOKEN,
        )

    def assert_document_call(
        self,
        mock_send_document,
        job: Job,
        content: str,
        filename: str,
    ) -> None:
        mock_send_document.assert_awaited_once()
        kwargs = mock_send_document.await_args.kwargs
        document = kwargs["document"]
        self.assertIsInstance(document, BufferedInputFile)
        self.assertEqual(document.filename, filename)
        self.assertEqual(document.data, content.encode("utf-8"))
        self.assertEqual(kwargs["chat_id"], "123")
        self.assertEqual(kwargs["caption"], "Response is attached as a text file.")
        self.assertEqual(kwargs["reply_to_message_id"], 456)
        self.assertTrue(kwargs["allow_sending_without_reply"])
        job.refresh_from_db()
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertIsNone(job.processing_error)

    @patch("aiogram.Bot.send_document", autospec=True)
    @patch("aiogram.Bot.send_message", autospec=True)
    def test_short_response_sent_as_text_document(self, send_message, send_document):
        job = Job.objects.create(
            bot=self.bot,
            reply_target="123",
            reply_to_message_id=456,
            raw_input=[],
            raw_output="short response",
            processing_started_at=self.now,
            processing_finished_at=self.now,
        )

        telegram_deliver()

        send_message.assert_not_awaited()
        self.assert_document_call(
            send_document, job, "short response", f"response-{job.pk}.txt"
        )

    @patch("aiogram.Bot.send_document", autospec=True)
    @patch("aiogram.Bot.send_message", autospec=True)
    def test_markdown_response_sent_as_markdown_document(
        self,
        send_message,
        send_document,
    ):
        job = Job.objects.create(
            bot=self.bot,
            reply_target="123",
            reply_to_message_id=456,
            raw_input=[],
            raw_output="*bold*",
            processing_started_at=self.now,
            processing_finished_at=self.now,
        )

        telegram_deliver()

        send_message.assert_not_awaited()
        self.assert_document_call(send_document, job, "*bold*", f"response-{job.pk}.md")

    @patch("aiogram.Bot.send_document", autospec=True)
    @patch("aiogram.Bot.send_message", autospec=True)
    def test_html_response_sent_as_html_document(self, send_message, send_document):
        job = Job.objects.create(
            bot=self.bot,
            reply_target="123",
            reply_to_message_id=456,
            raw_input=[],
            raw_output="<b>bold</b>",
            processing_started_at=self.now,
            processing_finished_at=self.now,
        )

        telegram_deliver()

        send_message.assert_not_awaited()
        self.assert_document_call(
            send_document, job, "<b>bold</b>", f"response-{job.pk}.html"
        )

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

    @patch("aiogram.Bot.send_document", autospec=True)
    @patch("aiogram.Bot.send_message", autospec=True)
    def test_large_response_is_sent_without_truncation(
        self, send_message, send_document
    ):
        output = "x" * 10000
        job = Job.objects.create(
            bot=self.bot,
            reply_target="123",
            reply_to_message_id=456,
            raw_input=[],
            raw_output=output,
            processing_started_at=self.now,
            processing_finished_at=self.now,
        )

        telegram_deliver()

        send_message.assert_not_awaited()
        self.assert_document_call(send_document, job, output, f"response-{job.pk}.txt")

    @patch("aiogram.Bot.send_document", autospec=True)
    @patch("aiogram.Bot.send_message", autospec=True)
    def test_deliver_by_pk_sends_normal_response(self, send_message, send_document):
        job = Job.objects.create(
            bot=self.bot,
            reply_target="123",
            raw_input=[],
            raw_output="output",
            processing_started_at=self.now,
            processing_finished_at=self.now,
        )

        telegram_deliver(job_pk=job.pk)

        send_document.assert_awaited_once()
        kwargs = send_document.await_args.kwargs
        self.assertIsNone(kwargs["reply_to_message_id"])
        self.assertFalse(kwargs["allow_sending_without_reply"])
        job.refresh_from_db()
        self.assertIsNotNone(job.delivery_finished_at)

    @patch("django_telegram_q2.telegram.tasks.logger")
    def test_deliver_by_pk_returns_when_job_not_found(self, logger):
        telegram_deliver(job_pk=9999)

        logger.warning.assert_called_once()

    @patch("django_telegram_q2.telegram.tasks.logger")
    @patch("aiogram.Bot.send_message", autospec=True)
    @patch("aiogram.Bot.send_document", autospec=True)
    def test_deliver_by_pk_skips_job_not_ready_for_delivery(
        self,
        send_document,
        send_message,
        logger,
    ):
        job = Job.objects.create(
            bot=self.bot,
            reply_target="123",
            raw_input=[],
            processing_started_at=self.now,
        )

        telegram_deliver(job_pk=job.pk)

        logger.warning.assert_called_once()
        send_message.assert_not_awaited()
        send_document.assert_not_awaited()
        job.refresh_from_db()
        self.assertIsNone(job.delivery_started_at)
        self.assertIsNone(job.delivery_finished_at)
        self.assertIsNone(job.delivery_error)

    @patch("django_telegram_q2.telegram.tasks.logger")
    def test_deliver_by_pk_skips_already_delivered_job(self, logger):
        job = Job.objects.create(
            bot=self.bot,
            reply_target="123",
            raw_input=[],
            raw_output="done",
            processing_started_at=self.now,
            processing_finished_at=self.now,
            delivery_started_at=self.now,
            delivery_finished_at=self.now,
        )

        telegram_deliver(job_pk=job.pk)

        logger.debug.assert_called_once()
        job.refresh_from_db()
        self.assertEqual(job.delivery_finished_at, self.now)

    def test_deliver_poll_returns_when_no_jobs(self):
        telegram_deliver()

    @override_settings(Q2_DELIVERY_STALE_JOB_SECONDS=60)
    @patch("aiogram.Bot.send_document", autospec=True)
    def test_deliver_poll_retries_stale_delivery(self, send_document):
        stale_started_at = self.now - timedelta(seconds=61)
        job = Job.objects.create(
            bot=self.bot,
            reply_target="123",
            raw_input=[],
            raw_output="output",
            processing_started_at=self.now,
            processing_finished_at=self.now,
            delivery_started_at=stale_started_at,
        )

        telegram_deliver()

        send_document.assert_awaited_once()
        job.refresh_from_db()
        self.assertGreater(job.delivery_started_at, stale_started_at)
        self.assertIsNotNone(job.delivery_finished_at)

    @override_settings(Q2_DELIVERY_STALE_JOB_SECONDS=60)
    @patch("aiogram.Bot.send_document", autospec=True)
    def test_deliver_poll_keeps_fresh_delivery_claimed(self, send_document):
        job = Job.objects.create(
            bot=self.bot,
            reply_target="123",
            raw_input=[],
            raw_output="output",
            processing_started_at=self.now,
            processing_finished_at=self.now,
            delivery_started_at=self.now,
        )

        telegram_deliver()

        send_document.assert_not_awaited()
        job.refresh_from_db()
        self.assertEqual(job.delivery_started_at, self.now)
        self.assertIsNone(job.delivery_finished_at)

    @patch("aiogram.Bot.send_document", autospec=True)
    @patch("aiogram.Bot.send_message", autospec=True)
    def test_deliver_sends_error_when_job_has_error(self, send_message, send_document):
        job = Job.objects.create(
            bot=self.bot,
            reply_target="123",
            raw_input=[],
            raw_output="output",
            processing_error="Something went wrong",
            processing_started_at=self.now,
            processing_finished_at=self.now,
        )

        telegram_deliver()

        send_document.assert_not_awaited()
        send_message.assert_awaited_once()
        kwargs = send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], "123")
        self.assertEqual(kwargs["text"], "Something went wrong")
        self.assertIsNone(kwargs["reply_to_message_id"])
        self.assertFalse(kwargs["allow_sending_without_reply"])
        job.refresh_from_db()
        self.assertIsNotNone(job.delivery_finished_at)

    @patch("aiogram.Bot.send_document", autospec=True)
    @patch("aiogram.Bot.send_message", autospec=True)
    def test_deliver_raises_when_send_fails(self, send_message, send_document):
        job = Job.objects.create(
            bot=self.bot,
            reply_target="123",
            raw_input=[],
            raw_output="output",
            processing_started_at=self.now,
            processing_finished_at=self.now,
        )
        send_document.side_effect = TelegramServerError(
            SendDocument(
                chat_id="123",
                document=BufferedInputFile(b"x", filename="x.txt"),
            ),
            "api down",
        )

        with self.assertRaisesRegex(TelegramServerError, "api down"):
            telegram_deliver()

        job.refresh_from_db()
        self.assertIsNone(job.processing_error)
        self.assertIn("api down", job.delivery_error)
        self.assertIsNotNone(job.delivery_finished_at)

        send_document.reset_mock()
        telegram_deliver()
        send_document.assert_not_awaited()
