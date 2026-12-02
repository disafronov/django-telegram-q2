"""Tests for native method serialization and attachment storage."""

from __future__ import annotations

import os
import shutil
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import aiogram.methods as methods_module
from aiogram.client.default import Default
from aiogram.methods import (
    SendDocument,
    SendMediaGroup,
    SendMessage,
    SendPhoto,
)
from aiogram.types import (
    BufferedInputFile,
    FSInputFile,
    InlineKeyboardMarkup,
    InputMediaDocument,
    InputMediaPhoto,
    ReplyKeyboardMarkup,
    URLInputFile,
)
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import storages
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from pydantic import ValidationError as PydanticValidationError

from .. import outputs
from ..attachments import get_attachment_backend, read_attachment_content
from ..models import Bot, Job, JobAttachment, attachment_upload_path
from ..signals import attachment_on_delete
from ..storage import ConfiguredStorage, get_attachment_storage


def method_payload(method) -> dict:
    """Serialize a TelegramMethod for storage in Job.raw_output."""
    from aiogram.utils.serialization import deserialize_telegram_object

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


def storage_files() -> list[str]:
    """Return all physical files below the test MEDIA_ROOT."""
    result: list[str] = []
    for root, _dirs, filenames in os.walk(settings.MEDIA_ROOT):
        for filename in filenames:
            result.append(os.path.join(root, filename))
    return result


class AttachmentTestCase(TestCase):
    def setUp(self):
        shutil.rmtree(settings.MEDIA_ROOT, ignore_errors=True)
        os.makedirs(settings.MEDIA_ROOT, exist_ok=True)
        self.bot = Bot.objects.create(
            name="output-bot",
            telegram_api_token="123456:ABC-DEF1234abcdef",
            ack_reaction="\U0001f914",
        )
        self.job = Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=123,
            raw_input=[],
            processing_started_at=timezone.now(),
        )


class MethodRegistryTests(AttachmentTestCase):
    def test_registry_contains_concrete_methods(self):
        registry = outputs.build_method_registry()

        self.assertIs(registry["sendMessage"], SendMessage)
        self.assertIs(registry["sendDocument"], SendDocument)
        self.assertNotIn("TelegramMethod", registry)
        self.assertGreater(len(registry), 100)

    def test_registry_skips_invalid_entries(self):
        class NotAMethod:
            pass

        class BadApiMethod(methods_module.TelegramMethod[bool]):
            __returning__ = bool
            __api_method__ = 123

        with (
            patch.object(
                methods_module,
                "__all__",
                [
                    "SendMessage",
                    "NotAType",
                    "NotAMethod",
                    "BadApiMethod",
                    "TelegramMethod",
                ],
            ),
            patch.object(methods_module, "NotAType", "not-a-type", create=True),
            patch.object(methods_module, "NotAMethod", NotAMethod, create=True),
            patch.object(methods_module, "BadApiMethod", BadApiMethod, create=True),
        ):
            registry = outputs.build_method_registry()

        self.assertEqual(set(registry), {"sendMessage"})


class SerializeMethodsTests(AttachmentTestCase):
    def test_empty_method_list(self):
        serialized, files = outputs.serialize_methods([])

        self.assertEqual(serialized, [])
        self.assertEqual(files, {})

    def test_serializes_method_and_buffered_file(self):
        serialized, files = outputs.serialize_methods(
            [
                SendMessage(chat_id=123, text="hello"),
                SendDocument(
                    chat_id=123,
                    document=BufferedInputFile(b"payload", filename="file.txt"),
                ),
            ]
        )

        self.assertEqual(
            [item["method"] for item in serialized],
            ["sendMessage", "sendDocument"],
        )
        self.assertEqual(len(files), 1)
        attach_id, file_obj = next(iter(files.items()))
        self.assertIn(f"attach://{attach_id}", serialized[1]["document"])
        self.assertEqual(file_obj.data, b"payload")

    def test_rejects_non_method(self):
        with self.assertRaisesRegex(TypeError, "TelegramMethod"):
            outputs.serialize_methods(["not-a-method"])

    def test_rejects_fs_input_file(self):
        path = os.path.join(settings.MEDIA_ROOT, "source.txt")
        with open(path, "wb") as handle:
            handle.write(b"source")

        with self.assertRaisesRegex(TypeError, "FSInputFile"):
            outputs.serialize_methods(
                [SendDocument(chat_id=123, document=FSInputFile(path))]
            )

    def test_rejects_url_input_file(self):
        with self.assertRaisesRegex(TypeError, "URLInputFile"):
            outputs.serialize_methods(
                [
                    SendDocument(
                        chat_id=123,
                        document=URLInputFile("https://example.com/file.bin"),
                    )
                ]
            )

    def test_rejects_custom_buffered_input_file_subclass(self):
        class CustomBuffered(BufferedInputFile):
            pass

        with self.assertRaisesRegex(TypeError, "BufferedInputFile"):
            outputs.serialize_methods(
                [
                    SendDocument(
                        chat_id=123,
                        document=CustomBuffered(b"x", filename="x.txt"),
                    )
                ]
            )

    def test_rejects_non_dict_dumped_data(self):
        with patch.object(
            outputs,
            "deserialize_telegram_object",
            return_value=SimpleNamespace(data=[], files={}),
        ):
            with self.assertRaisesRegex(TypeError, "non-dict"):
                outputs.serialize_methods([SendMessage(chat_id=1, text="x")])

    def test_rejects_method_name_mismatch(self):
        with patch.object(
            outputs,
            "deserialize_telegram_object",
            return_value=SimpleNamespace(data={"method": "sendPhoto"}, files={}),
        ):
            with self.assertRaisesRegex(ValueError, "mismatch"):
                outputs.serialize_methods([SendMessage(chat_id=1, text="x")])

    def test_rejects_duplicate_attachment_ids(self):
        file_obj = BufferedInputFile(b"x", filename="x.txt")
        dumped = SimpleNamespace(
            data={"method": "sendDocument"},
            files={"same": file_obj},
        )

        with patch.object(outputs, "deserialize_telegram_object", return_value=dumped):
            with self.assertRaisesRegex(ValueError, "Duplicate attachment"):
                outputs.serialize_methods(
                    [
                        SendDocument(chat_id=1, document=file_obj),
                        SendDocument(chat_id=1, document=file_obj),
                    ]
                )


