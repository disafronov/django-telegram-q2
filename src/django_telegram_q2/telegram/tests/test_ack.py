"""ACK → processing ordering and the service reaction lifecycle."""

from datetime import timedelta
from unittest.mock import patch

from aiogram.exceptions import TelegramBadRequest, TelegramServerError
from aiogram.methods import AnswerCallbackQuery, SendMessage, SetMessageReaction
from aiogram.types import ReactionTypeEmoji
from aiogram.utils.serialization import deserialize_telegram_object
from asgiref.sync import async_to_sync
from django.conf import settings
from django.test import TestCase, override_settings
from django.utils import timezone
from django_q.models import Schedule

from .. import outputs
from ..models import Bot, Job
from ..tasks import (
    ACK_TASK_FUNC,
    enqueue_ack_chain,
    enqueue_next_processing,
    enqueue_processing,
    telegram_ack,
    telegram_deliver,
)
from ..worker import Worker

_TOKEN = "123456:ABC-DEF1234abcdef"
_ACK_REACTION = "\U0001f914"


def method_payload(method) -> dict:
    """Serialize a TelegramMethod for storage in Job.raw_output."""
    return deserialize_telegram_object(method).data


def callback_input() -> list[dict]:
    """Return the stored raw_input of a Job created from a callback query."""
    from aiogram.types import Update
    from aiogram.utils.serialization import deserialize_telegram_object_to_python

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
    """Minimal Bot replacement that records methods and can fail once."""

    def __init__(self, fail_on: int | None = None, error: Exception | None = None):
        self.methods = []
        self.fail_on = fail_on
        self.error = error

    def _record(self, method):
        self.methods.append(method)
        if self.fail_on is not None and len(self.methods) == self.fail_on:
            if self.error is not None:
                raise self.error
            raise TelegramServerError(method, "api down")

    async def __call__(self, method):
        self._record(method)

    async def set_message_reaction(self, **kwargs):
        self._record(SetMessageReaction(**kwargs))

    async def send_message(self, **kwargs):
        self._record(SendMessage(**kwargs))

    async def answer_callback_query(self, **kwargs):
        self._record(AnswerCallbackQuery(**kwargs))


def fake_run_bot(bot: RecordingBot):
    """Return a run_bot replacement that executes the action with *bot*."""

    def _run(_token, action):
        # Wrap the aiogram-style lambda in a real coroutine so the sync
        # bridge does not warn about a non-async callable.
        async def _invoke():
            return await action(bot)

        return async_to_sync(_invoke)()

    return _run


class AckTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="ack-test-bot",
            telegram_api_token=_TOKEN,
            telegram_bot_id=111,
            telegram_usernames=["AckBot"],
            ack_reaction=_ACK_REACTION,
        )

    def job(self, *, ack: bool = True, **overrides) -> Job:
        """Create a Job, acknowledged unless asked otherwise."""
        values = {
            "bot": self.bot,
            "chat_id": 123,
            "user_id": 1,
            "message_id": 456,
            "raw_input": [],
            "ack_finished_at": timezone.now() if ack else None,
            "ack_reaction": _ACK_REACTION if ack else "",
        }
        values.update(overrides)
        return Job.objects.create(**values)

    def claimed_job(self, **overrides) -> Job:
        """Create an acknowledged Job that the worker has already claimed."""
        overrides.setdefault("processing_started_at", timezone.now())
        return self.job(**overrides)

    def processed_job(self, methods: list | None = None) -> Job:
        """Create a Job with a finished processing stage and stored output."""
        job = self.job(
            raw_output=[],
            processing_started_at=timezone.now(),
            processing_finished_at=timezone.now(),
        )
        if methods is not None:
            outputs.store_result(job, methods)
            job.refresh_from_db()
        return job

    def failed_job(self, error: str = "handler failed", **overrides) -> Job:
        """Create a Job whose processing failed and persist its error delivery."""
        overrides.setdefault("processing_started_at", timezone.now())
        job = self.job(**overrides)
        outputs.store_error(job, error)
        job.refresh_from_db()
        return job

    def deliver(self, job: Job, bot: RecordingBot) -> None:
        with patch(
            "django_telegram_q2.telegram.tasks.run_bot",
            side_effect=fake_run_bot(bot),
        ):
            telegram_deliver(job_pk=job.pk)


