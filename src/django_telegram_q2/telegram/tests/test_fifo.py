"""Per-subscriber FIFO ordering of processing and delivery."""

from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import MagicMock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramServerError
from aiogram.methods import SendMessage
from aiogram.types import Update
from aiogram.utils.serialization import deserialize_telegram_object
from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.admin.sites import AdminSite
from django.test import TestCase
from django.test.utils import override_settings
from django.utils import timezone
from django_q.models import Schedule

from ..admin import JobAdmin
from ..models import Bot, Job
from ..tasks import (
    DELIVERY_TASK_FUNC,
    enqueue_next_delivery,
    enqueue_next_processing,
    telegram_deliver,
)
from ..worker import Worker


def make_update(
    update_id: int,
    *,
    chat_id: int = 1,
    user_id: int = 1,
) -> Update:
    """Build a text update that carries the subscriber identifiers."""
    return Update.model_validate(
        {
            "update_id": update_id,
            "message": {
                "message_id": update_id,
                "date": 1700000000,
                "chat": {"id": chat_id, "type": "group"},
                "from": {
                    "id": user_id,
                    "is_bot": False,
                    "first_name": "User",
                },
                "text": "hello",
            },
        }
    )


def update_payload(update: Update) -> dict:
    """Serialize an update the way the intake layer stores it."""
    from aiogram.utils.serialization import deserialize_telegram_object_to_python

    return deserialize_telegram_object_to_python(
        update,
        include_api_method_name=False,
    )


def method_payload(method) -> dict:
    """Serialize a TelegramMethod for storage in Job.raw_output."""
    return deserialize_telegram_object(method).data


class RecordingWorker(Worker):
    """Worker that records the update ids it processes."""

    def __init__(self, seen: list[int], *, fail: bool = False) -> None:
        self.seen = seen
        self.fail = fail

    def process(self, *, bot_id, updates):
        self.seen.append(updates[0].update_id)
        if self.fail:
            raise RuntimeError("processing failed")
        return [], None


class RecordingBot:
    """Minimal Bot replacement that records methods and can fail once."""

    def __init__(
        self,
        fail_on: int | None = None,
        error: Exception | None = None,
    ) -> None:
        self.methods = []
        self.fail_on = fail_on
        self.error = error

    async def __call__(self, method):
        self.methods.append(method)
        if self.fail_on is not None and len(self.methods) == self.fail_on:
            if self.error is not None:
                raise self.error
            raise TelegramServerError(method, "api down")


def fake_run_bot(bot: RecordingBot):
    """Return a run_bot replacement that executes the action with *bot*."""

    def _run(_token, action):
        return async_to_sync(action)(bot)

    return _run


class FifoTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.now = datetime.now(dt_timezone.utc)
        cls.bot = Bot.objects.create(
            name="fifo-bot",
            telegram_api_token="123456:ABC-DEF1234abcdef",
            telegram_bot_id=111,
            telegram_usernames=["FifoBot"],
        )
        cls.other_bot = Bot.objects.create(
            name="fifo-other-bot",
            telegram_api_token="654321:ZYX-WVU9876fedcba",
            telegram_bot_id=222,
            telegram_usernames=["FifoOtherBot"],
        )

    def job(
        self,
        *,
        bot: Bot | None = None,
        chat_id: int = 1,
        user_id: int = 1,
        update_id: int = 1,
        methods: list | None = None,
        created_at: datetime | None = None,
        **overrides,
    ) -> Job:
        """Create a Job, optionally marked as processed with *methods*."""
        values = {
            "bot": bot or self.bot,
            "chat_id": chat_id,
            "user_id": user_id,
            "message_id": update_id,
            "raw_input": [update_payload(make_update(update_id))],
            "ack_finished_at": self.now,
        }
        if methods is not None:
            values.update(
                raw_output=[method_payload(method) for method in methods],
                ack_cleanup_finished_at=self.now,
                processing_started_at=self.now,
                processing_finished_at=self.now,
            )
        values.update(overrides)
        job = Job.objects.create(**values)
        if created_at is not None:
            Job.objects.filter(pk=job.pk).update(created_at=created_at)
            job.refresh_from_db()
        return job

    def deliver(self, job: Job, bot: RecordingBot) -> None:
        with patch(
            "django_telegram_q2.telegram.tasks.run_bot",
            side_effect=fake_run_bot(bot),
        ):
            telegram_deliver(job_pk=job.pk)