class StoreResultDatabaseTests(AttachmentTestCase):
    def test_stores_output_and_attachments(self):
        self.job.delivery_cursor = 2
        self.job.delivery_attempt_count = 3
        self.job.delivery_next_retry_at = timezone.now()
        self.job.delivery_error = "temporary"
        self.job.save(
            update_fields=[
                "delivery_cursor",
                "delivery_attempt_count",
                "delivery_next_retry_at",
                "delivery_error",
            ]
        )
        outputs.store_result(
            self.job,
            [
                SendMessage(chat_id=123, text="hello"),
                SendDocument(
                    chat_id=123,
                    document=BufferedInputFile(b"payload", filename="file.txt"),
                ),
            ],
        )

        self.job.refresh_from_db()
        self.assertEqual(
            [item["method"] for item in self.job.raw_output],
            [
                "sendMessage",
                "sendDocument",
            ],
        )
        self.assertEqual(self.job.delivery_cursor, 0)
        self.assertEqual(self.job.delivery_attempt_count, 0)
        self.assertIsNone(self.job.delivery_next_retry_at)
        self.assertIsNone(self.job.delivery_error)
        self.assertIsNotNone(self.job.processing_finished_at)
        self.assertIsNone(self.job.processing_error)

        attachment = JobAttachment.objects.get(job=self.job)
        self.assertEqual(attachment.filename, "file.txt")
        self.assertEqual(bytes(attachment.content), b"payload")
        self.assertEqual(attachment.file, "")

    def test_empty_operations_store_empty_list(self):
        outputs.store_result(self.job, [])

        self.job.refresh_from_db()
        self.assertEqual(self.job.raw_output, [])
        self.assertFalse(JobAttachment.objects.exists())

    def test_empty_buffered_content_is_preserved(self):
        outputs.store_result(
            self.job,
            [
                SendDocument(
                    chat_id=123,
                    document=BufferedInputFile(b"", filename="empty.txt"),
                )
            ],
        )

        attachment = JobAttachment.objects.get(job=self.job)
        self.assertEqual(bytes(attachment.content), b"")
        self.assertIsNotNone(attachment.content)
        self.assertEqual(attachment.filename, "empty.txt")

    def test_replaces_previous_attachments(self):
        old = JobAttachment.objects.create(
            job=self.job,
            attach_id="old",
            filename="old.txt",
            content=b"old",
            file="",
        )
        self.job.raw_output = [method_payload(SendMessage(chat_id=1, text="old"))]
        self.job.processing_finished_at = timezone.now()
        self.job.save(update_fields=["raw_output", "processing_finished_at"])

        outputs.store_result(
            self.job,
            [
                SendDocument(
                    chat_id=123,
                    document=BufferedInputFile(b"new", filename="new.txt"),
                )
            ],
        )

        self.assertFalse(JobAttachment.objects.filter(pk=old.pk).exists())
        self.assertEqual(bytes(JobAttachment.objects.get(job=self.job).content), b"new")

    def test_database_rollback_leaves_no_attachments(self):
        with patch.object(
            outputs, "_persist_result", side_effect=RuntimeError("db down")
        ):
            with self.assertRaisesRegex(RuntimeError, "db down"):
                outputs.store_result(
                    self.job,
                    [
                        SendDocument(
                            chat_id=123,
                            document=BufferedInputFile(b"x", filename="x.txt"),
                        )
                    ],
                )

        self.assertFalse(JobAttachment.objects.exists())
        self.job.refresh_from_db()
        self.assertIsNone(self.job.raw_output)
        self.assertIsNone(self.job.processing_finished_at)

    def test_store_error_persists_the_error_delivery_sequence(self):
        outputs.store_error(self.job, "handler failed")

        self.job.refresh_from_db()
        self.assertEqual(
            [payload["method"] for payload in self.job.raw_output],
            ["sendMessage"],
        )
        self.assertEqual(self.job.raw_output[0]["text"], "handler failed")
        self.assertNotIn("reply_to_message_id", self.job.raw_output[0])

    def test_store_error_prepends_the_service_reaction_removal(self):
        job = Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=123,
            message_id=456,
            raw_input=[],
            processing_started_at=timezone.now(),
            ack_finished_at=timezone.now(),
            ack_reaction="\U0001f914",
        )

        outputs.store_error(job, "handler failed")

        job.refresh_from_db()
        self.assertEqual(
            [payload["method"] for payload in job.raw_output],
            ["setMessageReaction", "sendMessage"],
        )
        cleanup = job.raw_output[0]
        self.assertEqual(cleanup["chat_id"], 123)
        self.assertEqual(cleanup["message_id"], 456)
        self.assertEqual(cleanup["reaction"], [])
        self.assertEqual(job.raw_output[1]["reply_to_message_id"], 456)
        self.assertTrue(job.raw_output[1]["allow_sending_without_reply"])

    def test_store_error_without_ack_skips_the_reaction_removal(self):
        job = Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=123,
            message_id=456,
            raw_input=[],
            processing_started_at=timezone.now(),
            ack_finished_at=timezone.now(),
            ack_reaction="",
        )

        outputs.store_error(job, "handler failed")

        job.refresh_from_db()
        self.assertEqual(
            [payload["method"] for payload in job.raw_output],
            ["sendMessage"],
        )

    def test_callback_query_result_skips_the_reaction_removal(self):
        job = Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=123,
            message_id=456,
            raw_input=callback_input(),
            processing_started_at=timezone.now(),
            ack_finished_at=timezone.now(),
        )

        outputs.store_result(job, [])

        job.refresh_from_db()
        self.assertEqual(job.raw_output, [])

    def test_callback_query_error_skips_the_reaction_removal(self):
        job = Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=123,
            message_id=456,
            raw_input=callback_input(),
            processing_started_at=timezone.now(),
            ack_finished_at=timezone.now(),
        )

        outputs.store_error(job, "handler failed")

        job.refresh_from_db()
        self.assertEqual(
            [payload["method"] for payload in job.raw_output],
            ["sendMessage"],
        )

    def test_store_error_clears_result_and_attachment(self):
        JobAttachment.objects.create(
            job=self.job,
            attach_id="old",
            filename="old.txt",
            content=b"old",
            file="",
        )
        self.job.raw_output = [method_payload(SendMessage(chat_id=1, text="old"))]
        self.job.processing_finished_at = timezone.now()
        self.job.delivery_cursor = 1
        self.job.delivery_attempt_count = 2
        self.job.delivery_next_retry_at = timezone.now()
        self.job.delivery_error = "temporary"
        self.job.save(
            update_fields=[
                "raw_output",
                "processing_finished_at",
                "delivery_cursor",
                "delivery_attempt_count",
                "delivery_next_retry_at",
                "delivery_error",
            ]
        )

        outputs.store_error(self.job, "failed with 123456:AAAAAAAAAAAAAAAAAAAA")

        self.job.refresh_from_db()
        self.assertEqual(
            [payload["method"] for payload in self.job.raw_output],
            ["sendMessage"],
        )
        self.assertNotIn("AAAAAAAAAAAAAAAAAAAA", self.job.raw_output[0]["text"])
        self.assertEqual(self.job.delivery_cursor, 0)
        self.assertEqual(self.job.delivery_attempt_count, 0)
        self.assertIsNone(self.job.delivery_next_retry_at)
        self.assertIsNone(self.job.delivery_error)
        self.assertFalse(JobAttachment.objects.filter(job=self.job).exists())
        self.assertIn("***", self.job.processing_error)
        self.assertIsNotNone(self.job.processing_finished_at)

    def test_invalid_backend_is_rejected(self):
        with override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="invalid"):
            with self.assertRaisesRegex(ValueError, "must be one of"):
                outputs.store_result(self.job, [])