class AckChainPlanningTests(AckTestCase):
    @patch("django_telegram_q2.telegram.tasks.async_chain")
    def test_chain_runs_ack_before_processing(self, mock_chain):
        enqueue_ack_chain(7)

        mock_chain.assert_called_once_with(
            [
                (ACK_TASK_FUNC, (7,), {}),
                (settings.Q2_PROCESSING_FUNC, (7,), {}),
            ]
        )

    @patch("django_telegram_q2.telegram.tasks.async_task")
    @patch("django_telegram_q2.telegram.tasks.async_chain")
    def test_processing_hand_off_prepends_a_pending_ack(self, mock_chain, mock_task):
        job = self.job(ack=False)

        enqueue_processing(job.pk)

        mock_chain.assert_called_once_with(
            [
                (ACK_TASK_FUNC, (job.pk,), {}),
                (settings.Q2_PROCESSING_FUNC, (job.pk,), {}),
            ]
        )
        mock_task.assert_not_called()

    @patch("django_telegram_q2.telegram.tasks.async_task")
    @patch("django_telegram_q2.telegram.tasks.async_chain")
    def test_processing_hand_off_skips_a_finished_ack(self, mock_chain, mock_task):
        job = self.job()

        enqueue_processing(job.pk)

        mock_task.assert_called_once_with(settings.Q2_PROCESSING_FUNC, job.pk)
        mock_chain.assert_not_called()

    @patch("django_telegram_q2.telegram.tasks.async_task")
    @patch("django_telegram_q2.telegram.tasks.async_chain")
    def test_missing_job_falls_back_to_the_chain(self, mock_chain, mock_task):
        enqueue_processing(10**9)

        mock_chain.assert_called_once()
        mock_task.assert_not_called()


