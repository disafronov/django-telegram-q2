"""ACK cleanup lifecycle: separate from processing and before delivery."""

from datetime import timedelta
from unittest.mock import patch

from aiogram.exceptions import TelegramServerError
from aiogram.methods import SendMessage, SetMessageReaction
from aiogram.types import Update
from aiogram.utils.serialization import deserialize_telegram_object_to_python
from asgiref.sync import async_to_sync
from django.test import TestCase, override_settings
from django.utils import timezone
from django_q.models import Schedule

from ..models import Bot, Job
from ..tasks import (
    ACK_CLEANUP_TASK_FUNC,
    DELIVERY_TASK_FUNC,
    enqueue_cleanup_chain,
    enqueue_delivery,
    enqueue_next_delivery,
    telegram_ack,
    telegram_ack_cleanup,
    telegram_deliver,
)

_TOKEN = "123456:ABC-DEF1234abcdef"
_REACTION = "\U0001f914"


def callback_input() -> list[dict]:
    """Return the stored raw_input of a Job created from a callback query."""
    update = Update.model_validate(
        {
            "update_id": 1,
            "callback_query": {
                "id": "callback-1",
                "from": {"id": 1, "is_bot": False, "first_name": "Alice"},
                "chat_instance": "chat-instance",
                "data": "payload",
                "message": {
                    "chat": {"id": 123, "type": "private"},
                    "message_id": 456,
                    "date": 1700000000,
                },
            },
        }
    )
    return [
        deserialize_telegram_object_to_python(
            update,
            include_api_method_name=False,
        )
    ]


class RecordingBot:
    """Minimal Bot replacement that records methods and can fail."""

    def __init__(self, error: Exception | None = None) -> None:
        self.methods: list = []
        self.error = error

    async def __call__(self, method):
        self.methods.append(method)

    async def set_message_reaction(self, **kwargs):
        self.methods.append(SetMessageReaction(**kwargs))
        if self.error is not None:
            raise self.error


def fake_run_bot(bot: RecordingBot):
    """Return a run_bot replacement that executes the action with *bot*."""

    def _run(_token, action):
        async def _invoke():
            return await action(bot)

        return async_to_sync(_invoke)()

    return _run


class AckCleanupTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="cleanup-test-bot",
            telegram_api_token=_TOKEN,
            telegram_bot_id=111,
            telegram_usernames=["CleanupBot"],
            ack_reaction=_REACTION,
        )

    def job(
        self,
        *,
        processed: bool = True,
        cleanup_done: bool = False,
        raw_output: list | None = None,
        **overrides,
    ) -> Job:
        values = {
            "bot": self.bot,
            "chat_id": 123,
            "user_id": 1,
            "message_id": 456,
            "raw_input": [],
            "ack_finished_at": timezone.now(),
            "ack_reaction": _REACTION,
            "raw_output": [] if processed else None,
            "processing_started_at": timezone.now() if processed else None,
            "processing_finished_at": timezone.now() if processed else None,
            "ack_cleanup_finished_at": timezone.now() if cleanup_done else None,
        }
        if raw_output is not None:
            values["raw_output"] = raw_output
        values.update(overrides)
        return Job.objects.create(**values)


