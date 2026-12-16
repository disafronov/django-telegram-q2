from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.test import TestCase
from django.utils import timezone

from ..models import Bot, Job


class JobSelectionPredicatesTests(TestCase):
    """Test that job selection queries correctly identify pending jobs."""

    @classmethod
    def setUpTestData(cls):
        now = datetime.now(dt_timezone.utc)
        bot = Bot.objects.create(
            name="b",
            telegram_api_token="tok",
        )

        cls.pending = Job.objects.create(
            user_id=1,
            bot=bot,
            chat_id=1,
            raw_input=[],
            ack_finished_at=now,
        )

        cls.in_progress = Job.objects.create(
            user_id=1,
            bot=bot,
            chat_id=2,
            raw_input=[],
            processing_started_at=now,
        )

        cls.completed = Job.objects.create(
            user_id=1,
            bot=bot,
            chat_id=3,
            raw_input=[],
            raw_output=[],
            ack_finished_at=now,
            ack_cleanup_finished_at=now,
            processing_started_at=now,
            processing_finished_at=now,
        )

        cls.failed = Job.objects.create(
            user_id=1,
            bot=bot,
            chat_id=4,
            raw_input=[],
            raw_output=[],
            ack_finished_at=now,
            ack_cleanup_finished_at=now,
            processing_started_at=now,
            processing_finished_at=now,
            processing_error="something went wrong",
        )

    def test_pending_job_selected(self):
        qs = Job.objects.ready_for_processing()
        self.assertIn(self.pending, qs)
        self.assertNotIn(self.in_progress, qs)
        self.assertNotIn(self.completed, qs)
        self.assertNotIn(self.failed, qs)

    def test_deliverable_job_selected(self):
        qs = Job.objects.ready_for_delivery()
        self.assertIn(self.completed, qs)
        self.assertIn(self.failed, qs)
        self.assertNotIn(self.pending, qs)
        self.assertNotIn(self.in_progress, qs)

    def test_uncleaned_job_is_not_deliverable(self):
        now = timezone.now()
        uncleaned = Job.objects.create(
            user_id=1,
            bot=self.completed.bot,
            chat_id=5,
            raw_input=[],
            raw_output=[],
            ack_finished_at=now,
            processing_started_at=now,
            processing_finished_at=now,
        )

        self.assertNotIn(uncleaned, Job.objects.ready_for_delivery())


class DerivedJobStatesTests(TestCase):
    """Test that job state is correctly derived from timestamps and error."""

    @classmethod
    def setUpTestData(cls):
        now = datetime.now(dt_timezone.utc)
        bot = Bot.objects.create(
            name="b",
            telegram_api_token="tok",
        )

        cls.pending = Job.objects.create(
            user_id=1,
            bot=bot,
            chat_id=1,
            raw_input=[],
            ack_finished_at=now,
        )
        cls.processing = Job.objects.create(
            user_id=1,
            bot=bot,
            chat_id=2,
            raw_input=[],
            processing_started_at=now,
        )
        cls.done = Job.objects.create(
            user_id=1,
            bot=bot,
            chat_id=3,
            raw_input=[],
            processing_started_at=now,
            processing_finished_at=now,
            raw_output=[],
        )
        cls.failed = Job.objects.create(
            user_id=1,
            bot=bot,
            chat_id=4,
            raw_input=[],
            raw_output=[],
            processing_started_at=now,
            processing_finished_at=now,
            processing_error="fail",
        )

    def assert_state(self, job, pending, processing, completed, failed):
        self.assertEqual(
            job.processing_started_at is None
            and job.processing_finished_at is None
            and job.processing_error is None,
            pending,
        )
        self.assertEqual(
            job.processing_started_at is not None
            and job.processing_finished_at is None
            and job.processing_error is None,
            processing,
        )
        self.assertEqual(
            job.processing_finished_at is not None
            and job.raw_output is not None
            and job.processing_error is None,
            completed,
        )
        self.assertEqual(
            job.processing_error is not None,
            failed,
        )

    def test_pending_state(self):
        self.assert_state(self.pending, True, False, False, False)

    def test_processing_state(self):
        self.assert_state(self.processing, False, True, False, False)

    def test_completed_state(self):
        self.assert_state(self.done, False, False, True, False)

    def test_failed_state(self):
        self.assert_state(self.failed, False, False, False, True)


class DeliveryRetryReadinessTests(TestCase):
    """Scheduled retries gate every delivery selection path."""

    @classmethod
    def setUpTestData(cls):
        cls.now = datetime.now(dt_timezone.utc)
        cls.bot = Bot.objects.create(
            name="retry-bot",
            telegram_api_token="tok",
        )

    def job(self, **overrides) -> Job:
        values = {
            "bot": self.bot,
            "chat_id": 1,
            "user_id": 1,
            "raw_input": [],
            "raw_output": [],
            "ack_finished_at": self.now,
            "ack_cleanup_finished_at": self.now,
            "processing_started_at": self.now,
            "processing_finished_at": self.now,
        }
        values.update(overrides)
        return Job.objects.create(**values)

    def test_job_without_retry_time_is_ready(self):
        job = self.job()

        self.assertIn(job, Job.objects.ready_for_delivery(at=self.now))

    def test_job_with_past_retry_time_is_ready(self):
        job = self.job(
            delivery_next_retry_at=self.now - timedelta(seconds=1),
            delivery_error="temporary",
        )

        self.assertIn(job, Job.objects.ready_for_delivery(at=self.now))

    def test_job_with_future_retry_time_is_not_ready(self):
        job = self.job(
            delivery_next_retry_at=self.now + timedelta(seconds=30),
            delivery_error="temporary",
        )

        self.assertNotIn(job, Job.objects.ready_for_delivery(at=self.now))

    def test_error_delivery_respects_retry_time(self):
        job = self.job(
            processing_error="handler failed",
            delivery_next_retry_at=self.now + timedelta(seconds=30),
        )

        self.assertNotIn(job, Job.objects.ready_for_delivery(at=self.now))

    def test_stale_delivery_includes_claim_with_previous_error(self):
        job = self.job(
            delivery_started_at=self.now - timedelta(minutes=10),
            delivery_error="previous transient failure",
        )

        stale = Job.objects.stale_delivery(self.now - timedelta(minutes=5))

        self.assertIn(job, stale)

    def test_stale_delivery_excludes_finished_delivery(self):
        job = self.job(
            delivery_started_at=self.now - timedelta(minutes=10),
            delivery_finished_at=self.now,
            delivery_error="previous transient failure",
        )

        stale = Job.objects.stale_delivery(self.now - timedelta(minutes=5))

        self.assertNotIn(job, stale)
