from unittest.mock import patch

from django.conf import settings
from django.test import TestCase

from ..models import Bot, Job


class SignalOrchestrationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="sig-bot",
            telegram_api_token="telegram-token",
        )

    @patch(
        "django_telegram_q2.telegram.signals.transaction.on_commit",
        side_effect=lambda fn: fn(),
    )
    @patch("django_telegram_q2.telegram.signals.async_task")
    def test_created_schedules_worker(self, mock_async_task, mock_on_commit):
        job = Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=123,
            raw_input=[],
        )
        self.assertEqual(mock_async_task.call_count, 2)
        mock_async_task.assert_any_call(
            "django_telegram_q2.telegram.tasks.telegram_ack", job.pk
        )
        mock_async_task.assert_any_call(settings.Q2_PROCESSING_FUNC, job.pk)

    @patch(
        "django_telegram_q2.telegram.signals.transaction.on_commit",
        side_effect=lambda fn: fn(),
    )
    @patch("django_telegram_q2.telegram.signals.async_task")
    def test_processing_finished_schedules_delivery(
        self, mock_async_task, mock_on_commit
    ):
        job = Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=123,
            raw_input=[],
        )
        mock_async_task.reset_mock()

        job.raw_output = []
        job.processing_started_at = job.created_at
        job.processing_finished_at = job.created_at
        job.save(
            update_fields=[
                "raw_output",
                "processing_started_at",
                "processing_finished_at",
            ]
        )

        mock_async_task.assert_called_once_with(
            "django_telegram_q2.telegram.tasks.telegram_deliver", job.pk
        )

    @patch(
        "django_telegram_q2.telegram.signals.transaction.on_commit",
        side_effect=lambda fn: fn(),
    )
    @patch("django_telegram_q2.telegram.signals.async_task")
    def test_other_update_does_not_schedule(self, mock_async_task, mock_on_commit):
        job = Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=123,
            raw_input=[],
        )
        mock_async_task.reset_mock()

        job.chat_id = "456"
        job.save(update_fields=["chat_id"])

        mock_async_task.assert_not_called()