class AckCleanupPlanningTests(AckCleanupTestCase):
    @patch("django_telegram_q2.telegram.tasks.async_chain")
    def test_cleanup_chain_orders_cleanup_before_delivery(self, mock_chain):
        enqueue_cleanup_chain(7)

        mock_chain.assert_called_once_with(
            [
                (ACK_CLEANUP_TASK_FUNC, (7,), {}),
                (DELIVERY_TASK_FUNC, (7,), {}),
            ]
        )

    @patch("django_telegram_q2.telegram.tasks.async_task")
    @patch("django_telegram_q2.telegram.tasks.async_chain")
    def test_delivery_planning_prepends_unfinished_cleanup(self, mock_chain, mock_task):
        job = self.job()

        enqueue_delivery(job.pk)

        mock_chain.assert_called_once_with(
            [
                (ACK_CLEANUP_TASK_FUNC, (job.pk,), {}),
                (DELIVERY_TASK_FUNC, (job.pk,), {}),
            ]
        )
        mock_task.assert_not_called()

    @patch("django_telegram_q2.telegram.tasks.async_task")
    @patch("django_telegram_q2.telegram.tasks.async_chain")
    def test_delivery_planning_skips_a_finished_cleanup(self, mock_chain, mock_task):
        job = self.job(cleanup_done=True)

        enqueue_delivery(job.pk)

        mock_task.assert_called_once_with(DELIVERY_TASK_FUNC, job.pk)
        mock_chain.assert_not_called()

    @patch("django_telegram_q2.telegram.tasks.async_task")
    @patch("django_telegram_q2.telegram.tasks.async_chain")
    def test_missing_job_falls_back_to_the_chain(self, mock_chain, mock_task):
        enqueue_delivery(10**9)

        mock_chain.assert_called_once()
        mock_task.assert_not_called()

    @patch("django_telegram_q2.telegram.tasks.enqueue_cleanup_chain")
    @patch("django_telegram_q2.telegram.tasks.async_task")
    def test_delivery_hand_off_plans_a_lost_cleanup(self, mock_task, mock_chain):
        first = self.job(
            cleanup_done=True,
            delivery_started_at=timezone.now(),
            delivery_finished_at=timezone.now(),
        )
        second = self.job(cleanup_done=False, message_id=789)

        enqueue_next_delivery(first.pk)

        mock_chain.assert_called_once_with(second.pk)
        mock_task.assert_not_called()