class StoreResultStorageTests(AttachmentTestCase):
    @override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="storage")
    def test_stores_file_in_configured_storage(self):
        outputs.store_result(
            self.job,
            [
                SendDocument(
                    chat_id=123,
                    document=BufferedInputFile(b"storage-payload", filename="file.txt"),
                )
            ],
        )

        attachment = JobAttachment.objects.get(job=self.job)
        self.assertIsNone(attachment.content)
        self.assertTrue(attachment.file)
        self.assertEqual(read_attachment_content(attachment), b"storage-payload")
        self.assertEqual(attachment.filename, "file.txt")

    @override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="storage")
    def test_restores_nested_media_group_from_storage(self):
        outputs.store_result(
            self.job,
            [
                SendMediaGroup(
                    chat_id=123,
                    media=[
                        InputMediaDocument(
                            media=BufferedInputFile(b"document", filename="doc.txt")
                        ),
                        InputMediaPhoto(
                            media=BufferedInputFile(b"photo", filename="photo.jpg")
                        ),
                    ],
                )
            ],
        )

        restored = outputs.restore_methods(self.job)

        self.assertEqual(restored[0].media[0].media.data, b"document")
        self.assertEqual(restored[0].media[1].media.data, b"photo")

    @override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="storage")
    def test_empty_file_is_stored(self):
        outputs.store_result(
            self.job,
            [
                SendDocument(
                    chat_id=123,
                    document=BufferedInputFile(b"", filename="empty.txt"),
                )
            ],
        )

        attachment = JobAttachment.objects.get(job=self.job)
        self.assertIsNone(attachment.content)
        self.assertEqual(read_attachment_content(attachment), b"")

    @override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="storage")
    def test_storage_without_assigned_name_is_rejected(self):
        with patch.object(ConfiguredStorage, "save", return_value=None):
            with self.assertRaisesRegex(ValueError, "did not assign a file name"):
                outputs.store_result(
                    self.job,
                    [
                        SendDocument(
                            chat_id=123,
                            document=BufferedInputFile(b"x", filename="x.txt"),
                        )
                    ],
                )

    @override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="storage")
    def test_storage_compensation_removes_new_files(self):
        with patch.object(
            outputs, "_persist_result", side_effect=RuntimeError("db down")
        ):
            with self.assertRaisesRegex(RuntimeError, "db down"):
                outputs.store_result(
                    self.job,
                    [
                        SendDocument(
                            chat_id=123,
                            document=BufferedInputFile(b"x", filename="x.txt"),
                        )
                    ],
                )

        self.assertFalse(JobAttachment.objects.exists())
        self.assertEqual(storage_files(), [])

    @override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="storage")
    def test_storage_compensation_failure_is_logged(self):
        with (
            patch.object(
                outputs,
                "_persist_result",
                side_effect=RuntimeError("db down"),
            ),
            patch.object(
                ConfiguredStorage,
                "delete",
                side_effect=RuntimeError("storage down"),
            ),
            self.assertLogs("django_telegram_q2.telegram.outputs", "WARNING") as logs,
        ):
            with self.assertRaisesRegex(RuntimeError, "db down"):
                outputs.store_result(
                    self.job,
                    [
                        SendDocument(
                            chat_id=123,
                            document=BufferedInputFile(b"x", filename="x.txt"),
                        )
                    ],
                )

        self.assertIn("Failed to clean up attachment file", logs.output[0])

    @override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="storage")
    def test_previous_storage_file_is_deleted_on_rereun(self):
        old = JobAttachment(
            job=self.job,
            attach_id="old",
            filename="old.txt",
            content=None,
        )
        old.file.save("old.txt", ContentFile(b"old"), save=True)
        old_name = old.file.name

        with self.captureOnCommitCallbacks(execute=True):
            outputs.store_result(
                self.job,
                [
                    SendDocument(
                        chat_id=123,
                        document=BufferedInputFile(b"new", filename="new.txt"),
                    )
                ],
            )

        self.assertFalse(get_attachment_storage().exists(old_name))
        self.assertFalse(JobAttachment.objects.filter(pk=old.pk).exists())


