"""Tests for the abstract Worker base class."""

from unittest.mock import patch

from aiogram.methods import SendDocument, SendMessage
from aiogram.types import FSInputFile, Update
from aiogram.utils.serialization import (
    deserialize_telegram_object,
    deserialize_telegram_object_to_python,
)
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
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
                "from": {"id": 7, "is_bot": False, "first_name": "Alice"},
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


def method_payload(method) -> dict:
    """Serialize a TelegramMethod the same way the worker stores it."""
    return deserialize_telegram_object(method).data


class WorkerPollSelectRelatedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(name="test-bot", telegram_api_token="tok")

    def test_poll_select_related_is_applied(self):
        Job.objects.create(
            user_id=1,
            ack_finished_at=timezone.now(),
            bot=self.bot,
            chat_id=1,
            raw_input=[update_payload(make_update(1, text="hi"))],
        )

        class Sub(Worker):
            poll_filters = {"bot__name": self.bot.name}
            poll_select_related = ("bot",)

            def process(
                self, *, bot_id: int, updates: list[Update]
            ) -> tuple[list | None, str | None]:
                return [], None

        Sub().run()

        self.assertTrue(
            Job.objects.filter(processing_finished_at__isnull=False).exists()
        )

    def test_poll_without_filters_selects_any_ready_job(self):
        Job.objects.create(
            user_id=1,
            ack_finished_at=timezone.now(),
            bot=self.bot,
            chat_id=1,
            raw_input=[update_payload(make_update(1, text="hi"))],
        )

        class Sub(Worker):
            poll_select_related = ("bot",)

            def process(
                self, *, bot_id: int, updates: list[Update]
            ) -> tuple[list | None, str | None]:
                return [], None

        Sub().run()

        self.assertTrue(
            Job.objects.filter(processing_finished_at__isnull=False).exists()
        )


class WorkerInitSubclassTests(SimpleTestCase):
    def test_allows_multiple_worker_subclasses(self):
        class _First(Worker):
            def process(
                self, *, bot_id: int, updates: list[Update]
            ) -> tuple[list | None, str | None]:
                return [], None

        class _Second(Worker):
            def process(
                self, *, bot_id: int, updates: list[Update]
            ) -> tuple[list | None, str | None]:
                return [], None

        self.assertEqual(_First().process(bot_id=1, updates=[]), ([], None))
        self.assertEqual(_Second().process(bot_id=1, updates=[]), ([], None))


class WorkerExtendedTests(TestCase):
    """Extended coverage for pk mode, error handling, and edge cases."""

    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(name="ext-test-bot", telegram_api_token="tok")

    def _job(self, updates: list[dict] | None = None) -> Job:
        return Job.objects.create(
            user_id=1,
            ack_finished_at=timezone.now(),
            bot=self.bot,
            chat_id=1,
            raw_input=(
                updates if updates is not None else [update_payload(make_update(1))]
            ),
        )

    def test_run_returns_when_no_job_exists(self):
        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                return [], None

        _Sub().run()

    def test_run_by_pk_processes_job(self):
        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                return [SendMessage(chat_id=1, text="result")], None

        job = self._job()
        _Sub().run(job_pk=job.pk)
        job.refresh_from_db()
        self.assertEqual(job.raw_output[0]["method"], "sendMessage")
        self.assertEqual(job.raw_output[0]["text"], "result")

    def test_run_by_pk_missing_job_returns(self):
        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                return [], None

        _Sub().run(job_pk=99999)
        self.assertFalse(Job.objects.exists())

    def test_run_by_pk_skips_already_processed_job(self):
        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                return [SendMessage(chat_id=1, text="overwritten")], None

        job = self._job()
        existing = [method_payload(SendMessage(chat_id=1, text="existing"))]
        Job.objects.filter(pk=job.pk).update(
            raw_output=existing,
            processing_started_at="2024-01-01 00:00:00+00",
            processing_finished_at="2024-01-01 00:00:00+00",
        )
        _Sub().run(job_pk=job.pk)
        job.refresh_from_db()
        self.assertEqual(job.raw_output, existing)

    def test_run_by_pk_skips_job_already_claimed_for_processing(self):
        processed = False

        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                nonlocal processed
                processed = True
                return [SendMessage(chat_id=1, text="overwritten")], None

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
                return [], None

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
            user_id=1,
            ack_finished_at=timezone.now(),
            bot=self.bot,
            chat_id=123,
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
                return [], None

        _Sub().run(job_pk=job.pk)

        self.assertEqual(seen, [(self.bot.pk, [10, 11], ["first", "second"])])

    def test_deserialization_error_is_recorded_and_reraised(self):
        job = Job.objects.create(
            user_id=1,
            ack_finished_at=timezone.now(),
            bot=self.bot,
            chat_id=123,
            raw_input=[{"update_id": 10, "message": {}}],
        )
        called = False

        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                nonlocal called
                called = True
                return [], None

        with self.assertRaises(ValidationError) as raised:
            _Sub().run(job_pk=job.pk)

        job.refresh_from_db()
        self.assertFalse(called)
        self.assertEqual(
            [payload["method"] for payload in job.raw_output],
            ["sendMessage"],
        )
        self.assertIn(str(raised.exception), job.raw_output[0]["text"])
        self.assertIsNotNone(job.processing_started_at)
        self.assertIsNotNone(job.processing_finished_at)
        self.assertIsNotNone(job.processing_error)
        self.assertIn(str(raised.exception), job.processing_error)