class AckTaskTests(AckTestCase):
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_ack_sets_the_reaction_and_finishes_the_attempt(self, run_bot):
        bot = RecordingBot()
        run_bot.side_effect = fake_run_bot(bot)
        job = self.job(ack=False)

        telegram_ack(job.pk)

        job.refresh_from_db()
        self.assertIsNotNone(job.ack_finished_at)
        [method] = bot.methods
        self.assertIsInstance(method, SetMessageReaction)
        self.assertEqual(method.chat_id, 123)
        self.assertEqual(method.message_id, 456)
        self.assertEqual(
            method.reaction,
            [ReactionTypeEmoji(emoji=_ACK_REACTION)],
        )

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_each_bot_uses_its_own_reaction(self, run_bot):
        other = Bot.objects.create(
            name="other-ack-bot",
            telegram_api_token=_TOKEN,
            telegram_bot_id=222,
            telegram_usernames=["OtherAckBot"],
            ack_reaction="\U0001f44d",
        )
        first = self.job(ack=False)
        second = Job.objects.create(
            bot=other,
            chat_id=123,
            user_id=1,
            message_id=456,
            raw_input=[],
        )

        for job, expected in ((first, _ACK_REACTION), (second, "\U0001f44d")):
            recorder = RecordingBot()
            run_bot.side_effect = fake_run_bot(recorder)

            telegram_ack(job.pk)

            job.refresh_from_db()
            self.assertEqual(job.ack_reaction, expected)
            self.assertEqual(
                recorder.methods[0].reaction,
                [ReactionTypeEmoji(emoji=expected)],
            )

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_cleanup_survives_clearing_the_bot_reaction(self, run_bot):
        run_bot.side_effect = fake_run_bot(RecordingBot())
        job = self.claimed_job(ack=False)
        telegram_ack(job.pk)

        self.bot.ack_reaction = ""
        self.bot.save(update_fields=["ack_reaction"])
        job.refresh_from_db()

        outputs.store_result(job, [SendMessage(chat_id=123, text="hi")])

        job.refresh_from_db()
        self.assertEqual(
            [payload["method"] for payload in job.raw_output],
            ["sendMessage", "setMessageReaction"],
        )

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_cleanup_is_not_invented_for_a_disabled_reaction(self, run_bot):
        self.bot.ack_reaction = ""
        self.bot.save(update_fields=["ack_reaction"])
        job = self.claimed_job(ack=False)

        telegram_ack(job.pk)
        job.refresh_from_db()
        self.assertEqual(job.ack_reaction, "")
        run_bot.assert_not_called()

        self.bot.ack_reaction = _ACK_REACTION
        self.bot.save(update_fields=["ack_reaction"])

        outputs.store_result(job, [])

        job.refresh_from_db()
        self.assertEqual(job.raw_output, [])

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_skips_a_bot_without_confirmed_credentials(self, run_bot):
        cases = [(None, ["AckBot"]), (111, [])]
        for telegram_bot_id, usernames in cases:
            with self.subTest(telegram_bot_id=telegram_bot_id, usernames=usernames):
                self.bot.telegram_bot_id = telegram_bot_id
                self.bot.telegram_usernames = usernames
                self.bot.save()
                job = self.job(ack=False)

                telegram_ack(job.pk)

                job.refresh_from_db()
                self.assertIsNone(job.ack_finished_at)
        run_bot.assert_not_called()

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_ack_resumes_after_the_identity_is_confirmed(self, run_bot):
        self.bot.telegram_bot_id = None
        self.bot.telegram_usernames = ["AckBot"]
        self.bot.save()
        job = self.job(ack=False)

        telegram_ack(job.pk)

        job.refresh_from_db()
        self.assertIsNone(job.ack_finished_at)

        self.bot.telegram_bot_id = 111
        self.bot.save()
        recorder = RecordingBot()
        run_bot.side_effect = fake_run_bot(recorder)

        telegram_ack(job.pk)

        job.refresh_from_db()
        self.assertIsNotNone(job.ack_finished_at)
        self.assertEqual(len(recorder.methods), 1)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_completion_time_is_taken_after_the_api_call(self, run_bot):
        started = timezone.now()
        finished = started + timedelta(seconds=7)
        clock = {"now": started}
        events: list[str] = []

        class SlowBot:
            async def set_message_reaction(self, **kwargs):
                events.append("reaction")
                clock["now"] = finished

        async def _run(_token, action):
            await action(SlowBot())

        run_bot.side_effect = lambda _token, action: async_to_sync(_run)(_token, action)

        def fake_now():
            events.append("now")
            return clock["now"]

        job = self.job(ack=False)
        with patch(
            "django_telegram_q2.telegram.tasks.timezone.now",
            side_effect=fake_now,
        ):
            telegram_ack(job.pk)

        job.refresh_from_db()
        self.assertEqual(job.ack_finished_at, finished)
        self.assertEqual(job.updated_at, finished)
        self.assertEqual(events, ["reaction", "now"])

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_telegram_failure_still_finishes_the_attempt(self, run_bot):
        run_bot.side_effect = TelegramServerError(
            SetMessageReaction(chat_id=123, message_id=456),
            "api down",
        )
        job = self.job(ack=False)

        telegram_ack(job.pk)

        job.refresh_from_db()
        self.assertIsNotNone(job.ack_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_disabled_ack_finishes_without_calling_telegram(self, run_bot):
        self.bot.ack_reaction = ""
        self.bot.save(update_fields=["ack_reaction"])
        job = self.job(ack=False)

        telegram_ack(job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertIsNotNone(job.ack_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_job_without_message_finishes_without_calling_telegram(self, run_bot):
        job = self.job(ack=False, message_id=None)

        telegram_ack(job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertIsNotNone(job.ack_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_repeated_call_does_not_restore_the_reaction(self, run_bot):
        job = self.job()

        telegram_ack(job.pk)

        run_bot.assert_not_called()

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_stale_ack_after_delivery_does_not_restore_the_reaction(self, run_bot):
        job = self.job(
            ack=False,
            raw_output=[],
            processing_started_at=timezone.now(),
            processing_finished_at=timezone.now(),
            delivery_started_at=timezone.now(),
            delivery_finished_at=timezone.now(),
        )

        telegram_ack(job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertIsNotNone(job.ack_finished_at)

    @patch("django_telegram_q2.telegram.tasks.logger")
    def test_missing_job_logs_a_warning(self, mock_logger):
        telegram_ack(10**9)

        mock_logger.warning.assert_called_once()


class CallbackAckTaskTests(AckTestCase):
    """A callback query is acknowledged without the service reaction."""

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_answers_the_callback_query_without_a_reaction(self, run_bot):
        bot = RecordingBot()
        run_bot.side_effect = fake_run_bot(bot)
        job = self.job(ack=False, raw_input=callback_input())

        telegram_ack(job.pk)

        job.refresh_from_db()
        self.assertIsNotNone(job.ack_finished_at)
        [method] = bot.methods
        self.assertIsInstance(method, AnswerCallbackQuery)
        self.assertEqual(method.callback_query_id, "callback-1")
        self.assertIsNone(method.text)
        self.assertIsNone(method.show_alert)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_answers_the_callback_query_with_ack_disabled(self, run_bot):
        bot = RecordingBot()
        self.bot.ack_reaction = ""
        self.bot.save(update_fields=["ack_reaction"])
        run_bot.side_effect = fake_run_bot(bot)
        job = self.job(ack=False, raw_input=callback_input())

        telegram_ack(job.pk)

        self.assertIsInstance(bot.methods[0], AnswerCallbackQuery)
        job.refresh_from_db()
        self.assertIsNotNone(job.ack_finished_at)
        self.assertEqual(job.ack_reaction, "")

    @patch("django_telegram_q2.telegram.tasks.logger")
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_answer_failure_still_finishes_the_attempt(self, run_bot, logger):
        run_bot.side_effect = TelegramServerError(
            AnswerCallbackQuery(callback_query_id="callback-1"),
            "api down",
        )
        job = self.job(ack=False, raw_input=callback_input())

        telegram_ack(job.pk)

        logger.error.assert_called_once()
        job.refresh_from_db()
        self.assertIsNotNone(job.ack_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_repeated_ack_does_not_answer_twice(self, run_bot):
        job = self.job(raw_input=callback_input())

        telegram_ack(job.pk)

        run_bot.assert_not_called()

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_ack_does_not_wait_for_earlier_jobs(self, run_bot):
        bot = RecordingBot()
        run_bot.side_effect = fake_run_bot(bot)
        earlier = self.job(ack=False)
        callback_job = self.job(ack=False, raw_input=callback_input())

        telegram_ack(callback_job.pk)

        callback_job.refresh_from_db()
        earlier.refresh_from_db()
        self.assertIsNotNone(callback_job.ack_finished_at)
        self.assertIsNone(earlier.ack_finished_at)
        self.assertIsInstance(bot.methods[0], AnswerCallbackQuery)

    def test_error_delivery_has_no_reaction_removal(self):
        job = self.failed_job(raw_input=callback_input())
        bot = RecordingBot()

        self.deliver(job, bot)

        self.assertEqual(len(bot.methods), 1)
        self.assertIsInstance(bot.methods[0], SendMessage)
        job.refresh_from_db()
        self.assertEqual(
            [payload["method"] for payload in job.raw_output],
            ["sendMessage"],
        )


class ProcessingGateTests(AckTestCase):
    def test_unacknowledged_head_is_not_ready(self):
        job = self.job(ack=False)

        self.assertNotIn(job, Job.objects.ready_for_processing())
        self.assertIn(job, Job.objects.awaiting_ack())

        Job.objects.filter(pk=job.pk).update(ack_finished_at=timezone.now())

        self.assertIn(job, Job.objects.ready_for_processing())
        self.assertNotIn(job, Job.objects.awaiting_ack())

    def test_later_job_is_not_a_recovery_candidate(self):
        first = self.job(ack=False)
        second = self.job(ack=False)

        self.assertEqual(
            list(Job.objects.awaiting_ack().values_list("pk", flat=True)),
            [first.pk],
        )
        self.assertNotIn(
            second.pk, Job.objects.ready_for_processing().values_list("pk", flat=True)
        )

    def test_worker_does_not_process_before_the_ack(self):
        seen: list[int] = []
        job = self.job(ack=False)

        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                seen.append(bot_id)
                return [], None

        _Sub().run(job_pk=job.pk)

        self.assertEqual(seen, [])
        job.refresh_from_db()
        self.assertIsNone(job.processing_started_at)

    def test_poll_replans_the_ack_chain_of_the_head(self):
        job = self.job(ack=False)
        seen: list[int] = []

        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                seen.append(bot_id)
                return [], None

        with (
            patch("django_telegram_q2.telegram.worker.enqueue_ack_chain") as mock_chain,
            self.captureOnCommitCallbacks(execute=True),
        ):
            _Sub().run()

        mock_chain.assert_called_once_with(job.pk)
        self.assertEqual(seen, [])

    def test_recovery_respects_poll_filters(self):
        self.job(ack=False)

        class _Sub(Worker):
            poll_filters = {"bot__name": "no-such-bot"}

            def process(self, *, bot_id, updates):
                return [], None

        with (
            patch("django_telegram_q2.telegram.worker.enqueue_ack_chain") as mock_chain,
            self.captureOnCommitCallbacks(execute=True),
        ):
            _Sub().run()

        mock_chain.assert_not_called()

    def test_unacknowledged_job_does_not_block_another_subscriber(self):
        blocked = self.job(ack=False, chat_id=1, user_id=1)
        other = self.job(chat_id=2, user_id=2)

        ready = Job.objects.ready_for_processing()
        self.assertIn(other, ready)
        self.assertNotIn(blocked, ready)

    def test_fifo_hand_off_schedules_the_ack_chain_of_the_next_job(self):
        first = self.processed_job()
        second = self.job(ack=False)

        with (
            patch("django_telegram_q2.telegram.tasks.enqueue_ack_chain") as chain,
            patch("django_telegram_q2.telegram.tasks.async_task") as task,
        ):
            enqueue_next_processing(first.pk)

        chain.assert_called_once_with(second.pk)
        task.assert_not_called()


class AckCleanupPlanTests(AckTestCase):
    def test_application_without_reaction_gets_a_cleanup_operation(self):
        job = self.claimed_job()

        outputs.store_result(job, [SendMessage(chat_id=123, text="hi")])

        job.refresh_from_db()
        self.assertEqual(
            [payload["method"] for payload in job.raw_output],
            ["sendMessage", "setMessageReaction"],
        )
        cleanup = job.raw_output[-1]
        self.assertEqual(cleanup["chat_id"], 123)
        self.assertEqual(cleanup["message_id"], 456)
        self.assertEqual(cleanup["reaction"], [])

    def test_empty_operation_list_still_cleans_up(self):
        job = self.claimed_job()

        outputs.store_result(job, [])

        job.refresh_from_db()
        self.assertEqual(
            [payload["method"] for payload in job.raw_output],
            ["setMessageReaction"],
        )

    def test_application_reaction_is_kept(self):
        reaction = SetMessageReaction(
            chat_id=123,
            message_id=456,
            reaction=[ReactionTypeEmoji(emoji="👍")],
        )
        job = self.claimed_job()

        outputs.store_result(job, [reaction])

        job.refresh_from_db()
        self.assertEqual(job.raw_output, [method_payload(reaction)])

    def test_application_removal_is_not_duplicated(self):
        removal = SetMessageReaction(chat_id=123, message_id=456, reaction=[])
        job = self.claimed_job()

        outputs.store_result(job, [removal])

        job.refresh_from_db()
        self.assertEqual(job.raw_output, [method_payload(removal)])

    def test_reaction_on_another_message_is_not_a_replacement(self):
        other = SetMessageReaction(
            chat_id=123,
            message_id=999,
            reaction=[ReactionTypeEmoji(emoji="👍")],
        )
        job = self.claimed_job()

        outputs.store_result(job, [other])

        job.refresh_from_db()
        self.assertEqual(
            [payload["method"] for payload in job.raw_output],
            ["setMessageReaction", "setMessageReaction"],
        )
        self.assertEqual(job.raw_output[-1]["message_id"], 456)
        self.assertEqual(job.raw_output[-1]["reaction"], [])

    def test_disabled_ack_adds_no_cleanup(self):
        job = self.claimed_job(ack_reaction="")

        outputs.store_result(job, [])

        job.refresh_from_db()
        self.assertEqual(job.raw_output, [])

    def test_unfinished_ack_adds_no_cleanup(self):
        job = self.claimed_job(ack=False)

        outputs.store_result(job, [])

        job.refresh_from_db()
        self.assertEqual(job.raw_output, [])

    def test_missing_message_adds_no_cleanup(self):
        job = self.claimed_job(message_id=None)

        outputs.store_result(job, [])

        job.refresh_from_db()
        self.assertEqual(job.raw_output, [])


class AckCleanupDeliveryTests(AckTestCase):
    def test_cleanup_runs_after_the_application_operations(self):
        message = SendMessage(chat_id=123, text="hi")
        job = self.processed_job([message])
        bot = RecordingBot()

        self.deliver(job, bot)

        self.assertEqual(len(bot.methods), 2)
        self.assertEqual(bot.methods[0], message)
        self.assertIsInstance(bot.methods[1], SetMessageReaction)
        self.assertEqual(bot.methods[1].reaction, [])
        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 2)
        self.assertIsNotNone(job.delivery_finished_at)

    def test_application_reaction_is_preserved(self):
        reaction = SetMessageReaction(
            chat_id=123,
            message_id=456,
            reaction=[ReactionTypeEmoji(emoji="👍")],
        )
        job = self.processed_job([reaction])
        bot = RecordingBot()

        self.deliver(job, bot)

        self.assertEqual(bot.methods, [reaction])

    def test_empty_output_still_clears_the_service_reaction(self):
        job = self.processed_job([])
        bot = RecordingBot()

        self.deliver(job, bot)

        self.assertEqual(len(bot.methods), 1)
        self.assertIsInstance(bot.methods[0], SetMessageReaction)
        self.assertEqual(bot.methods[0].reaction, [])

    def test_processing_error_clears_the_reaction_before_the_message(self):
        job = self.failed_job()
        self.assertEqual(
            [payload["method"] for payload in job.raw_output],
            ["setMessageReaction", "sendMessage"],
        )
        bot = RecordingBot()

        self.deliver(job, bot)

        self.assertIsInstance(bot.methods[0], SetMessageReaction)
        self.assertEqual(bot.methods[0].reaction, [])
        self.assertIsInstance(bot.methods[1], SendMessage)
        self.assertEqual(bot.methods[1].text, "handler failed")
        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 2)

    def test_processing_error_without_ack_skips_the_cleanup(self):
        job = self.failed_job(ack=False)
        self.assertEqual(
            [payload["method"] for payload in job.raw_output],
            ["sendMessage"],
        )
        bot = RecordingBot()

        self.deliver(job, bot)

        self.assertEqual(len(bot.methods), 1)
        self.assertIsInstance(bot.methods[0], SendMessage)

    def test_disabled_ack_skips_the_cleanup(self):
        job = self.processed_job([])
        Job.objects.filter(pk=job.pk).update(ack_reaction="")
        job.refresh_from_db()

        outputs.store_result(job, [])
        job.refresh_from_db()

        self.assertEqual(job.raw_output, [])

    def test_transient_cleanup_failure_is_retried_without_repeating_output(self):
        message = SendMessage(chat_id=123, text="hi")
        job = self.processed_job([message])
        failing = RecordingBot(fail_on=2)

        self.deliver(job, failing)

        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 1)
        self.assertEqual(job.delivery_attempt_count, 1)
        self.assertIsNone(job.delivery_finished_at)
        self.assertTrue(Schedule.objects.filter(schedule_type=Schedule.ONCE).exists())

        Job.objects.filter(pk=job.pk).update(
            delivery_next_retry_at=timezone.now() - timedelta(seconds=1)
        )
        retry = RecordingBot()
        self.deliver(job, retry)

        self.assertEqual(len(retry.methods), 1)
        self.assertIsInstance(retry.methods[0], SetMessageReaction)
        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 2)
        self.assertIsNotNone(job.delivery_finished_at)

    def test_rejected_automatic_cleanup_is_a_terminal_failure(self):
        job = self.processed_job([SendMessage(chat_id=123, text="hi")])
        bot = RecordingBot(
            fail_on=2,
            error=TelegramBadRequest(
                SetMessageReaction(chat_id=123, message_id=456),
                "message to react not found",
            ),
        )

        with self.assertRaisesRegex(TelegramBadRequest, "message to react"):
            self.deliver(job, bot)

        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 1)
        self.assertIn("message to react not found", job.delivery_error)
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertFalse(Schedule.objects.filter(schedule_type=Schedule.ONCE).exists())

    def test_rejected_application_reaction_removal_is_a_terminal_failure(self):
        removal = SetMessageReaction(chat_id=123, message_id=456, reaction=[])
        job = self.processed_job([removal])
        # The application owns the source reaction; no cleanup is appended.
        self.assertEqual(len(job.raw_output), 1)
        bot = RecordingBot(
            fail_on=1,
            error=TelegramBadRequest(removal, "message to react not found"),
        )

        with self.assertRaisesRegex(TelegramBadRequest, "message to react"):
            self.deliver(job, bot)

        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 0)
        self.assertIn("message to react not found", job.delivery_error)
        self.assertIsNotNone(job.delivery_finished_at)

    def test_rejected_cleanup_stops_before_the_error_message(self):
        job = self.failed_job()
        bot = RecordingBot(
            fail_on=1,
            error=TelegramBadRequest(
                SetMessageReaction(chat_id=123, message_id=456),
                "message to react not found",
            ),
        )

        with self.assertRaisesRegex(TelegramBadRequest, "message to react"):
            self.deliver(job, bot)

        self.assertEqual(len(bot.methods), 1)
        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 0)
        self.assertIsNotNone(job.delivery_finished_at)

    @override_settings(
        TELEGRAM_DELIVERY_RETRY_BASE_SECONDS=1,
        TELEGRAM_DELIVERY_RETRY_JITTER=0,
    )
    def test_error_delivery_retries_each_operation_on_its_own(self):
        job = self.failed_job()

        # The reaction removal fails twice temporarily, then succeeds. Each
        # failure uses the removal's own budget: 1s, then 2s.
        for attempt, expected_delay in ((1, 1.0), (2, 2.0)):
            before = timezone.now()
            self.deliver(job, RecordingBot(fail_on=1))
            job.refresh_from_db()
            self.assertEqual(job.delivery_cursor, 0)
            self.assertEqual(job.delivery_attempt_count, attempt)
            schedule = Schedule.objects.filter(schedule_type=Schedule.ONCE).latest("id")
            self.assertEqual(schedule.next_run, job.delivery_next_retry_at)
            self.assertAlmostEqual(
                (schedule.next_run - before).total_seconds(),
                expected_delay,
                delta=0.5,
            )
            Job.objects.filter(pk=job.pk).update(
                delivery_next_retry_at=timezone.now() - timedelta(seconds=1)
            )

        # The removal succeeds, so the cursor moves past it, and the error
        # message fails transiently in the same attempt. Its counter starts
        # from zero and therefore gets the base delay, not the removal's
        # already-spent budget.
        before = timezone.now()
        failing = RecordingBot(fail_on=2)
        self.deliver(job, failing)
        self.assertEqual(len(failing.methods), 2)
        self.assertIsInstance(failing.methods[0], SetMessageReaction)
        self.assertIsInstance(failing.methods[1], SendMessage)
        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 1)
        self.assertEqual(job.delivery_attempt_count, 1)
        schedule = Schedule.objects.filter(schedule_type=Schedule.ONCE).latest("id")
        self.assertAlmostEqual(
            (schedule.next_run - before).total_seconds(),
            1.0,
            delta=0.5,
        )

        Job.objects.filter(pk=job.pk).update(
            delivery_next_retry_at=timezone.now() - timedelta(seconds=1)
        )

        # The retry sends only the error message: the confirmed removal is not
        # repeated.
        retry = RecordingBot()
        self.deliver(job, retry)
        self.assertEqual(len(retry.methods), 1)
        self.assertIsInstance(retry.methods[0], SendMessage)
        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 2)
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertIsNone(job.delivery_error)