class RestoreMethodsTests(AttachmentTestCase):
    def test_none_output_restores_empty_list(self):
        self.assertIsNone(self.job.raw_output)
        self.assertEqual(outputs.restore_methods(self.job), [])

    def test_non_list_output_is_rejected(self):
        self.job.raw_output = "legacy"
        self.job.processing_finished_at = timezone.now()
        self.job.save(update_fields=["raw_output", "processing_finished_at"])

        with self.assertRaisesRegex(ValueError, "not a serialized list"):
            outputs.restore_methods(self.job)

    def test_non_dict_payload_is_rejected(self):
        self.job.raw_output = ["legacy"]
        self.job.processing_finished_at = timezone.now()
        self.job.save(update_fields=["raw_output", "processing_finished_at"])

        with self.assertRaisesRegex(ValueError, "must be a dict"):
            outputs.restore_methods(self.job)

    def test_missing_method_name_is_rejected(self):
        self.job.raw_output = [{"chat_id": 1}]
        self.job.processing_finished_at = timezone.now()
        self.job.save(update_fields=["raw_output", "processing_finished_at"])

        with self.assertRaisesRegex(ValueError, "missing its method name"):
            outputs.restore_methods(self.job)

    def test_unknown_method_is_rejected(self):
        self.job.raw_output = [{"method": "unknownMethod"}]
        self.job.processing_finished_at = timezone.now()
        self.job.save(update_fields=["raw_output", "processing_finished_at"])

        with self.assertRaisesRegex(ValueError, "Unknown aiogram method"):
            outputs.restore_methods(self.job)

    def test_missing_attachment_is_rejected(self):
        self.job.raw_output = [
            {
                "method": "sendDocument",
                "chat_id": 1,
                "document": "attach://missing",
            }
        ]
        self.job.processing_finished_at = timezone.now()
        self.job.save(update_fields=["raw_output", "processing_finished_at"])

        with self.assertRaisesRegex(ValueError, "Missing attachment"):
            outputs.restore_methods(self.job)

    def test_invalid_method_payload_raises_validation_error(self):
        self.job.raw_output = [{"method": "sendMessage"}]
        self.job.processing_finished_at = timezone.now()
        self.job.save(update_fields=["raw_output", "processing_finished_at"])

        with self.assertRaises(PydanticValidationError):
            outputs.restore_methods(self.job)

    def test_restores_nested_media_group_files(self):
        outputs.store_result(
            self.job,
            [
                SendMediaGroup(
                    chat_id=123,
                    media=[
                        InputMediaDocument(
                            media=BufferedInputFile(b"document", filename="doc.txt"),
                            caption="Document ✅",
                        ),
                        InputMediaPhoto(
                            media=BufferedInputFile(b"photo", filename="photo.jpg"),
                            caption="Photo",
                        ),
                    ],
                )
            ],
        )

        restored = outputs.restore_methods(self.job)

        self.assertEqual(len(restored), 1)
        media = restored[0].media
        self.assertEqual(media[0].media.data, b"document")
        self.assertEqual(media[0].media.filename, "doc.txt")
        self.assertEqual(media[1].media.data, b"photo")
        self.assertEqual(media[1].media.filename, "photo.jpg")

    def test_restores_file_id_and_url_strings_without_attachments(self):
        outputs.store_result(
            self.job,
            [
                SendDocument(chat_id=123, document="file-id"),
                SendPhoto(chat_id=123, photo="https://example.com/photo.jpg"),
            ],
        )

        restored = outputs.restore_methods(self.job)

        self.assertEqual(restored[0].document, "file-id")
        self.assertEqual(restored[1].photo, "https://example.com/photo.jpg")
        self.assertFalse(JobAttachment.objects.filter(job=self.job).exists())

    def test_restores_aiogram_defaults(self):
        outputs.store_result(
            self.job,
            [SendMessage(chat_id=123, text="plain")],
        )

        restored = outputs.restore_methods(self.job)

        self.assertIsInstance(restored[0].parse_mode, Default)

    @override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="storage")
    def test_restores_storage_attachment(self):
        outputs.store_result(
            self.job,
            [
                SendDocument(
                    chat_id=123,
                    document=BufferedInputFile(b"stored", filename="stored.txt"),
                )
            ],
        )

        restored = outputs.restore_methods(self.job)

        self.assertEqual(restored[0].document.data, b"stored")
        self.assertEqual(restored[0].document.filename, "stored.txt")

    def _store_with_cursor(self, methods, cursor):
        outputs.store_result(self.job, methods)
        Job.objects.filter(pk=self.job.pk).update(delivery_cursor=cursor)
        self.job.refresh_from_db()

    def test_restores_only_operations_from_cursor(self):
        first = SendMessage(chat_id=123, text="first")
        second = SendMessage(chat_id=123, text="second")
        self._store_with_cursor([first, second], 1)

        restored = outputs.restore_methods(self.job, self.job.delivery_cursor)

        self.assertEqual([method.text for method in restored], ["second"])

    def test_cursor_at_end_returns_empty_list(self):
        self._store_with_cursor([SendMessage(chat_id=123, text="only")], 1)

        self.assertEqual(
            outputs.restore_methods(self.job, self.job.delivery_cursor),
            [],
        )

    def test_negative_cursor_is_rejected(self):
        self._store_with_cursor([SendMessage(chat_id=123, text="only")], 1)

        with self.assertRaisesRegex(ValueError, "must not be negative"):
            outputs.restore_methods(self.job, -1)

    def test_delivered_operation_attachment_is_not_required(self):
        outputs.store_result(
            self.job,
            [
                SendDocument(
                    chat_id=123,
                    document=BufferedInputFile(b"first", filename="first.txt"),
                ),
                SendMessage(chat_id=123, text="second"),
            ],
        )
        JobAttachment.objects.filter(job=self.job).delete()
        Job.objects.filter(pk=self.job.pk).update(delivery_cursor=1)
        self.job.refresh_from_db()

        restored = outputs.restore_methods(self.job, self.job.delivery_cursor)

        self.assertEqual([method.text for method in restored], ["second"])

    def test_loads_only_attachments_needed_after_cursor(self):
        outputs.store_result(
            self.job,
            [
                SendDocument(
                    chat_id=123,
                    document=BufferedInputFile(b"first", filename="first.txt"),
                ),
                SendDocument(
                    chat_id=123,
                    document=BufferedInputFile(b"second", filename="second.txt"),
                ),
            ],
        )

        with patch.object(
            outputs,
            "read_attachment_content",
            wraps=read_attachment_content,
        ) as read:
            restored = outputs.restore_methods(self.job, 1)

        read.assert_called_once()
        self.assertEqual(read.call_args.args[0].filename, "second.txt")
        self.assertEqual(restored[0].document.data, b"second")

    def test_text_field_keeps_attach_prefix_matching_attachment(self):
        JobAttachment.objects.create(
            job=self.job,
            attach_id="same",
            filename="same.txt",
            content=b"same",
            file="",
        )
        self.job.raw_output = [
            method_payload(SendMessage(chat_id=123, text="attach://same"))
        ]
        self.job.processing_finished_at = timezone.now()
        self.job.save(update_fields=["raw_output", "processing_finished_at"])

        with patch.object(
            outputs,
            "read_attachment_content",
            wraps=read_attachment_content,
        ) as read:
            restored = outputs.restore_methods(self.job)

        read.assert_not_called()
        self.assertEqual(restored[0].text, "attach://same")

    def test_text_field_keeps_attach_prefix_without_attachment(self):
        self.job.raw_output = [
            method_payload(SendMessage(chat_id=123, text="attach://missing"))
        ]
        self.job.processing_finished_at = timezone.now()
        self.job.save(update_fields=["raw_output", "processing_finished_at"])

        restored = outputs.restore_methods(self.job)

        self.assertEqual(restored[0].text, "attach://missing")

    def test_nested_text_keeps_attach_prefix_matching_media_attachment(self):
        outputs.store_result(
            self.job,
            [
                SendMediaGroup(
                    chat_id=123,
                    media=[
                        InputMediaDocument(
                            media=BufferedInputFile(b"document", filename="doc.txt")
                        )
                    ],
                )
            ],
        )
        attachment = JobAttachment.objects.get(job=self.job)
        reference = f"attach://{attachment.attach_id}"
        payload = self.job.raw_output[0]
        self.assertEqual(payload["media"][0]["media"], reference)
        payload["media"][0]["caption"] = reference
        self.job.save(update_fields=["raw_output", "updated_at"])

        restored = outputs.restore_methods(self.job)

        self.assertEqual(restored[0].media[0].media.data, b"document")
        self.assertEqual(restored[0].media[0].caption, reference)

    def test_reuses_loaded_attachment_for_repeated_reference(self):
        JobAttachment.objects.create(
            job=self.job,
            attach_id="shared",
            filename="shared.txt",
            content=b"shared",
            file="",
        )
        self.job.raw_output = [
            {
                "method": "sendDocument",
                "chat_id": 123,
                "document": "attach://shared",
            },
            {
                "method": "sendDocument",
                "chat_id": 123,
                "document": "attach://shared",
            },
        ]
        self.job.processing_finished_at = timezone.now()
        self.job.save(update_fields=["raw_output", "processing_finished_at"])

        restored = outputs.restore_methods(self.job)

        self.assertEqual(restored[0].document.data, b"shared")
        self.assertEqual(restored[1].document.data, b"shared")

    def test_unannotated_extra_fields_keep_attach_prefix(self):
        self.job.raw_output = [
            {
                "method": "sendMessage",
                "chat_id": 123,
                "text": "hello",
                "extra_text": "attach://missing",
                "extra_dict": {"nested": "attach://missing"},
            }
        ]
        self.job.processing_finished_at = timezone.now()
        self.job.save(update_fields=["raw_output", "processing_finished_at"])

        restored = outputs.restore_methods(self.job)

        self.assertEqual(restored[0].text, "hello")

    def test_missing_nested_attachment_is_rejected(self):
        self.job.raw_output = [
            {
                "method": "sendMediaGroup",
                "chat_id": 123,
                "media": [{"type": "document", "media": "attach://missing"}],
            }
        ]
        self.job.processing_finished_at = timezone.now()
        self.job.save(update_fields=["raw_output", "processing_finished_at"])

        with self.assertRaisesRegex(ValueError, "Missing attachment"):
            outputs.restore_methods(self.job)


