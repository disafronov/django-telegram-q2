from unittest.mock import patch

from django.db import transaction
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
    @patch("django_telegram_q2.telegram.signals.enqueue_ack_chain")
    def test_created_schedules_ack_chain_once(self, mock_chain, mock_on_commit):
        job = Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=123,
            raw_input=[],
        )

        mock_on_commit.assert_called_once()
        mock_chain.assert_called_once_with(job.pk)

    @patch("django_telegram_q2.telegram.signals.enqueue_ack_chain")
    def test_chain_is_scheduled_only_after_commit(self, mock_chain):
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            job = Job.objects.create(
                user_id=1,
                bot=self.bot,
                chat_id=123,
                raw_input=[],
            )

        self.assertEqual(len(callbacks), 1)
        mock_chain.assert_not_called()

        callbacks[0]()

        mock_chain.assert_called_once_with(job.pk)

    @patch("django_telegram_q2.telegram.signals.enqueue_ack_chain")
    def test_rollback_schedules_nothing(self, mock_chain):
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    Job.objects.create(
                        user_id=1,
                        bot=self.bot,
                        chat_id=123,
                        raw_input=[],
                    )
                    raise RuntimeError("rollback")

        self.assertEqual(callbacks, [])
        mock_chain.assert_not_called()
        self.assertFalse(Job.objects.exists())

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
