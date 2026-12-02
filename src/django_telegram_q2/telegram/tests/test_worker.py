"""Tests for the abstract Worker base class."""

from aiogram.types import Update
from aiogram.utils.serialization import deserialize_telegram_object_to_python
from django.test import SimpleTestCase, TestCase
from pydantic import ValidationError

from ..models import Bot, Job
from ..worker import Worker


def make_update(
    update_id: int,
    *,
    text: str = "hello",
    message_id: int = 7,
    chat_id: int = 123,
    date: int = 1700000000,
) -> Update:
    """Build an aiogram Update containing a single text message."""
    return Update.model_validate(
        {
            "update_id": update_id,
            "message": {
                "message_id": message_id,
                "date": date,
                "chat": {"id": chat_id, "type": "private"},
                "text": text,
            },
        }
    )


def update_payload(update: Update) -> dict:
    """Serialize an update the same way the intake layer stores it."""
    return deserialize_telegram_object_to_python(
        update,
        include_api_method_name=False,
    )


class WorkerPollSelectRelatedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(name="test-bot", telegram_api_token="tok")

    def test_poll_select_related_is_applied(self):
        Job.objects.create(
            bot=self.bot,
            reply_target="1",
            raw_input=[update_payload(make_update(1, text="hi"))],
        )

        class Sub(Worker):
            poll_filters = {"bot__name": self.bot.name}
            poll_select_related = ("bot",)

            def process(
                self, *, bot_id: int, updates: list[Update]
            ) -> tuple[str | None, str | None]:
                return "ok", None

        Sub().run()

        self.assertTrue(
            Job.objects.filter(processing_finished_at__isnull=False).exists()
        )

    def test_poll_without_filters_selects_any_ready_job(self):
        Job.objects.create(
            bot=self.bot,
            reply_target="1",
            raw_input=[update_payload(make_update(1, text="hi"))],
        )

        class Sub(Worker):
            poll_select_related = ("bot",)

            def process(
                self, *, bot_id: int, updates: list[Update]
            ) -> tuple[str | None, str | None]:
                return "ok", None

        Sub().run()

        self.assertTrue(
            Job.objects.filter(processing_finished_at__isnull=False).exists()
        )


class WorkerInitSubclassTests(SimpleTestCase):
    def test_allows_multiple_worker_subclasses(self):
        class _First(Worker):
            def process(
                self, *, bot_id: int, updates: list[Update]
            ) -> tuple[str | None, str | None]:
                return "first", None

        class _Second(Worker):
            def process(
                self, *, bot_id: int, updates: list[Update]
            ) -> tuple[str | None, str | None]:
                return "second", None

        self.assertEqual(_First().process(bot_id=1, updates=[]), ("first", None))
        self.assertEqual(_Second().process(bot_id=1, updates=[]), ("second", None))


class WorkerExtendedTests(TestCase):
    """Extended coverage for pk mode, error handling, and edge cases."""

    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(name="ext-test-bot", telegram_api_token="tok")

    def _job(self, updates: list[dict] | None = None) -> Job:
        return Job.objects.create(
            bot=self.bot,
            reply_target="1",
            raw_input=(
                updates if updates is not None else [update_payload(make_update(1))]
            ),
        )

    def test_run_returns_when_no_job_exists(self):
        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                return "ok", None

        _Sub().run()

    def test_run_by_pk_processes_job(self):
        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                return "result", None

        job = self._job()
        _Sub().run(job_pk=job.pk)
        job.refresh_from_db()
        self.assertEqual(job.raw_output, "result")

    def test_run_by_pk_missing_job_returns(self):
        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                return "ok", None

        _Sub().run(job_pk=99999)
        self.assertFalse(Job.objects.exists())

    def test_run_by_pk_skips_already_processed_job(self):
        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                return "overwritten", None

        job = self._job()
        Job.objects.filter(pk=job.pk).update(
            raw_output="existing",
            processing_started_at="2024-01-01 00:00:00+00",
            processing_finished_at="2024-01-01 00:00:00+00",
        )
        _Sub().run(job_pk=job.pk)
        job.refresh_from_db()
        self.assertEqual(job.raw_output, "existing")

    def test_run_by_pk_skips_job_already_claimed_for_processing(self):
        processed = False

        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                nonlocal processed
                processed = True
                return "overwritten", None

        job = self._job()
        Job.objects.filter(pk=job.pk).update(
            processing_started_at="2024-01-01 00:00:00+00",
        )

        _Sub().run(job_pk=job.pk)

        job.refresh_from_db()
        self.assertFalse(processed)
        self.assertIsNone(job.processing_finished_at)
        self.assertIsNone(job.raw_output)

    def test_save_result_with_error(self):
        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                return None, "handled error"

        job = self._job()
        _Sub().run(job_pk=job.pk)
        job.refresh_from_db()
        self.assertEqual(job.processing_error, "handled error")
        self.assertIsNotNone(job.processing_finished_at)

    def test_run_raises_and_saves_error_when_process_fails(self):
        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                raise RuntimeError("boom")

        job = self._job()
        with self.assertRaises(RuntimeError):
            _Sub().run(job_pk=job.pk)
        job.refresh_from_db()
        self.assertIsNotNone(job.processing_error)
        self.assertIsNotNone(job.processing_finished_at)

    def test_poll_without_select_related(self):
        class _Sub(Worker):
            poll_filters = {"bot__name": self.bot.name}

            def process(self, *, bot_id, updates):
                return "ok", None

        self._job()
        _Sub().run()
        self.assertTrue(
            Job.objects.filter(processing_finished_at__isnull=False).exists()
        )


class WorkerInputContractTests(TestCase):
    """Verify the native aiogram update contract passed to ``process``."""

    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(name="contract-bot", telegram_api_token="tok")

    def test_restores_updates_in_order_and_passes_bot_id(self):
        updates = [
            make_update(10, text="first", message_id=1),
            make_update(11, text="second", message_id=2),
        ]
        job = Job.objects.create(
            bot=self.bot,
            reply_target="123",
            raw_input=[update_payload(update) for update in updates],
        )
        seen: list[tuple[int, list[int], list[str]]] = []

        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                seen.append(
                    (
                        bot_id,
                        [update.update_id for update in updates],
                        [update.message.text for update in updates],
                    )
                )
                return "ok", None

        _Sub().run(job_pk=job.pk)

        self.assertEqual(seen, [(self.bot.pk, [10, 11], ["first", "second"])])

    def test_deserialization_error_is_recorded_and_reraised(self):
        job = Job.objects.create(
            bot=self.bot,
            reply_target="123",
            raw_input=[{"update_id": 10, "message": {}}],
        )
        called = False

        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                nonlocal called
                called = True
                return "ok", None

        with self.assertRaises(ValidationError) as raised:
            _Sub().run(job_pk=job.pk)

        job.refresh_from_db()
        self.assertFalse(called)
        self.assertIsNone(job.raw_output)
        self.assertIsNotNone(job.processing_started_at)
        self.assertIsNotNone(job.processing_finished_at)
        self.assertIsNotNone(job.processing_error)
        self.assertIn(str(raised.exception), job.processing_error)