class ProcessingFifoTests(FifoTestCase):
    def test_waits_for_the_earlier_job_of_the_subscriber(self):
        seen: list[int] = []
        first = self.job(update_id=10)
        second = self.job(update_id=11)

        RecordingWorker(seen).run(job_pk=second.pk)
        self.assertEqual(seen, [])

        RecordingWorker(seen).run(job_pk=first.pk)
        self.assertEqual(seen, [10])

        RecordingWorker(seen).run(job_pk=second.pk)
        self.assertEqual(seen, [10, 11])

    def test_poll_processes_one_job_per_call_in_creation_order(self):
        seen: list[int] = []
        self.job(update_id=10)
        self.job(update_id=11)

        RecordingWorker(seen).run()
        self.assertEqual(seen, [10])

        RecordingWorker(seen).run()
        self.assertEqual(seen, [10, 11])

    def test_same_created_at_is_resolved_by_id(self):
        seen: list[int] = []
        first = self.job(update_id=10, created_at=self.now)
        second = self.job(update_id=11, created_at=self.now)

        self.assertEqual(
            list(Job.objects.ready_for_processing().values_list("pk", flat=True)),
            [first.pk],
        )
        RecordingWorker(seen).run(job_pk=second.pk)
        self.assertEqual(seen, [])

        RecordingWorker(seen).run(job_pk=first.pk)
        self.assertEqual(seen, [10])

    def test_processing_error_finishes_the_stage(self):
        first = self.job(
            update_id=10,
            raw_output=[],
            processing_started_at=self.now,
            processing_finished_at=self.now,
            processing_error="handler failed",
        )
        second = self.job(update_id=11)

        self.assertIn(second, Job.objects.ready_for_processing())
        self.assertNotIn(first, Job.objects.ready_for_processing())

    def test_next_job_processing_does_not_wait_for_delivery(self):
        seen: list[int] = []
        first = self.job(update_id=10, methods=[SendMessage(chat_id=1, text="a")])
        second = self.job(update_id=11)

        # The first Job has not been delivered yet, but its processing stage
        # is finished, so the next processing stage may start.
        RecordingWorker(seen).run(job_pk=second.pk)
        self.assertEqual(seen, [11])

        bot = RecordingBot()
        self.deliver(first, bot)
        self.assertEqual([method.text for method in bot.methods], ["a"])

    def test_active_claim_of_a_later_job_blocks_a_reopened_earlier_job(self):
        earlier = self.job(update_id=10)
        later = self.job(
            update_id=11,
            processing_started_at=self.now,
        )

        # A later Job is already claimed (for example, before an admin reopens
        # the earlier one). The reopened Job must not run in parallel.
        self.assertNotIn(earlier, Job.objects.ready_for_processing())

        Job.objects.filter(pk=later.pk).update(
            processing_finished_at=self.now, raw_output=[]
        )
        self.assertIn(earlier, Job.objects.ready_for_processing())


