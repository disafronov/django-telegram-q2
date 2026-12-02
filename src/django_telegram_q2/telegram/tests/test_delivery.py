from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import patch

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods import SendMessage
from aiogram.types import Update
from aiogram.utils.serialization import deserialize_telegram_object
from asgiref.sync import async_to_sync
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase
from django.test.utils import override_settings
from django.utils import timezone
from django_q.models import Schedule

from .. import outputs
from ..models import Bot, Job, JobAttachment
from ..tasks import telegram_deliver

_TOKEN = "123456:ABC-DEF1234abcdef"


def method_payload(method) -> dict:
    """Serialize a TelegramMethod for storage in Job.raw_output."""
    return deserialize_telegram_object(method).data


class FakeBot:
    """Minimal Bot replacement that records methods and can fail."""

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
            telegram_bot_id=111,
            telegram_usernames=["DeliveryBot"],
        )

    def _job(self, methods: list | None = None, **overrides) -> Job:
        values = {
            "bot": self.bot,
            "chat_id": 123,
            "user_id": 1,
            "message_id": 456,
            "raw_input": [],
            "raw_output": (
                [method_payload(method) for method in methods]
                if methods is not None
                else []
            ),
            "ack_cleanup_finished_at": self.now,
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
        fake_bot = FakeBot(
            fail_on=2,
            error=TelegramBadRequest(second, "bad request"),
        )
        run_bot.side_effect = fake_run_bot(fake_bot)

        with self.assertRaisesRegex(TelegramBadRequest, "bad request"):
            telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 1)
        self.assertIn("bad request", job.delivery_error)
        # The first operation succeeded and reset the counter; the terminal
        # failure of the second operation is its first failed attempt.
        self.assertEqual(job.delivery_attempt_count, 1)
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertFalse(Schedule.objects.filter(schedule_type=Schedule.ONCE).exists())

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
        self.assertEqual(job.delivery_attempt_count, 1)
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertFalse(Schedule.objects.filter(schedule_type=Schedule.ONCE).exists())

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
            user_id=1,
            bot=self.bot,
            chat_id=123,
            raw_input=[],
            processing_started_at=self.now,
        )

        telegram_deliver(job_pk=job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertIsNone(job.delivery_started_at)
        self.assertIsNone(job.delivery_finished_at)
        self.assertIsNone(job.delivery_error)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_poll_skips_jobs_of_an_unconfirmed_bot(self, run_bot):
        blocked_bot = Bot.objects.create(
            name="blocked-bot",
            telegram_api_token=_TOKEN,
            telegram_bot_id=111,
            telegram_usernames=[],
        )
        blocked = self._job(
            [SendMessage(chat_id=123, text="blocked")],
            bot=blocked_bot,
        )
        allowed = self._job([SendMessage(chat_id=123, text="allowed")])
        fake_bot = FakeBot()
        run_bot.side_effect = fake_run_bot(fake_bot)

        telegram_deliver()

        self.assertEqual(len(fake_bot.methods), 1)
        allowed.refresh_from_db()
        self.assertIsNotNone(allowed.delivery_finished_at)
        blocked.refresh_from_db()
        self.assertIsNone(blocked.delivery_started_at)
        self.assertIsNone(blocked.delivery_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_direct_delivery_skips_a_bot_without_confirmed_credentials(self, run_bot):
        job = self._job([SendMessage(chat_id=123, text="blocked")])
        cases = [(None, ["DeliveryBot"]), (111, [])]
        for telegram_bot_id, usernames in cases:
            with self.subTest(telegram_bot_id=telegram_bot_id, usernames=usernames):
                Bot.objects.filter(pk=self.bot.pk).update(
                    telegram_bot_id=telegram_bot_id,
                    telegram_usernames=usernames,
                )

                telegram_deliver(job_pk=job.pk)

                job.refresh_from_db()
                self.assertIsNone(job.delivery_started_at)
                self.assertIsNone(job.delivery_finished_at)
        run_bot.assert_not_called()

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_direct_delivery_resumes_after_the_identity_is_confirmed(self, run_bot):
        job = self._job([SendMessage(chat_id=123, text="welcome")])
        Bot.objects.filter(pk=self.bot.pk).update(
            telegram_bot_id=None,
            telegram_usernames=["DeliveryBot"],
        )

        telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertIsNone(job.delivery_started_at)

        Bot.objects.filter(pk=self.bot.pk).update(telegram_bot_id=111)
        fake_bot = FakeBot()
        run_bot.side_effect = fake_run_bot(fake_bot)

        telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertEqual(len(fake_bot.methods), 1)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_poll_skips_jobs_of_a_bot_without_an_identity(self, run_bot):
        unbound_bot = Bot.objects.create(
            name="unbound-bot",
            telegram_api_token=_TOKEN,
            telegram_usernames=["UnboundBot"],
        )
        blocked = self._job(
            [SendMessage(chat_id=123, text="blocked")],
            bot=unbound_bot,
        )
        allowed = self._job([SendMessage(chat_id=123, text="allowed")])
        fake_bot = FakeBot()
        run_bot.side_effect = fake_run_bot(fake_bot)

        telegram_deliver()

        self.assertEqual(len(fake_bot.methods), 1)
        allowed.refresh_from_db()
        self.assertIsNotNone(allowed.delivery_finished_at)
        blocked.refresh_from_db()
        self.assertIsNone(blocked.delivery_started_at)
        self.assertIsNone(blocked.delivery_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_poll_resumes_after_the_identity_is_confirmed(self, run_bot):
        unbound_bot = Bot.objects.create(
            name="unbound-bot",
            telegram_api_token=_TOKEN,
            telegram_usernames=["UnboundBot"],
        )
        job = self._job([SendMessage(chat_id=123, text="welcome")], bot=unbound_bot)

        telegram_deliver()

        job.refresh_from_db()
        self.assertIsNone(job.delivery_finished_at)

        Bot.objects.filter(pk=unbound_bot.pk).update(telegram_bot_id=111)
        fake_bot = FakeBot()
        run_bot.side_effect = fake_run_bot(fake_bot)

        telegram_deliver()

        job.refresh_from_db()
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertEqual(len(fake_bot.methods), 1)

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
        job = self._job(message_id=None)
        outputs.store_error(job, "Something went wrong")
        fake_bot = FakeBot()
        run_bot.side_effect = fake_run_bot(fake_bot)

        telegram_deliver(job_pk=job.pk)

        [method] = fake_bot.methods
        self.assertIsInstance(method, SendMessage)
        self.assertEqual(method.chat_id, 123)
        self.assertEqual(method.text, "Something went wrong")
        self.assertIsNone(method.reply_to_message_id)
        self.assertFalse(method.allow_sending_without_reply)
        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 1)
        self.assertIsNotNone(job.delivery_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_deliver_raises_when_send_fails(self, run_bot):
        job = self._job()
        outputs.store_error(job, "Something went wrong")
        run_bot.side_effect = fake_run_bot(
            FakeBot(
                fail_on=1,
                error=TelegramBadRequest(
                    SendMessage(chat_id=1, text="x"), "bad request"
                ),
            )
        )

        with self.assertRaisesRegex(TelegramBadRequest, "bad request"):
            telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertIn("bad request", job.delivery_error)
        self.assertEqual(job.delivery_attempt_count, 1)
        self.assertEqual(job.delivery_cursor, 0)
        self.assertIsNotNone(job.delivery_finished_at)

    # --- automatic retries for temporary failures -------------------------

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_transient_failure_schedules_retry(self, run_bot):
        method = SendMessage(chat_id=123, text="first")
        job = self._job([method])
        run_bot.side_effect = fake_run_bot(FakeBot(fail_on=1))

        telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 0)
        self.assertEqual(job.delivery_attempt_count, 1)
        self.assertIn("api down", job.delivery_error)
        self.assertIsNone(job.delivery_started_at)
        self.assertIsNone(job.delivery_finished_at)
        self.assertIsNotNone(job.delivery_next_retry_at)

        schedule = Schedule.objects.get(schedule_type=Schedule.ONCE)
        self.assertEqual(
            schedule.func,
            "django_telegram_q2.telegram.tasks.telegram_deliver",
        )
        self.assertEqual(schedule.args, str(job.pk))
        self.assertEqual(schedule.repeats, -1)
        self.assertEqual(schedule.next_run, job.delivery_next_retry_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_transient_failure_keeps_confirmed_cursor(self, run_bot):
        first = SendMessage(chat_id=123, text="first")
        second = SendMessage(chat_id=123, text="second")
        job = self._job([first, second])
        run_bot.side_effect = fake_run_bot(FakeBot(fail_on=2))

        telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 1)
        self.assertEqual(job.delivery_attempt_count, 1)
        self.assertIsNone(job.delivery_finished_at)

    @override_settings(
        TELEGRAM_DELIVERY_RETRY_BASE_SECONDS=1,
        TELEGRAM_DELIVERY_RETRY_JITTER=0,
    )
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_retry_after_is_used_as_the_minimum_delay(self, run_bot):
        method = SendMessage(chat_id=123, text="first")
        job = self._job([method])
        error = TelegramRetryAfter(method, "flood", retry_after=900)
        run_bot.side_effect = fake_run_bot(FakeBot(fail_on=1, error=error))

        before = timezone.now()
        telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertGreaterEqual(
            job.delivery_next_retry_at,
            before + timedelta(seconds=900),
        )

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_exhausted_retry_budget_is_terminal(self, run_bot):
        method = SendMessage(chat_id=123, text="first")
        job = self._job([method], delivery_attempt_count=5)
        run_bot.side_effect = fake_run_bot(FakeBot(fail_on=1))

        with self.assertRaisesRegex(TelegramServerError, "api down"):
            telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        # The failed attempt that exhausts the budget is counted too.
        self.assertEqual(job.delivery_attempt_count, 6)
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertIsNone(job.delivery_next_retry_at)
        self.assertFalse(Schedule.objects.filter(schedule_type=Schedule.ONCE).exists())

    @override_settings(TELEGRAM_DELIVERY_MAX_RETRIES=0)
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_zero_max_retries_makes_temporary_failures_terminal(self, run_bot):
        method = SendMessage(chat_id=123, text="first")
        job = self._job([method])
        run_bot.side_effect = fake_run_bot(FakeBot(fail_on=1))

        with self.assertRaisesRegex(TelegramServerError, "api down"):
            telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertEqual(job.delivery_attempt_count, 1)
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertIsNone(job.delivery_next_retry_at)
        self.assertFalse(Schedule.objects.filter(schedule_type=Schedule.ONCE).exists())

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_delivery_waits_for_scheduled_retry_time(self, run_bot):
        job = self._job(
            [SendMessage(chat_id=123, text="first")],
            delivery_attempt_count=1,
            delivery_error="temporary",
            delivery_next_retry_at=timezone.now() + timedelta(minutes=5),
        )

        telegram_deliver(job_pk=job.pk)

        run_bot.assert_not_called()
        job.refresh_from_db()
        self.assertIsNone(job.delivery_started_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_poll_delivers_when_retry_time_has_passed(self, run_bot):
        first = SendMessage(chat_id=123, text="first")
        second = SendMessage(chat_id=123, text="second")
        job = self._job(
            [first, second],
            delivery_cursor=1,
            delivery_attempt_count=2,
            delivery_error="temporary",
            delivery_next_retry_at=timezone.now() - timedelta(seconds=1),
        )
        fake_bot = FakeBot()
        run_bot.side_effect = fake_run_bot(fake_bot)

        telegram_deliver()

        self.assertEqual(fake_bot.methods, [second])
        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 2)
        self.assertEqual(job.delivery_attempt_count, 0)
        self.assertIsNone(job.delivery_next_retry_at)
        self.assertIsNone(job.delivery_error)
        self.assertIsNotNone(job.delivery_finished_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_successful_operation_resets_retry_state(self, run_bot):
        first = SendMessage(chat_id=123, text="first")
        second = SendMessage(chat_id=123, text="second")
        job = self._job(
            [first, second],
            delivery_cursor=1,
            delivery_attempt_count=3,
            delivery_error="temporary",
            delivery_next_retry_at=timezone.now() - timedelta(seconds=1),
        )
        run_bot.side_effect = fake_run_bot(FakeBot())

        telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 2)
        self.assertEqual(job.delivery_attempt_count, 0)
        self.assertIsNone(job.delivery_next_retry_at)
        self.assertIsNone(job.delivery_error)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_retry_counter_is_per_operation(self, run_bot):
        first = SendMessage(chat_id=123, text="first")
        second = SendMessage(chat_id=123, text="second")
        job = self._job([first, second])
        run_bot.side_effect = fake_run_bot(FakeBot(fail_on=2))

        telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        # The first operation succeeded and reset the counter; the failure of
        # the second operation is the first failed attempt for that operation.
        self.assertEqual(job.delivery_cursor, 1)
        self.assertEqual(job.delivery_attempt_count, 1)

    @override_settings(
        TELEGRAM_DELIVERY_MAX_RETRIES=5,
        TELEGRAM_DELIVERY_RETRY_BASE_SECONDS=30,
        TELEGRAM_DELIVERY_RETRY_JITTER=0,
    )
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_next_operation_gets_a_fresh_retry_budget(self, run_bot):
        """A spent budget must not leak from one operation to the next.

        The Job instance is fetched before delivery starts, while the counter
        is reset in the database after each confirmed operation. The failure of
        the second operation therefore has to start a new budget.
        """
        first = SendMessage(chat_id=123, text="first")
        second = SendMessage(chat_id=123, text="second")
        # Five failed attempts: the next delivery of the first operation is
        # its last allowed attempt under MAX_RETRIES = 5.
        job = self._job([first, second], delivery_attempt_count=5)
        run_bot.side_effect = fake_run_bot(FakeBot(fail_on=2))

        before = timezone.now()
        telegram_deliver(job_pk=job.pk)
        after = timezone.now()

        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 1)
        self.assertEqual(job.delivery_attempt_count, 1)
        self.assertIsNone(job.delivery_finished_at)
        self.assertIsNotNone(job.delivery_error)
        # The first failed attempt of the second operation uses the initial
        # backoff delay, not the delay of an exhausted budget.
        self.assertGreaterEqual(
            job.delivery_next_retry_at,
            before + timedelta(seconds=30),
        )
        self.assertLessEqual(
            job.delivery_next_retry_at,
            after + timedelta(seconds=30),
        )

        schedule = Schedule.objects.get(schedule_type=Schedule.ONCE)
        self.assertEqual(schedule.next_run, job.delivery_next_retry_at)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_permanent_failure_after_retries_increments_the_counter(self, run_bot):
        method = SendMessage(chat_id=123, text="first")
        job = self._job([method], delivery_attempt_count=2)
        run_bot.side_effect = fake_run_bot(
            FakeBot(fail_on=1, error=TelegramBadRequest(method, "bad request"))
        )

        with self.assertRaisesRegex(TelegramBadRequest, "bad request"):
            telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertEqual(job.delivery_attempt_count, 3)
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertFalse(Schedule.objects.filter(schedule_type=Schedule.ONCE).exists())

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_transient_error_message_delivery_is_retried(self, run_bot):
        job = self._job()
        outputs.store_error(job, "Something went wrong")
        run_bot.side_effect = fake_run_bot(FakeBot(fail_on=1))

        telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertEqual(job.delivery_attempt_count, 1)
        self.assertEqual(job.delivery_cursor, 0)
        self.assertIsNotNone(job.delivery_next_retry_at)
        self.assertIsNone(job.delivery_finished_at)
        self.assertEqual(
            Schedule.objects.filter(schedule_type=Schedule.ONCE).count(),
            1,
        )

    @override_settings(Q2_DELIVERY_STALE_JOB_SECONDS=60)
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_stale_claim_with_previous_error_is_recovered(self, run_bot):
        stale_started_at = self.now - timedelta(seconds=61)
        job = self._job(
            [SendMessage(chat_id=123, text="output")],
            delivery_started_at=stale_started_at,
            delivery_attempt_count=1,
            delivery_error="temporary",
        )
        run_bot.side_effect = fake_run_bot(FakeBot())

        telegram_deliver()

        job.refresh_from_db()
        self.assertGreater(job.delivery_started_at, stale_started_at)
        self.assertEqual(job.delivery_cursor, 1)
        self.assertIsNotNone(job.delivery_finished_at)

    @override_settings(TELEGRAM_DELIVERY_MAX_RETRIES=-1)
    def test_invalid_retry_settings_fail_before_claiming(self):
        job = self._job([SendMessage(chat_id=123, text="first")])

        with self.assertRaises(ImproperlyConfigured):
            telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertIsNone(job.delivery_started_at)
        self.assertIsNone(job.delivery_finished_at)

    def test_accept_message_stores_native_update(self):
        from ..intake import accept_telegram_message

        update = Update.model_validate(
            {
                "update_id": 100,
                "message": {
                    "message_id": 456,
                    "date": 1700000000,
                    "chat": {"id": 999, "type": "private"},
                    "from": {"id": 7, "is_bot": False, "first_name": "Alice"},
                    "text": "stored",
                },
            }
        )

        buffer = accept_telegram_message(self.bot, update.message, update)

        self.assertEqual(buffer.message_id, 456)
        self.assertEqual(
            [Update.model_validate(item) for item in buffer.updates],
            [update],
        )