class WorkerResultPersistenceTests(TestCase):
    """Verify result serialization and failure handling in the worker."""

    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(name="persist-bot", telegram_api_token="tok")

    def _job(self) -> Job:
        return Job.objects.create(
            user_id=1,
            ack_finished_at=timezone.now(),
            bot=self.bot,
            chat_id=1,
            raw_input=[update_payload(make_update(1))],
        )

    def test_none_without_error_is_recorded_as_failure(self):
        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                return None, None

        job = self._job()
        with self.assertRaisesRegex(ValueError, "without an error"):
            _Sub().run(job_pk=job.pk)

        job.refresh_from_db()
        self.assertEqual(
            [payload["method"] for payload in job.raw_output],
            ["sendMessage"],
        )
        self.assertIn("without an error", job.raw_output[0]["text"])
        self.assertIn("without an error", job.processing_error)

    @patch(
        "django_telegram_q2.telegram.outputs.store_result",
        side_effect=RuntimeError("store failed"),
    )
    def test_store_failure_is_recorded_and_reraised(self, store_result):
        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                return [SendMessage(chat_id=1, text="x")], None

        job = self._job()
        with self.assertRaisesRegex(RuntimeError, "store failed"):
            _Sub().run(job_pk=job.pk)

        store_result.assert_called_once()
        job.refresh_from_db()
        self.assertEqual(
            [payload["method"] for payload in job.raw_output],
            ["sendMessage"],
        )
        self.assertIn("store failed", job.raw_output[0]["text"])
        self.assertIn("store failed", job.processing_error)
        self.assertIsNotNone(job.processing_finished_at)

    def test_unsupported_input_file_is_recorded_as_processing_error(self):
        import os
        import tempfile

        descriptor, path = tempfile.mkstemp()
        os.close(descriptor)
        self.addCleanup(os.unlink, path)

        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                return [SendDocument(chat_id=1, document=FSInputFile(path))], None

        job = self._job()
        with self.assertRaisesRegex(TypeError, "BufferedInputFile"):
            _Sub().run(job_pk=job.pk)

        job.refresh_from_db()
        self.assertIn("BufferedInputFile", job.processing_error)

    def test_handled_error_clears_previous_result_and_attachments(self):
        from django.utils import timezone

        from ..models import JobAttachment

        job = self._job()
        job.raw_output = [method_payload(SendMessage(chat_id=1, text="old"))]
        job.processing_started_at = timezone.now()
        job.processing_finished_at = timezone.now()
        job.delivery_cursor = 1
        job.save(
            update_fields=[
                "raw_output",
                "processing_started_at",
                "processing_finished_at",
                "delivery_cursor",
            ]
        )
        JobAttachment.objects.create(
            job=job,
            attach_id="old",
            filename="old.txt",
            content=b"old",
            file="",
        )

        class _Sub(Worker):
            def process(self, *, bot_id, updates):
                return None, "handled error"

        _Sub()._save_result(job, None, "handled error")

        job.refresh_from_db()
        self.assertEqual(
            [payload["method"] for payload in job.raw_output],
            ["sendMessage"],
        )
        self.assertEqual(job.raw_output[0]["text"], "handled error")
        self.assertEqual(job.delivery_cursor, 0)
        self.assertEqual(job.processing_error, "handled error")
        self.assertFalse(JobAttachment.objects.filter(job=job).exists())