class DeliveryFifoTests(FifoTestCase):
    def test_waits_for_earlier_processing(self):
        first = self.job(update_id=10)
        second = self.job(
            update_id=11,
            methods=[SendMessage(chat_id=1, text="second")],
        )

        bot = RecordingBot()
        self.deliver(second, bot)
        self.assertEqual(bot.methods, [])

        Job.objects.filter(pk=first.pk).update(
            processing_started_at=self.now,
            processing_finished_at=self.now,
            ack_cleanup_finished_at=self.now,
            raw_output=[],
        )
        # The first Job still owns the delivery stage, so the second waits.
        Job.objects.filter(pk=first.pk).update(
            delivery_started_at=self.now, delivery_finished_at=self.now
        )
        self.deliver(second, bot)
        self.assertEqual([method.text for method in bot.methods], ["second"])

    def test_delivery_follows_creation_order_not_processing_order(self):
        first = self.job(
            update_id=10,
            methods=[SendMessage(chat_id=1, text="first")],
            processing_finished_at=self.now + timedelta(seconds=10),
        )
        second = self.job(
            update_id=11,
            methods=[SendMessage(chat_id=1, text="second")],
            processing_finished_at=self.now,
        )

        bot = RecordingBot()
        with patch(
            "django_telegram_q2.telegram.tasks.run_bot",
            side_effect=fake_run_bot(bot),
        ):
            telegram_deliver()
            telegram_deliver()

        self.assertEqual(
            [method.text for method in bot.methods],
            ["first", "second"],
        )
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertIsNotNone(first.delivery_finished_at)
        self.assertIsNotNone(second.delivery_finished_at)

    @override_settings(
        TELEGRAM_DELIVERY_RETRY_BASE_SECONDS=30,
        TELEGRAM_DELIVERY_RETRY_JITTER=0,
    )
    def test_temporary_failure_blocks_later_jobs_until_retry_completes(self):
        first = self.job(
            update_id=10,
            methods=[SendMessage(chat_id=1, text="first")],
        )
        second = self.job(
            update_id=11,
            methods=[SendMessage(chat_id=1, text="second")],
        )

        failing = RecordingBot(fail_on=1)
        self.deliver(first, failing)

        first.refresh_from_db()
        self.assertIsNotNone(first.delivery_next_retry_at)
        self.assertNotIn(second, Job.objects.ready_for_delivery())

        Job.objects.filter(pk=first.pk).update(
            delivery_next_retry_at=timezone.now() - timedelta(seconds=1)
        )
        retry_bot = RecordingBot()
        self.deliver(first, retry_bot)

        first.refresh_from_db()
        self.assertIsNotNone(first.delivery_finished_at)
        self.assertIn(second, Job.objects.ready_for_delivery())

        later_bot = RecordingBot()
        self.deliver(second, later_bot)
        self.assertEqual([method.text for method in later_bot.methods], ["second"])

    def test_terminal_failure_ends_the_stage(self):
        first = self.job(
            update_id=10,
            methods=[SendMessage(chat_id=1, text="first")],
        )
        second = self.job(
            update_id=11,
            methods=[SendMessage(chat_id=1, text="second")],
        )

        failing = RecordingBot(
            fail_on=1,
            error=TelegramBadRequest(SendMessage(chat_id=1, text="x"), "bad"),
        )
        with self.assertRaisesRegex(TelegramBadRequest, "bad"):
            self.deliver(first, failing)

        first.refresh_from_db()
        self.assertIsNotNone(first.delivery_finished_at)
        self.assertIn(second, Job.objects.ready_for_delivery())

        bot = RecordingBot()
        self.deliver(second, bot)
        self.assertEqual([method.text for method in bot.methods], ["second"])

    def test_stale_delivery_recovery_preserves_fifo(self):
        self.job(
            update_id=10,
            methods=[SendMessage(chat_id=1, text="first")],
            delivery_started_at=self.now - timedelta(hours=2),
        )
        second = self.job(
            update_id=11,
            methods=[SendMessage(chat_id=1, text="second")],
        )

        bot = RecordingBot()
        with (
            patch(
                "django_telegram_q2.telegram.tasks.run_bot",
                side_effect=fake_run_bot(bot),
            ),
            override_settings(Q2_DELIVERY_STALE_JOB_SECONDS=60),
        ):
            telegram_deliver()

        self.assertEqual([method.text for method in bot.methods], ["first"])
        second.refresh_from_db()
        self.assertIsNone(second.delivery_finished_at)


class SubscriberIndependenceTests(FifoTestCase):
    def test_users_of_one_chat_are_independent(self):
        first = self.job(update_id=10, chat_id=5, user_id=1)
        second = self.job(update_id=11, chat_id=5, user_id=2)

        self.assertIn(first, Job.objects.ready_for_processing())
        self.assertIn(second, Job.objects.ready_for_processing())

    def test_chats_of_one_user_are_independent(self):
        first = self.job(update_id=10, chat_id=5, user_id=1)
        second = self.job(update_id=11, chat_id=6, user_id=1)

        self.assertIn(first, Job.objects.ready_for_processing())
        self.assertIn(second, Job.objects.ready_for_processing())

    def test_bots_of_one_user_are_independent(self):
        first = self.job(update_id=10, bot=self.bot)
        second = self.job(update_id=11, bot=self.other_bot)

        self.assertIn(first, Job.objects.ready_for_processing())
        self.assertIn(second, Job.objects.ready_for_processing())

    def test_processing_and_delivery_of_different_subscribers_overlap(self):
        processed = self.job(
            update_id=10,
            user_id=1,
            methods=[SendMessage(chat_id=1, text="one")],
        )
        pending = self.job(update_id=11, user_id=2)

        seen: list[int] = []
        RecordingWorker(seen).run(job_pk=pending.pk)
        self.assertEqual(seen, [11])

        bot = RecordingBot()
        self.deliver(processed, bot)
        self.assertEqual([method.text for method in bot.methods], ["one"])