class AckCleanupTaskTests(AckCleanupTestCase):
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_removes_the_source_message_reaction_and_finishes(self, run_bot):
        bot = RecordingBot()
        run_bot.side_effect = fake_run_bot(bot)
        job = self.job()

        telegram_ack_cleanup(job.pk)

        job.refresh_from_db()
        self.assertIsNotNone(job.ack_cleanup_finished_at)
        [method] = bot.methods
        self.assertIsInstance(method, SetMessageReaction)
        self.assertEqual(method.chat_id, 123)
        self.assertEqual(method.message_id, 456)
        self.assertEqual(method.reaction, [])

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_uses_the_ack_snapshot_not_the_current_bot_setting(self, run_bot):
        bot = RecordingBot()
        run_bot.side_effect = fake_run_bot(bot)
        job = self.job()
        self.bot.ack_reaction = "\U0001f44d"
        self.bot.save(update_fields=["ack_reaction"])

        telegram_ack_cleanup(job.pk)

        [method] = bot.methods
        self.assertEqual(method.reaction, [])

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_disabled_ack_finishes_without_calling_telegram(self, run_bot):
        job = self.job(ack_reaction="")

        telegram_ack_cleanup(job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertIsNotNone(job.ack_cleanup_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_job_without_message_finishes_without_calling_telegram(self, run_bot):
        job = self.job(message_id=None)

        telegram_ack_cleanup(job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertIsNotNone(job.ack_cleanup_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_callback_query_finishes_without_removing_a_reaction(self, run_bot):
        job = self.job(raw_input=callback_input())

        telegram_ack_cleanup(job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertIsNotNone(job.ack_cleanup_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_repeated_call_does_not_remove_again(self, run_bot):
        job = self.job(cleanup_done=True)

        telegram_ack_cleanup(job.pk)

        run_bot.assert_not_called()

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_unprocessed_job_leaves_the_attempt_unfinished(self, run_bot):
        job = self.job(processed=False)

        telegram_ack_cleanup(job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertIsNone(job.ack_cleanup_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_unconfirmed_bot_leaves_the_attempt_unfinished(self, run_bot):
        self.bot.telegram_bot_id = None
        self.bot.save(update_fields=["telegram_bot_id"])
        job = self.job()

        telegram_ack_cleanup(job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertIsNone(job.ack_cleanup_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_cleanup_resumes_after_the_identity_is_confirmed(self, run_bot):
        self.bot.telegram_bot_id = None
        self.bot.save(update_fields=["telegram_bot_id"])
        job = self.job()

        telegram_ack_cleanup(job.pk)
        job.refresh_from_db()
        self.assertIsNone(job.ack_cleanup_finished_at)

        self.bot.telegram_bot_id = 111
        self.bot.save(update_fields=["telegram_bot_id"])
        bot = RecordingBot()
        run_bot.side_effect = fake_run_bot(bot)

        telegram_ack_cleanup(job.pk)

        job.refresh_from_db()
        self.assertIsNotNone(job.ack_cleanup_finished_at)
        self.assertEqual(len(bot.methods), 1)

    @patch("django_telegram_q2.telegram.tasks.logger")
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_telegram_failure_is_logged_and_finishes_the_attempt(self, run_bot, logger):
        run_bot.side_effect = TelegramServerError(
            SetMessageReaction(chat_id=123, message_id=456),
            "api down",
        )
        job = self.job()

        telegram_ack_cleanup(job.pk)

        logger.error.assert_called_once()
        job.refresh_from_db()
        self.assertIsNotNone(job.ack_cleanup_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_completion_time_is_taken_after_the_api_call(self, run_bot):
        started = timezone.now()
        finished = started + timedelta(seconds=7)
        events: list[str] = []

        class SlowBot:
            async def set_message_reaction(self, **kwargs):
                events.append("reaction")

        def _run(_token, action):
            async def _invoke():
                await action(SlowBot())

            result = async_to_sync(_invoke)()
            events.append("return")
            return result

        run_bot.side_effect = _run

        def fake_now():
            events.append("now")
            return finished if "return" in events else started

        job = self.job()
        with patch(
            "django_telegram_q2.telegram.tasks.timezone.now",
            side_effect=fake_now,
        ):
            telegram_ack_cleanup(job.pk)

        job.refresh_from_db()
        self.assertEqual(job.ack_cleanup_finished_at, finished)
        self.assertEqual(events, ["reaction", "return", "now"])

    @patch("django_telegram_q2.telegram.tasks.logger")
    def test_missing_job_logs_a_warning(self, logger):
        telegram_ack_cleanup(10**9)

        logger.warning.assert_called_once()

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_failed_ack_leaves_no_reaction_for_cleanup(self, run_bot):
        run_bot.side_effect = TelegramServerError(
            SetMessageReaction(chat_id=123, message_id=456),
            "api down",
        )
        job = self.job(processed=False, ack_finished_at=None)

        telegram_ack(job.pk)
        job.refresh_from_db()
        self.assertIsNotNone(job.ack_finished_at)
        self.assertEqual(job.ack_reaction, "")

        Job.objects.filter(pk=job.pk).update(
            raw_output=[],
            processing_started_at=timezone.now(),
            processing_finished_at=timezone.now(),
        )
        bot = RecordingBot()
        run_bot.side_effect = fake_run_bot(bot)

        telegram_ack_cleanup(job.pk)

        run_bot.assert_called_once()
        self.assertEqual(bot.methods, [])
        job.refresh_from_db()
        self.assertIsNotNone(job.ack_cleanup_finished_at)


class AckCleanupDeliveryGateTests(AckCleanupTestCase):
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_direct_delivery_waits_for_a_finished_cleanup(self, run_bot):
        job = self.job()

        telegram_deliver(job_pk=job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertIsNone(job.delivery_started_at)

    @patch("django_telegram_q2.telegram.tasks.enqueue_cleanup_chain")
    def test_delivery_poll_recovers_a_lost_cleanup_chain(self, mock_chain):
        job = self.job()

        with self.captureOnCommitCallbacks(execute=True):
            telegram_deliver()

        mock_chain.assert_called_once_with(job.pk)

    def test_awaiting_cleanup_is_limited_to_the_delivery_head(self):
        earlier = self.job(processed=True)
        later = self.job(
            processed=True,
            message_id=789,
        )

        self.assertEqual(
            list(Job.objects.awaiting_ack_cleanup().values_list("pk", flat=True)),
            [earlier.pk],
        )
        self.assertNotIn(
            later.pk,
            Job.objects.awaiting_ack_cleanup().values_list("pk", flat=True),
        )

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_delivery_after_cleanup_sends_only_application_output(self, run_bot):
        bot = RecordingBot()
        run_bot.side_effect = fake_run_bot(bot)
        job = self.job()

        telegram_ack_cleanup(job.pk)
        bot.methods.clear()
        telegram_deliver(job_pk=job.pk)

        self.assertEqual(bot.methods, [])
        job.refresh_from_db()
        self.assertIsNotNone(job.delivery_finished_at)


class AckCleanupRetryTests(AckCleanupTestCase):
    @override_settings(
        TELEGRAM_DELIVERY_RETRY_BASE_SECONDS=1,
        TELEGRAM_DELIVERY_RETRY_JITTER=0,
    )
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_automatic_delivery_retry_does_not_repeat_the_cleanup(self, run_bot):
        message = SendMessage(chat_id=123, text="hi")
        job = self.job(
            cleanup_done=True,
            raw_output=[{"method": "sendMessage", "chat_id": 123, "text": "hi"}],
        )
        finished_at = job.ack_cleanup_finished_at

        class FailingBot:
            async def __call__(self, method):
                raise TelegramServerError(method, "api down")

        def _run(_token, action):
            return async_to_sync(action)(FailingBot())

        run_bot.side_effect = _run

        telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertEqual(job.ack_cleanup_finished_at, finished_at)
        self.assertEqual(job.delivery_attempt_count, 1)
        self.assertTrue(Schedule.objects.filter(schedule_type=Schedule.ONCE).exists())

        Job.objects.filter(pk=job.pk).update(
            delivery_next_retry_at=timezone.now() - timedelta(seconds=1)
        )
        bot = RecordingBot()
        run_bot.side_effect = fake_run_bot(bot)
        telegram_deliver(job_pk=job.pk)

        self.assertEqual(bot.methods, [message])

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_application_removal_is_delivered_as_is(self, run_bot):
        removal = {
            "method": "setMessageReaction",
            "chat_id": 123,
            "message_id": 456,
            "reaction": [],
        }
        bot = RecordingBot()
        run_bot.side_effect = fake_run_bot(bot)
        job = self.job(cleanup_done=True, raw_output=[removal])

        telegram_deliver(job_pk=job.pk)

        self.assertEqual(len(bot.methods), 1)
        self.assertIsInstance(bot.methods[0], SetMessageReaction)
        self.assertEqual(bot.methods[0].reaction, [])
        job.refresh_from_db()
        self.assertIsNotNone(job.delivery_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_late_cleanup_does_not_delete_an_application_reaction(self, run_bot):
        job = self.job(
            cleanup_done=True,
            raw_output=[
                {
                    "method": "setMessageReaction",
                    "chat_id": 123,
                    "message_id": 456,
                    "reaction": [{"type": "emoji", "emoji": "👍"}],
                }
            ],
            delivery_started_at=timezone.now(),
            delivery_finished_at=timezone.now(),
        )

        telegram_ack_cleanup(job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertIsNotNone(job.ack_cleanup_finished_at)


class LateAckTests(AckCleanupTestCase):
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_ack_does_not_restore_a_reaction_after_cleanup(self, run_bot):
        job = self.job(
            cleanup_done=True,
            ack_finished_at=None,
        )

        telegram_ack(job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertIsNotNone(job.ack_finished_at)
        self.assertEqual(job.ack_reaction, "")


class CleanupSettingsTests(AckCleanupTestCase):
    def test_cleanup_is_recovered_by_the_delivery_poll_only(self):
        from ..apps import MANAGED_SCHEDULES

        # The existing delivery poll recovers lost chains; the cleanup stage
        # intentionally adds no periodic schedule of its own.
        self.assertNotIn(
            "django_telegram_q2.telegram.tasks.telegram_ack_cleanup",
            {entry["func"] for entry in MANAGED_SCHEDULES},
        )