class StorageAliasTests(AttachmentTestCase):
    def setUp(self):
        super().setUp()
        shutil.rmtree(settings.ATTACHMENTS_ALT_ROOT, ignore_errors=True)
        os.makedirs(settings.ATTACHMENTS_ALT_ROOT, exist_ok=True)

    def _store_document(self, content: bytes, filename: str = "file.txt"):
        outputs.store_result(
            self.job,
            [
                SendDocument(
                    chat_id=123,
                    document=BufferedInputFile(content, filename=filename),
                )
            ],
        )
        return JobAttachment.objects.get(job=self.job)

    @override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="storage")
    def test_records_alias_used_for_write(self):
        attachment = self._store_document(b"payload")

        self.assertEqual(attachment.storage_alias, "attachments")
        self.assertTrue(storages["attachments"].exists(attachment.file.name))
        self.assertFalse(storages["attachments_alt"].exists(attachment.file.name))

    @override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="storage")
    def test_new_writes_follow_current_alias(self):
        with override_settings(TELEGRAM_ATTACHMENT_STORAGE="attachments_alt"):
            attachment = self._store_document(b"payload")

        self.assertEqual(attachment.storage_alias, "attachments_alt")
        self.assertTrue(storages["attachments_alt"].exists(attachment.file.name))
        self.assertFalse(storages["attachments"].exists(attachment.file.name))

    @override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="storage")
    def test_reads_existing_file_through_saved_alias(self):
        attachment = self._store_document(b"payload")

        with override_settings(TELEGRAM_ATTACHMENT_STORAGE="attachments_alt"):
            self.assertEqual(read_attachment_content(attachment), b"payload")

    @override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="storage")
    def test_deletes_existing_file_through_saved_alias(self):
        attachment = self._store_document(b"payload")
        name = attachment.file.name

        with override_settings(TELEGRAM_ATTACHMENT_STORAGE="attachments_alt"):
            with self.captureOnCommitCallbacks(execute=True):
                attachment.delete()

        self.assertFalse(storages["attachments"].exists(name))
        self.assertFalse(JobAttachment.objects.filter(pk=attachment.pk).exists())

    @override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="storage")
    def test_switching_between_aliases_keeps_files_readable_and_deletable(self):
        with override_settings(TELEGRAM_ATTACHMENT_STORAGE="attachments"):
            first_attachment = self._store_document(b"first", "first.txt")

        other_job = Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=456,
            raw_input=[],
            processing_started_at=timezone.now(),
        )
        with override_settings(TELEGRAM_ATTACHMENT_STORAGE="attachments_alt"):
            outputs.store_result(
                other_job,
                [
                    SendDocument(
                        chat_id=123,
                        document=BufferedInputFile(b"second", filename="second.txt"),
                    )
                ],
            )
        second_attachment = JobAttachment.objects.get(job=other_job)

        first_name = first_attachment.file.name
        second_name = second_attachment.file.name
        with override_settings(TELEGRAM_ATTACHMENT_STORAGE="default"):
            self.assertEqual(read_attachment_content(first_attachment), b"first")
            self.assertEqual(read_attachment_content(second_attachment), b"second")
            with self.captureOnCommitCallbacks(execute=True):
                Job.objects.filter(pk__in=[self.job.pk, other_job.pk]).delete()

        self.assertFalse(storages["attachments"].exists(first_name))
        self.assertFalse(storages["attachments_alt"].exists(second_name))
        self.assertFalse(
            JobAttachment.objects.filter(
                pk__in=[first_attachment.pk, second_attachment.pk]
            ).exists()
        )