class AdvancementTests(FifoTestCase):
    @patch("django_telegram_q2.telegram.signals.enqueue_delivery")
    @patch("django_telegram_q2.telegram.tasks.async_task")
    def test_processing_completion_enqueues_the_next_job(
        self,
        tasks_async_task,
        signals_enqueue_delivery,
    ):
        first = self.job(update_id=10)
        second = self.job(update_id=11)
        seen: list[int] = []

        with self.captureOnCommitCallbacks(execute=True):
            RecordingWorker(seen).run(job_pk=first.pk)

        self.assertEqual(seen, [10])
        tasks_async_task.assert_any_call(settings.Q2_PROCESSING_FUNC, second.pk)
        signals_enqueue_delivery.assert_called_once_with(first.pk)

    @patch("django_telegram_q2.telegram.signals.enqueue_delivery")
    @patch("django_telegram_q2.telegram.tasks.async_task")
    def test_processing_error_still_enqueues_the_next_job(
        self,
        tasks_async_task,
        signals_enqueue_delivery,
    ):
        first = self.job(update_id=10)
        second = self.job(update_id=11)
        seen: list[int] = []

        with self.assertRaisesRegex(RuntimeError, "processing failed"):
            with self.captureOnCommitCallbacks(execute=True):
                RecordingWorker(seen, fail=True).run(job_pk=first.pk)

        tasks_async_task.assert_any_call(settings.Q2_PROCESSING_FUNC, second.pk)
        signals_enqueue_delivery.assert_called_once_with(first.pk)

    @patch("django_telegram_q2.telegram.tasks.async_task")
    def test_delivery_completion_enqueues_the_next_job(self, tasks_async_task):
        first = self.job(
            update_id=10,
            methods=[SendMessage(chat_id=1, text="first")],
        )
        second = self.job(
            update_id=11,
            methods=[SendMessage(chat_id=1, text="second")],
        )

        bot = RecordingBot()
        with (
            patch(
                "django_telegram_q2.telegram.tasks.run_bot",
                side_effect=fake_run_bot(bot),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            telegram_deliver(job_pk=first.pk)

        tasks_async_task.assert_any_call(DELIVERY_TASK_FUNC, second.pk)

    @patch("django_telegram_q2.telegram.tasks.async_task")
    def test_terminal_delivery_failure_enqueues_the_next_job(
        self,
        tasks_async_task,
    ):
        first = self.job(
            update_id=10,
            methods=[SendMessage(chat_id=1, text="first")],
        )
        second = self.job(
            update_id=11,
            methods=[SendMessage(chat_id=1, text="second")],
        )

        bot = RecordingBot(
            fail_on=1,
            error=TelegramBadRequest(SendMessage(chat_id=1, text="x"), "bad"),
        )
        with (
            patch(
                "django_telegram_q2.telegram.tasks.run_bot",
                side_effect=fake_run_bot(bot),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            with self.assertRaisesRegex(TelegramBadRequest, "bad"):
                telegram_deliver(job_pk=first.pk)

        tasks_async_task.assert_any_call(DELIVERY_TASK_FUNC, second.pk)

    @override_settings(
        TELEGRAM_DELIVERY_RETRY_BASE_SECONDS=30,
        TELEGRAM_DELIVERY_RETRY_JITTER=0,
    )
    @patch("django_telegram_q2.telegram.tasks.async_task")
    def test_temporary_failure_does_not_enqueue_the_next_job(
        self,
        tasks_async_task,
    ):
        first = self.job(
            update_id=10,
            methods=[SendMessage(chat_id=1, text="first")],
        )
        self.job(
            update_id=11,
            methods=[SendMessage(chat_id=1, text="second")],
        )

        bot = RecordingBot(fail_on=1)
        with (
            patch(
                "django_telegram_q2.telegram.tasks.run_bot",
                side_effect=fake_run_bot(bot),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            telegram_deliver(job_pk=first.pk)

        tasks_async_task.assert_not_called()
        self.assertTrue(Schedule.objects.filter(schedule_type=Schedule.ONCE).exists())

    @patch("django_telegram_q2.telegram.tasks.async_task")
    def test_advancement_skips_deleted_and_finished_jobs(self, tasks_async_task):
        job = self.job(update_id=10, methods=[SendMessage(chat_id=1, text="x")])
        Job.objects.filter(pk=job.pk).update(
            delivery_started_at=timezone.now(), delivery_finished_at=timezone.now()
        )

        enqueue_next_processing(999999)
        enqueue_next_delivery(job.pk)

        tasks_async_task.assert_not_called()

    @patch("django_telegram_q2.telegram.tasks.async_task")
    def test_periodic_tasks_are_the_backstop_for_missed_handoffs(
        self,
        tasks_async_task,
    ):
        seen: list[int] = []
        self.job(update_id=10)
        self.job(update_id=11)

        # Neither Job was handed off by a signal (for example, the callback was
        # lost with a crashed worker); polling still drains both in order.
        RecordingWorker(seen).run()
        RecordingWorker(seen).run()

        self.assertEqual(seen, [10, 11])


class AdminFifoTests(FifoTestCase):
    def setUp(self):
        self.admin = JobAdmin(Job, AdminSite())
        self.admin.message_user = MagicMock()
        self.request = MagicMock()

    @patch("django_telegram_q2.telegram.admin.enqueue_ack_chain")
    def test_retry_processing_cannot_bypass_fifo(self, admin_chain):
        earlier = self.job(update_id=10)
        later = self.job(
            update_id=11,
            raw_output=[],
            processing_started_at=self.now,
            processing_finished_at=self.now,
            processing_error="failed",
        )

        self.admin.retry_jobs(self.request, Job.objects.filter(pk=later.pk))
        admin_chain.assert_called_once_with(later.pk)
        # The queued chain runs the ACK attempt before processing; replay it
        # here without contacting Telegram.
        Job.objects.filter(pk=later.pk).update(ack_finished_at=timezone.now())

        seen: list[int] = []
        RecordingWorker(seen).run(job_pk=later.pk)
        self.assertEqual(seen, [])

        RecordingWorker(seen).run(job_pk=earlier.pk)
        RecordingWorker(seen).run(job_pk=later.pk)
        self.assertEqual(seen, [10, 11])

    @patch("django_telegram_q2.telegram.admin.enqueue_delivery")
    def test_retry_delivery_cannot_bypass_fifo(self, admin_enqueue_delivery):
        earlier = self.job(
            update_id=10,
            methods=[SendMessage(chat_id=1, text="earlier")],
        )
        later = self.job(
            update_id=11,
            methods=[SendMessage(chat_id=1, text="later")],
            delivery_started_at=self.now,
            delivery_finished_at=self.now,
            delivery_error="failed",
        )

        self.admin.retry_delivery_jobs(self.request, Job.objects.filter(pk=later.pk))
        admin_enqueue_delivery.assert_called_once_with(later.pk)

        bot = RecordingBot()
        self.deliver(later, bot)
        self.assertEqual(bot.methods, [])

        self.deliver(earlier, bot)
        self.assertEqual([method.text for method in bot.methods], ["earlier"])

    @patch("django_telegram_q2.telegram.admin.enqueue_delivery")
    def test_retry_of_a_historical_job_keeps_later_finished_jobs_untouched(
        self,
        admin_enqueue_delivery,
    ):
        historical = self.job(
            update_id=10,
            raw_output=[],
            processing_started_at=self.now,
            processing_finished_at=self.now,
            processing_error="failed",
        )
        finished_later = self.job(
            update_id=11,
            methods=[],
            delivery_started_at=self.now,
            delivery_finished_at=self.now,
        )

        self.admin.retry_jobs(self.request, Job.objects.filter(pk=historical.pk))
        # The queued chain runs the ACK attempt before processing.
        Job.objects.filter(pk=historical.pk).update(ack_finished_at=timezone.now())

        finished_later.refresh_from_db()
        self.assertIsNotNone(finished_later.processing_finished_at)
        self.assertIsNotNone(finished_later.delivery_finished_at)
        # The reopened historical Job takes its original place in the sequence.
        self.assertIn(historical, Job.objects.ready_for_processing())