class AckWorkerIntegrationTests(AckTestCase):
    def test_ack_chain_then_processing_uses_the_stored_state(self):
        seen: list[int] = []
        job = self.job(ack=False, raw_input=[])

        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                seen.append(bot_id)
                return [], None

        with patch(
            "django_telegram_q2.telegram.tasks.run_bot",
            side_effect=fake_run_bot(RecordingBot()),
        ):
            telegram_ack(job.pk)
        _Sub().run(job_pk=job.pk)

        self.assertEqual(seen, [self.bot.pk])
        job.refresh_from_db()
        self.assertIsNotNone(job.processing_finished_at)
        # The service reaction stays until delivery completes.
        self.assertEqual(len(job.raw_output), 1)
        self.assertEqual(job.raw_output[0]["method"], "setMessageReaction")

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_failed_ack_attempt_does_not_block_processing(self, run_bot):
        run_bot.side_effect = TelegramServerError(
            SetMessageReaction(chat_id=123, message_id=456),
            "api down",
        )
        seen: list[int] = []
        job = self.job(ack=False, raw_input=[])

        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                seen.append(bot_id)
                return [], None

        telegram_ack(job.pk)
        _Sub().run(job_pk=job.pk)

        self.assertEqual(seen, [self.bot.pk])
        job.refresh_from_db()
        self.assertIsNotNone(job.processing_finished_at)

    def test_processing_waits_until_the_poll_recovered_the_chain(self):
        seen: list[int] = []
        job = self.job(ack=False)

        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                seen.append(bot_id)
                return [], None

        _Sub().run(job_pk=job.pk)
        self.assertEqual(seen, [])

        with (
            patch("django_telegram_q2.telegram.worker.enqueue_ack_chain") as mock_chain,
            self.captureOnCommitCallbacks(execute=True),
        ):
            _Sub().run()

        mock_chain.assert_called_once_with(job.pk)

        with patch(
            "django_telegram_q2.telegram.tasks.run_bot",
            side_effect=fake_run_bot(RecordingBot()),
        ):
            telegram_ack(job.pk)
        _Sub().run(job_pk=job.pk)

        self.assertEqual(seen, [self.bot.pk])