class AttachmentModelTests(AttachmentTestCase):
    def test_clean_requires_exactly_one_storage_field(self):
        attachment = JobAttachment(job=self.job, attach_id="x", filename="x.txt")
        with self.assertRaises(ValidationError):
            attachment.full_clean()

        attachment.content = b""
        attachment.full_clean()

        attachment.file.name = "x.txt"
        with self.assertRaises(ValidationError):
            attachment.full_clean()

        attachment.content = None
        with self.assertRaisesRegex(ValidationError, "storage alias"):
            attachment.full_clean()

        attachment.storage_alias = "attachments"
        attachment.full_clean()

        attachment.content = b""
        with self.assertRaisesRegex(ValidationError, "must not have"):
            attachment.full_clean()

    def test_save_records_alias_when_update_fields_is_used(self):
        attachment = JobAttachment.objects.create(
            job=self.job,
            attach_id="update-fields",
            filename="x.txt",
            content=b"x",
            file="",
        )
        attachment.content = None
        attachment.file.name = "x.txt"
        attachment.save(update_fields=["content", "file"])

        attachment.refresh_from_db()
        self.assertEqual(attachment.storage_alias, "attachments")

    def test_database_constraint_requires_exactly_one_storage_field(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            JobAttachment.objects.create(
                job=self.job,
                attach_id="none",
                filename="x.txt",
                content=None,
                file="",
            )

        with self.assertRaises(IntegrityError), transaction.atomic():
            JobAttachment.objects.create(
                job=self.job,
                attach_id="both",
                filename="x.txt",
                content=b"x",
                file="x.txt",
            )

        with self.assertRaises(IntegrityError), transaction.atomic():
            JobAttachment.objects.create(
                job=self.job,
                attach_id="content-alias",
                filename="x.txt",
                content=b"x",
                file="",
                storage_alias="attachments",
            )

        # bulk_create skips save(), so it exercises the database constraint for
        # an external file without a recorded alias.
        with self.assertRaises(IntegrityError), transaction.atomic():
            JobAttachment.objects.bulk_create(
                [
                    JobAttachment(
                        job=self.job,
                        attach_id="file-no-alias",
                        filename="x.txt",
                        content=None,
                        file="x.txt",
                        storage_alias="",
                    )
                ]
            )

    def test_empty_content_is_distinct_from_null(self):
        attachment = JobAttachment.objects.create(
            job=self.job,
            attach_id="empty",
            filename="empty.txt",
            content=b"",
            file="",
        )

        attachment.refresh_from_db()
        self.assertEqual(bytes(attachment.content), b"")
        self.assertIsNotNone(attachment.content)

    def test_attachment_identifier_is_unique_per_job(self):
        JobAttachment.objects.create(
            job=self.job,
            attach_id="same",
            filename="one.txt",
            content=b"one",
            file="",
        )

        with self.assertRaises(IntegrityError), transaction.atomic():
            JobAttachment.objects.create(
                job=self.job,
                attach_id="same",
                filename="two.txt",
                content=b"two",
                file="",
            )

    def test_upload_path_and_string(self):
        path = attachment_upload_path(
            JobAttachment(job_id=7, attach_id="a/b", filename="dir/file.txt"),
            "dir/file.txt",
        )
        self.assertEqual(path, "telegram-attachments/7/a_b/file.txt")

        attachment = JobAttachment(job=self.job, attach_id="abc", filename="x")
        self.assertIn("abc", str(attachment))
        self.assertIn(str(self.job.pk), str(attachment))

    def test_read_attachment_content_from_database_and_storage(self):
        database = JobAttachment.objects.create(
            job=self.job,
            attach_id="db",
            filename="db.txt",
            content=b"database",
            file="",
        )
        self.assertEqual(read_attachment_content(database), b"database")

        storage_attachment = JobAttachment(
            job=self.job,
            attach_id="storage",
            filename="storage.txt",
            content=None,
        )
        storage_attachment.file.save(
            "storage.txt",
            ContentFile(b"storage"),
            save=True,
        )
        self.assertEqual(read_attachment_content(storage_attachment), b"storage")

    @override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="storage")
    def test_reads_existing_database_attachment_after_backend_change(self):
        attachment = JobAttachment.objects.create(
            job=self.job,
            attach_id="db",
            filename="db.txt",
            content=b"database",
            file="",
        )

        self.assertEqual(read_attachment_content(attachment), b"database")

    @override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="database")
    def test_reads_existing_storage_attachment_after_backend_change(self):
        attachment = JobAttachment(
            job=self.job,
            attach_id="storage",
            filename="storage.txt",
            content=None,
        )
        attachment.file.save("storage.txt", ContentFile(b"storage"), save=True)

        self.assertEqual(read_attachment_content(attachment), b"storage")

    def test_read_attachment_content_rejects_missing_fields(self):
        attachment = JobAttachment(job=self.job, attach_id="missing", filename="x")

        with self.assertRaisesRegex(ValueError, "neither content nor file"):
            read_attachment_content(attachment)

    def test_get_attachment_backend_defaults_and_rejects_unknown(self):
        self.assertEqual(get_attachment_backend(), "database")
        with override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="unknown"):
            with self.assertRaisesRegex(ValueError, "must be one of"):
                get_attachment_backend()


class AttachmentLifecycleTests(AttachmentTestCase):
    def test_job_delete_removes_database_attachment(self):
        attachment = JobAttachment.objects.create(
            job=self.job,
            attach_id="db",
            filename="db.txt",
            content=b"database",
            file="",
        )

        self.job.delete()

        self.assertFalse(JobAttachment.objects.filter(pk=attachment.pk).exists())

    def test_job_delete_removes_storage_file_after_commit(self):
        attachment = JobAttachment(
            job=self.job,
            attach_id="storage",
            filename="storage.txt",
            content=None,
        )
        attachment.file.save("storage.txt", ContentFile(b"storage"), save=True)
        name = attachment.file.name

        with self.captureOnCommitCallbacks(execute=True):
            self.job.delete()

        self.assertFalse(get_attachment_storage().exists(name))

    def test_attachment_delete_removes_storage_file_after_commit(self):
        attachment = JobAttachment(
            job=self.job,
            attach_id="storage",
            filename="storage.txt",
            content=None,
        )
        attachment.file.save("storage.txt", ContentFile(b"storage"), save=True)
        name = attachment.file.name

        with self.captureOnCommitCallbacks(execute=True):
            attachment.delete()

        self.assertFalse(get_attachment_storage().exists(name))

    def test_storage_delete_failure_is_logged(self):
        attachment = JobAttachment(
            job=self.job,
            attach_id="storage",
            filename="storage.txt",
            content=None,
        )
        attachment.file.save("storage.txt", ContentFile(b"storage"), save=True)

        with (
            patch.object(ConfiguredStorage, "delete", side_effect=RuntimeError("down")),
            self.assertLogs("django_telegram_q2.telegram.signals", "WARNING") as logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            attachment.delete()

        self.assertIn("Failed to delete attachment file", logs.output[0])

    def test_signal_ignores_database_attachment(self):
        attachment = JobAttachment(job=self.job, attach_id="db", content=b"x", file="")
        with patch(
            "django_telegram_q2.telegram.signals.transaction.on_commit"
        ) as on_commit:
            attachment_on_delete(JobAttachment, attachment)

        on_commit.assert_not_called()

    def test_signal_ignores_missing_file_name(self):
        file_obj = MagicMock()
        file_obj.__bool__ = MagicMock(return_value=True)
        file_obj.name = None
        attachment = JobAttachment(job=self.job, attach_id="x")
        attachment.file = file_obj

        with patch(
            "django_telegram_q2.telegram.signals.transaction.on_commit"
        ) as on_commit:
            attachment_on_delete(JobAttachment, attachment)

        on_commit.assert_not_called()


class ResolutionHelperTests(SimpleTestCase):
    """Annotation-based attachment detection without API field lists."""

    def test_none_annotation_is_not_a_file_field(self):
        self.assertFalse(outputs._annotation_accepts_input_file(None))

    def test_input_file_subclass_is_a_file_field(self):
        self.assertTrue(outputs._annotation_accepts_input_file(BufferedInputFile))

    def test_unknown_annotation_has_no_model_candidates(self):
        self.assertIsNone(outputs._select_model_class(str, {}))

    def test_selects_unique_model_from_undiscriminated_union(self):
        annotation = InlineKeyboardMarkup | ReplyKeyboardMarkup

        self.assertIs(
            outputs._select_model_class(
                annotation,
                {"inline_keyboard": []},
            ),
            InlineKeyboardMarkup,
        )

    def test_skips_union_candidates_without_discriminator_field(self):
        annotation = ReplyKeyboardMarkup | InputMediaPhoto

        self.assertIs(
            outputs._select_model_class(
                annotation,
                {"type": "photo", "media": "file-id"},
            ),
            InputMediaPhoto,
        )

    def test_returns_none_when_no_union_discriminator_matches(self):
        annotation = InputMediaPhoto | InputMediaDocument

        self.assertIsNone(
            outputs._select_model_class(
                annotation,
                {"type": "unknown", "media": "file-id"},
            )
        )


class StorageProxyTests(AttachmentTestCase):
    def test_delegates_storage_operations(self):
        storage = get_attachment_storage()
        name = storage.save("proxy/file.txt", ContentFile(b"hello"))

        self.assertTrue(storage.exists(name))
        self.assertEqual(storage.open(name).read(), b"hello")
        self.assertEqual(storage.size(name), 5)
        self.assertTrue(storage.url(name))
        self.assertTrue(storage.path(name))
        self.assertIsInstance(storage.listdir("proxy"), tuple)
        self.assertIsNotNone(storage.get_accessed_time(name))
        self.assertIsNotNone(storage.get_created_time(name))
        self.assertIsNotNone(storage.get_modified_time(name))
        self.assertTrue(storage.generate_filename("proxy/next.txt"))

        storage.delete(name)
        self.assertFalse(storage.exists(name))
