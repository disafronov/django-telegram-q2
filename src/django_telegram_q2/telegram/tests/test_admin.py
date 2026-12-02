import json
from unittest.mock import MagicMock, Mock, patch

from django import forms
from django.contrib import messages
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .. import outputs
from ..admin import (
    JOB_PREVIEW_LENGTH,
    BotAdmin,
    JobAdmin,
    preview_text,
)
from ..models import Bot, Job, JobAttachment
from ..storage import get_attachment_storage


class BotAdminTests(SimpleTestCase):
    def test_bot_admin_order_comes_from_model(self):
        admin = BotAdmin(Bot, AdminSite())

        self.assertEqual(
            admin.fieldsets,
            (
                (
                    None,
                    {
                        "fields": (
                            "name",
                            "telegram_api_token",
                            "telegram_bot_id",
                            "telegram_usernames",
                            "intake_debounce_seconds",
                            "ack_reaction",
                            "enabled",
                            "telegram_update_offset",
                        )
                    },
                ),
                (
                    "Webhook",
                    {
                        "fields": (
                            "webhook_enabled_at",
                            "webhook_disabled_at",
                        )
                    },
                ),
                ("Changes", {"fields": ("updated_at", "created_at")}),
            ),
        )
        self.assertEqual(
            admin.readonly_fields,
            (
                "webhook_enabled_at",
                "webhook_disabled_at",
                "telegram_update_offset",
                "telegram_bot_id",
                "telegram_usernames",
                "updated_at",
                "created_at",
            ),
        )
        self.assertEqual(
            admin.list_display,
            (
                "name",
                "enabled",
                "telegram_update_offset",
                "webhook_enabled_at",
                "webhook_disabled_at",
                "updated_at",
            ),
        )

    def test_bot_form_orders_name_first(self):
        admin = BotAdmin(Bot, AdminSite())
        form_class = admin.get_form(MagicMock())
        form = form_class()

        self.assertEqual(
            list(form.fields),
            [
                "name",
                "telegram_api_token",
                "intake_debounce_seconds",
                "ack_reaction",
                "enabled",
            ],
        )
        self.assertEqual(
            form.fields["telegram_api_token"].label,
            "Telegram api token",
        )
        self.assertEqual(
            form.fields["name"].widget.attrs["style"],
            "width: 32rem; max-width: 100%;",
        )
        self.assertNotIn("style", form.fields["enabled"].widget.attrs)

    def test_telegram_api_token_uses_non_rendering_password_widget(self):
        bot = Bot(
            name="bot",
            telegram_api_token="telegram-token",
        )
        bot.pk = 1  # simulate existing DB instance
        admin = BotAdmin(Bot, AdminSite())
        form_class = admin.get_form(MagicMock(), bot)
        form = form_class(instance=bot)
        widget = form.fields["telegram_api_token"].widget

        self.assertIsInstance(widget, forms.PasswordInput)
        self.assertFalse(widget.render_value)
        self.assertFalse(form.fields["telegram_api_token"].required)
        self.assertEqual(
            widget.attrs["placeholder"],
            "Already set. Enter a new value to replace it.",
        )
        self.assertEqual(form.fields["telegram_api_token"].help_text, "")
        self.assertNotIn(
            "telegram-token",
            widget.render("telegram_api_token", bot.telegram_api_token),
        )

    def test_telegram_api_token_keeps_existing_value_when_left_empty(self):
        bot = Bot(
            name="bot",
            telegram_api_token="telegram-token",
        )
        bot.pk = 1  # simulate existing DB instance
        admin = BotAdmin(Bot, AdminSite())
        form_class = admin.get_form(MagicMock(), bot)
        form = form_class(instance=bot)
        form.cleaned_data = {"telegram_api_token": ""}

        cleaned = form.clean()
        self.assertNotIn("telegram_api_token", cleaned)


class BotAdminActionTests(TestCase):
    def test_rotate_webhook_secret_action_executes(self):
        bot = Bot.objects.create(
            name="action-bot",
            telegram_api_token="telegram-token",
        )
        original_secret = bot.webhook_secret
        admin = BotAdmin(Bot, AdminSite())
        request = Mock()

        admin.rotate_webhook_secret(request, Bot.objects.filter(pk=bot.pk))

        bot.refresh_from_db()
        self.assertNotEqual(bot.webhook_secret, original_secret)
        self.assertIsNone(bot.webhook_enabled_at)
        request.method  # verify Mock used correctly


class MaskedFieldAdminFormTests(TestCase):
    """AdminModelForm must never decrypt masked fields to check or preserve values."""

    def test_bot_admin_form_skips_empty_masked_field_for_existing_instance(self):
        bot = Bot.objects.create(
            name="bot",
            telegram_api_token="telegram-token",
        )

        from ..admin import BotAdminForm

        form = BotAdminForm(
            data={
                "name": "bot",
                "telegram_api_token": "",
                "intake_debounce_seconds": 0,
                "enabled": True,
                "telegram_update_offset": 0,
            },
            instance=bot,
        )

        self.assertTrue(form.is_valid())
        self.assertNotIn("telegram_api_token", form.cleaned_data)

    def test_bot_admin_form_masked_field_required_for_new_instance(self):
        from ..admin import BotAdminForm

        form = BotAdminForm(
            data={
                "name": "new-bot",
                "telegram_api_token": "",
                "intake_debounce_seconds": 0,
                "enabled": True,
                "telegram_update_offset": 0,
            },
        )

        self.assertFalse(form.is_valid())
        self.assertIn("telegram_api_token", form.errors)

    def test_bot_admin_form_new_value_in_masked_field_used(self):
        bot = Bot.objects.create(
            name="bot",
            telegram_api_token="old-token",
        )

        from ..admin import BotAdminForm

        form = BotAdminForm(
            data={
                "name": "bot",
                "telegram_api_token": "new-token",
                "intake_debounce_seconds": 0,
                "enabled": True,
                "telegram_update_offset": 0,
            },
            instance=bot,
        )

        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data["telegram_api_token"], "new-token")


class PreviewTextTests(SimpleTestCase):
    """preview_text utility function."""

    def test_truncates_long_values(self):
        long_text = "x" * (JOB_PREVIEW_LENGTH + 20)
        preview = preview_text(long_text)

        self.assertLess(len(preview), len(long_text))
        self.assertTrue(preview.startswith("x" * (JOB_PREVIEW_LENGTH - 4)))

    def test_returns_empty_for_none(self):
        self.assertEqual(preview_text(None), "")

    def test_returns_empty_for_empty_string(self):
        self.assertEqual(preview_text(""), "")

    def test_short_value_unchanged(self):
        self.assertEqual(preview_text("hello"), "hello")

    def test_exact_length_value(self):
        text = "x" * JOB_PREVIEW_LENGTH
        self.assertEqual(preview_text(text), text)


class JobAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        bot = Bot.objects.create(
            name="b",
            telegram_api_token="telegram-token",
        )
        cls.job = Job.objects.create(
            user_id=1,
            bot=bot,
            chat_id=123,
            raw_input=[],
        )

    def test_job_admin_is_read_only_except_for_delete(self):
        admin = JobAdmin(Job, AdminSite())

        class _Request:
            def __init__(self, permissions):
                self.user = self
                self._permissions = set(permissions)

            def has_perm(self, permission):
                return permission in self._permissions

        allowed = _Request({"telegram.delete_job"})
        denied = _Request(set())

        self.assertFalse(admin.has_add_permission(allowed))
        self.assertFalse(admin.has_change_permission(allowed, self.job))
        self.assertTrue(admin.has_delete_permission(allowed, self.job))
        self.assertFalse(admin.has_delete_permission(denied, self.job))

    def test_job_admin_exposes_retry_actions(self):
        admin = JobAdmin(Job, AdminSite())

        self.assertIn("retry_jobs", admin.get_actions(MagicMock()))
        self.assertIn("retry_delivery_jobs", admin.get_actions(MagicMock()))

    def test_job_admin_order_comes_from_model(self):
        admin = JobAdmin(Job, AdminSite())

        self.assertEqual(
            admin.list_display,
            (
                "id",
                "bot",
                "chat_id",
                "user_id",
                "message_id",
                "delivery_cursor",
                "raw_input_preview",
                "raw_output_preview",
                "processing_error_preview",
                "delivery_error_preview",
                "ack_finished_at",
                "ack_cleanup_finished_at",
                "processing_started_at",
                "processing_finished_at",
                "delivery_started_at",
                "delivery_finished_at",
                "updated_at",
            ),
        )
        self.assertEqual(
            admin.fieldsets,
            (
                (
                    None,
                    {
                        "fields": (
                            "id",
                            "bot",
                            "chat_id",
                            "user_id",
                            "message_id",
                            "raw_input",
                            "raw_output",
                            "processing_error",
                            "delivery_error",
                        )
                    },
                ),
                (
                    "Pipeline",
                    {
                        "fields": (
                            "ack_finished_at",
                            "ack_cleanup_finished_at",
                            "processing_started_at",
                            "processing_finished_at",
                            "delivery_started_at",
                            "delivery_finished_at",
                            "delivery_cursor",
                            "delivery_attempt_count",
                            "delivery_next_retry_at",
                        )
                    },
                ),
                ("Changes", {"fields": ("updated_at", "created_at")}),
            ),
        )
        self.assertEqual(
            admin.readonly_fields,
            (
                "id",
                "bot",
                "chat_id",
                "user_id",
                "message_id",
                "raw_input",
                "raw_output",
                "processing_error",
                "delivery_error",
                "ack_finished_at",
                "ack_cleanup_finished_at",
                "processing_started_at",
                "processing_finished_at",
                "delivery_started_at",
                "delivery_finished_at",
                "delivery_cursor",
                "delivery_attempt_count",
                "delivery_next_retry_at",
                "updated_at",
                "created_at",
            ),
        )
        self.assertNotIn("raw_input", admin.list_display)
        self.assertNotIn("raw_output", admin.list_display)
        self.assertNotIn("processing_error", admin.list_display)

    def test_job_admin_text_preview_truncates_long_values(self):
        long_text = "x" * (JOB_PREVIEW_LENGTH + 20)
        preview = preview_text(long_text)

        self.assertLess(len(preview), len(long_text))
        self.assertTrue(preview.startswith("x" * (JOB_PREVIEW_LENGTH - 4)))

    def test_job_admin_preview_methods_handle_empty_values(self):
        admin = JobAdmin(Job, AdminSite())

        self.assertEqual(admin.raw_input_preview(self.job), "")
        self.assertEqual(admin.raw_output_preview(self.job), "")
        self.assertEqual(admin.processing_error_preview(self.job), "")
        self.assertEqual(admin.delivery_error_preview(self.job), "")

    def test_job_admin_preview_methods_use_common_truncation(self):
        admin = JobAdmin(Job, AdminSite())
        self.job.raw_input = [{"update_id": 1, "text": "x" * (JOB_PREVIEW_LENGTH + 20)}]

        expected = preview_text(json.dumps(self.job.raw_input, ensure_ascii=False))
        self.assertEqual(admin.raw_input_preview(self.job), expected)

    def test_job_admin_raw_output_preview_uses_json(self):
        admin = JobAdmin(Job, AdminSite())
        self.job.raw_output = [{"method": "sendMessage", "text": "hello"}]

        self.assertEqual(
            admin.raw_output_preview(self.job),
            preview_text(json.dumps(self.job.raw_output, ensure_ascii=False)),
        )

    @patch("django_telegram_q2.telegram.admin.enqueue_ack_chain")
    def test_retry_jobs_resets_and_requeues(self, mock_chain):
        admin = JobAdmin(Job, AdminSite())
        request = MagicMock()
        admin.message_user = MagicMock()
        job = Job.objects.create(
            user_id=1,
            bot=self.job.bot,
            chat_id=2001,
            raw_input=[],
            raw_output=[],
            ack_finished_at=self.job.created_at,
            ack_reaction="\U0001f914",
            ack_cleanup_finished_at=self.job.created_at,
            processing_started_at=self.job.created_at,
            processing_finished_at=self.job.created_at,
            processing_error="processing down",
            delivery_error="old delivery down",
            delivery_attempt_count=3,
            delivery_next_retry_at=self.job.created_at,
        )

        admin.retry_jobs(request, Job.objects.filter(pk=job.pk))

        job.refresh_from_db()
        self.assertIsNone(job.ack_finished_at)
        self.assertEqual(job.ack_reaction, "")
        self.assertIsNone(job.ack_cleanup_finished_at)
        self.assertIsNone(job.processing_started_at)
        self.assertIsNone(job.processing_finished_at)
        self.assertIsNone(job.raw_output)
        self.assertIsNone(job.processing_error)
        self.assertIsNone(job.delivery_error)
        self.assertIsNone(job.delivery_started_at)
        self.assertIsNone(job.delivery_finished_at)
        self.assertEqual(job.delivery_attempt_count, 0)
        self.assertIsNone(job.delivery_next_retry_at)
        mock_chain.assert_called_once_with(job.pk)

    @patch("django_telegram_q2.telegram.admin.enqueue_ack_chain")
    def test_retry_jobs_clears_attachments_and_cursor(self, mock_chain):
        admin = JobAdmin(Job, AdminSite())
        request = MagicMock()
        admin.message_user = MagicMock()
        job = Job.objects.create(
            user_id=1,
            bot=self.job.bot,
            chat_id=2002,
            raw_input=[],
            raw_output=[],
            delivery_cursor=2,
            processing_started_at=self.job.created_at,
            processing_finished_at=self.job.created_at,
            delivery_error="delivery down",
        )
        JobAttachment.objects.create(
            job=job,
            attach_id="old",
            filename="old.txt",
            content=b"old",
            file="",
        )

        admin.retry_jobs(request, Job.objects.filter(pk=job.pk))

        job.refresh_from_db()
        self.assertIsNone(job.raw_output)
        self.assertEqual(job.delivery_cursor, 0)
        self.assertFalse(JobAttachment.objects.filter(job=job).exists())
        mock_chain.assert_called_once_with(job.pk)

    @override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="storage")
    @patch("django_telegram_q2.telegram.admin.enqueue_ack_chain")
    def test_retry_jobs_deletes_storage_file_after_commit(self, mock_chain):
        from django.core.files.base import ContentFile

        admin = JobAdmin(Job, AdminSite())
        request = MagicMock()
        admin.message_user = MagicMock()
        job = Job.objects.create(
            user_id=1,
            bot=self.job.bot,
            chat_id=2003,
            raw_input=[],
            raw_output=[],
            processing_started_at=self.job.created_at,
            processing_finished_at=self.job.created_at,
        )
        attachment = JobAttachment(
            job=job,
            attach_id="old",
            filename="old.txt",
            content=None,
        )
        attachment.file.save("old.txt", ContentFile(b"old"), save=True)
        name = attachment.file.name

        with self.captureOnCommitCallbacks(execute=True):
            admin.retry_jobs(request, Job.objects.filter(pk=job.pk))

        self.assertFalse(get_attachment_storage().exists(name))
        self.assertFalse(JobAttachment.objects.filter(pk=attachment.pk).exists())

    @patch("django_telegram_q2.telegram.admin.enqueue_delivery")
    def test_retry_delivery_jobs_preserves_cursor_and_attachments(self, mock_async):
        admin = JobAdmin(Job, AdminSite())
        request = MagicMock()
        admin.message_user = MagicMock()
        job = Job.objects.create(
            user_id=1,
            bot=self.job.bot,
            chat_id=2004,
            raw_input=[],
            raw_output=[],
            delivery_cursor=2,
            ack_cleanup_finished_at=self.job.created_at,
            processing_started_at=self.job.created_at,
            processing_finished_at=self.job.created_at,
            delivery_started_at=self.job.created_at,
            delivery_finished_at=self.job.created_at,
            delivery_error="delivery down",
        )
        attachment = JobAttachment.objects.create(
            job=job,
            attach_id="keep",
            filename="keep.txt",
            content=b"keep",
            file="",
        )

        admin.retry_delivery_jobs(request, Job.objects.filter(pk=job.pk))

        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 2)
        self.assertTrue(JobAttachment.objects.filter(pk=attachment.pk).exists())
        mock_async.assert_called_once_with(job.pk)

    @patch("django_telegram_q2.telegram.admin.enqueue_delivery")
    def test_retry_delivery_jobs_resets_and_requeues(self, mock_async):
        admin = JobAdmin(Job, AdminSite())
        request = MagicMock()
        admin.message_user = MagicMock()
        job = Job.objects.create(
            user_id=1,
            bot=self.job.bot,
            chat_id=2005,
            raw_input=[],
            raw_output=[],
            ack_cleanup_finished_at=self.job.created_at,
            processing_started_at=self.job.created_at,
            processing_finished_at=self.job.created_at,
            delivery_started_at=self.job.created_at,
            delivery_finished_at=self.job.created_at,
            delivery_attempt_count=4,
            delivery_next_retry_at=self.job.created_at,
            delivery_error="delivery failed",
            ack_finished_at=self.job.created_at,
        )

        admin.retry_delivery_jobs(request, Job.objects.filter(pk=job.pk))

        job.refresh_from_db()
        self.assertIsNone(job.delivery_started_at)
        self.assertIsNone(job.delivery_finished_at)
        self.assertIsNone(job.delivery_error)
        self.assertIsNone(job.processing_error)
        self.assertEqual(job.delivery_attempt_count, 0)
        self.assertIsNone(job.delivery_next_retry_at)
        # A delivery retry neither re-runs processing nor resets the ACK.
        self.assertEqual(job.ack_finished_at, self.job.created_at)
        self.assertEqual(job.ack_cleanup_finished_at, self.job.created_at)
        self.assertIsNotNone(job.processing_finished_at)
        mock_async.assert_called_once_with(job.pk)

    @patch("django_telegram_q2.telegram.admin.enqueue_ack_chain")
    @patch("django_telegram_q2.telegram.admin.enqueue_delivery")
    def test_retry_delivery_does_not_schedule_the_ack_chain(
        self, mock_async, mock_chain
    ):
        admin = JobAdmin(Job, AdminSite())
        admin.message_user = MagicMock()
        job = Job.objects.create(
            user_id=1,
            bot=self.job.bot,
            chat_id=2006,
            raw_input=[],
            raw_output=[],
            ack_cleanup_finished_at=self.job.created_at,
            processing_started_at=self.job.created_at,
            processing_finished_at=self.job.created_at,
            ack_finished_at=self.job.created_at,
        )

        admin.retry_delivery_jobs(MagicMock(), Job.objects.filter(pk=job.pk))

        mock_chain.assert_not_called()
        mock_async.assert_called_once_with(job.pk)

    @patch("django_telegram_q2.telegram.admin.enqueue_delivery")
    def test_retry_delivery_resumes_the_error_message_without_cleanup(self, mock_async):
        admin = JobAdmin(Job, AdminSite())
        admin.message_user = MagicMock()
        job = Job.objects.create(
            user_id=1,
            bot=self.job.bot,
            chat_id=2007,
            message_id=456,
            raw_input=[],
            ack_finished_at=timezone.now(),
            processing_started_at=timezone.now(),
        )
        outputs.store_error(job, "handler failed")
        Job.objects.filter(pk=job.pk).update(
            delivery_cursor=1,
            delivery_attempt_count=2,
            delivery_error="temporary",
            delivery_next_retry_at=timezone.now(),
        )
        job.refresh_from_db()
        raw_output = job.raw_output

        admin.retry_delivery_jobs(MagicMock(), Job.objects.filter(pk=job.pk))

        job.refresh_from_db()
        self.assertEqual(job.raw_output, raw_output)
        self.assertEqual(job.delivery_cursor, 1)
        self.assertEqual(job.delivery_attempt_count, 0)
        self.assertIsNone(job.delivery_next_retry_at)
        self.assertIsNone(job.delivery_error)
        self.assertIsNotNone(job.ack_finished_at)
        mock_async.assert_called_once_with(job.pk)

    @patch("django_telegram_q2.telegram.admin.enqueue_ack_chain")
    def test_retry_jobs_skips_active_processing(self, mock_chain):
        admin = JobAdmin(Job, AdminSite())
        request = MagicMock()
        admin.message_user = MagicMock()
        job = Job.objects.create(
            user_id=1,
            bot=self.job.bot,
            chat_id=2010,
            raw_input=[],
            processing_started_at=self.job.created_at,
        )
        attachment = JobAttachment.objects.create(
            job=job,
            attach_id="keep",
            filename="keep.txt",
            content=b"keep",
            file="",
        )

        admin.retry_jobs(request, Job.objects.filter(pk=job.pk))

        job.refresh_from_db()
        self.assertEqual(job.processing_started_at, self.job.created_at)
        self.assertTrue(JobAttachment.objects.filter(pk=attachment.pk).exists())
        mock_chain.assert_not_called()
        message = admin.message_user.call_args.args[1]
        self.assertIn("Reopened 0", message)
        self.assertIn("skipped 1", message)
        self.assertEqual(admin.message_user.call_args.kwargs["level"], messages.WARNING)

    @patch("django_telegram_q2.telegram.admin.enqueue_ack_chain")
    def test_retry_jobs_skips_active_delivery(self, mock_chain):
        admin = JobAdmin(Job, AdminSite())
        request = MagicMock()
        admin.message_user = MagicMock()
        job = Job.objects.create(
            user_id=1,
            bot=self.job.bot,
            chat_id=2011,
            raw_input=[],
            raw_output=[],
            ack_cleanup_finished_at=self.job.created_at,
            processing_started_at=self.job.created_at,
            processing_finished_at=self.job.created_at,
            delivery_started_at=self.job.created_at,
        )
        attachment = JobAttachment.objects.create(
            job=job,
            attach_id="keep",
            filename="keep.txt",
            content=b"keep",
            file="",
        )

        admin.retry_jobs(request, Job.objects.filter(pk=job.pk))

        job.refresh_from_db()
        self.assertEqual(job.delivery_started_at, self.job.created_at)
        self.assertTrue(JobAttachment.objects.filter(pk=attachment.pk).exists())
        mock_chain.assert_not_called()
        self.assertIn("skipped 1", admin.message_user.call_args.args[1])

    @patch("django_telegram_q2.telegram.admin.enqueue_delivery")
    def test_retry_delivery_jobs_skips_active_delivery(self, mock_async):
        admin = JobAdmin(Job, AdminSite())
        request = MagicMock()
        admin.message_user = MagicMock()
        job = Job.objects.create(
            user_id=1,
            bot=self.job.bot,
            chat_id=2012,
            raw_input=[],
            raw_output=[],
            delivery_cursor=1,
            ack_cleanup_finished_at=self.job.created_at,
            processing_started_at=self.job.created_at,
            processing_finished_at=self.job.created_at,
            delivery_started_at=self.job.created_at,
        )
        attachment = JobAttachment.objects.create(
            job=job,
            attach_id="keep",
            filename="keep.txt",
            content=b"keep",
            file="",
        )

        admin.retry_delivery_jobs(request, Job.objects.filter(pk=job.pk))

        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 1)
        self.assertEqual(job.delivery_started_at, self.job.created_at)
        self.assertTrue(JobAttachment.objects.filter(pk=attachment.pk).exists())
        mock_async.assert_not_called()
        message = admin.message_user.call_args.args[1]
        self.assertIn("Reopened 0", message)
        self.assertIn("skipped 1", message)
        self.assertEqual(admin.message_user.call_args.kwargs["level"], messages.WARNING)

    @patch("django_telegram_q2.telegram.admin.enqueue_ack_chain")
    def test_retry_jobs_reports_reopened_and_skipped(self, mock_chain):
        admin = JobAdmin(Job, AdminSite())
        request = MagicMock()
        admin.message_user = MagicMock()
        inactive = Job.objects.create(
            user_id=1,
            bot=self.job.bot,
            chat_id=2013,
            raw_input=[],
            raw_output=[],
            processing_started_at=self.job.created_at,
            processing_finished_at=self.job.created_at,
        )
        active = Job.objects.create(
            user_id=1,
            bot=self.job.bot,
            chat_id=2014,
            raw_input=[],
            processing_started_at=self.job.created_at,
        )
        inactive_attachment = JobAttachment.objects.create(
            job=inactive,
            attach_id="old",
            filename="old.txt",
            content=b"old",
            file="",
        )
        active_attachment = JobAttachment.objects.create(
            job=active,
            attach_id="keep",
            filename="keep.txt",
            content=b"keep",
            file="",
        )

        admin.retry_jobs(
            request,
            Job.objects.filter(pk__in=[inactive.pk, active.pk]),
        )

        inactive.refresh_from_db()
        active.refresh_from_db()
        self.assertIsNone(inactive.raw_output)
        self.assertFalse(
            JobAttachment.objects.filter(pk=inactive_attachment.pk).exists()
        )
        self.assertIsNotNone(active.processing_started_at)
        self.assertTrue(JobAttachment.objects.filter(pk=active_attachment.pk).exists())
        mock_chain.assert_called_once_with(inactive.pk)
        message = admin.message_user.call_args.args[1]
        self.assertIn("Reopened 1", message)
        self.assertIn("skipped 1", message)
        self.assertEqual(admin.message_user.call_args.kwargs["level"], messages.SUCCESS)

    @patch(
        "django_telegram_q2.telegram.admin._lock_subscriber_jobs",
        return_value={},
    )
    @patch("django_telegram_q2.telegram.admin.enqueue_ack_chain")
    def test_retry_jobs_skips_job_missing_from_lock(self, mock_chain, mock_lock):
        admin = JobAdmin(Job, AdminSite())
        request = MagicMock()
        admin.message_user = MagicMock()

        admin.retry_jobs(request, Job.objects.filter(pk=self.job.pk))

        mock_chain.assert_not_called()
        self.assertIn("skipped 1", admin.message_user.call_args.args[1])

    @patch(
        "django_telegram_q2.telegram.admin._lock_subscriber_jobs",
        return_value={},
    )
    @patch("django_telegram_q2.telegram.admin.enqueue_delivery")
    def test_retry_delivery_skips_job_missing_from_lock(
        self,
        mock_async,
        mock_lock,
    ):
        admin = JobAdmin(Job, AdminSite())
        request = MagicMock()
        admin.message_user = MagicMock()

        admin.retry_delivery_jobs(request, Job.objects.filter(pk=self.job.pk))

        mock_async.assert_not_called()
        self.assertIn("skipped 1", admin.message_user.call_args.args[1])

    @patch("django_telegram_q2.telegram.admin.enqueue_delivery")
    def test_retry_actions_with_empty_selection(self, mock_async):
        admin = JobAdmin(Job, AdminSite())
        admin.message_user = MagicMock()

        admin.retry_jobs(MagicMock(), Job.objects.none())
        admin.retry_delivery_jobs(MagicMock(), Job.objects.none())

        mock_async.assert_not_called()
        self.assertIn("Reopened 0", admin.message_user.call_args.args[1])

    def test_job_str(self):
        self.assertIn(str(self.job.pk), str(self.job))
        self.assertIn(self.job.bot.name, str(self.job))

    def test_intake_buffer_str(self):
        from django.utils import timezone

        from ..models import IntakeBuffer

        ts = int(timezone.now().timestamp())
        buffer = IntakeBuffer.objects.create(
            user_id=1,
            bot=self.job.bot,
            chat_id=100500,
            message_count=1,
            updates=[],
            last_message_ts=ts,
            last_received_at=timezone.now(),
        )
        self.assertIn(str(buffer.pk), str(buffer))
        self.assertIn(str(100500), str(buffer))
        self.assertIn(self.job.bot.name, str(buffer))


class JobAdminSearchTests(TestCase):
    """Admin search covers JSON input text and both error columns."""

    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="admin-search-bot",
            telegram_api_token="telegram-token",
        )
        cls.json_job = Job.objects.create(
            user_id=1,
            bot=cls.bot,
            chat_id=1,
            raw_input=[
                {
                    "update_id": 1,
                    "message": {
                        "message_id": 1,
                        "text": "Nested Report_Alpha content",
                    },
                }
            ],
        )
        cls.processing_job = Job.objects.create(
            user_id=1,
            bot=cls.bot,
            chat_id=2,
            raw_input=[],
            processing_error="processing_beta failed",
        )
        cls.delivery_job = Job.objects.create(
            user_id=1,
            bot=cls.bot,
            chat_id=3,
            raw_input=[],
            delivery_error="delivery_gamma failed",
        )
        cls.unicode_job = Job.objects.create(
            user_id=1,
            bot=cls.bot,
            chat_id=4,
            raw_input=[
                {
                    "update_id": 2,
                    "message": {
                        "message_id": 2,
                        "text": "Unicode ✅ content",
                    },
                }
            ],
        )

    def search(self, term: str) -> set[int]:
        admin = JobAdmin(Job, AdminSite())
        queryset = admin.get_queryset(MagicMock())
        results, _may_have_duplicates = admin.get_search_results(
            MagicMock(),
            queryset,
            term,
        )
        return set(results.values_list("pk", flat=True))

    def test_search_matches_json_input_content(self):
        self.assertEqual(self.search("Report_Alpha"), {self.json_job.pk})

    def test_search_is_case_insensitive_for_json_input(self):
        self.assertEqual(self.search("report_alpha"), {self.json_job.pk})

    def test_search_still_matches_processing_error(self):
        self.assertEqual(self.search("processing_beta"), {self.processing_job.pk})

    def test_search_still_matches_delivery_error(self):
        self.assertEqual(self.search("delivery_gamma"), {self.delivery_job.pk})

    def test_search_matches_unicode_json_input(self):
        self.assertEqual(self.search("✅"), {self.unicode_job.pk})

    def test_quoted_search_terms_are_unescaped(self):
        self.assertEqual(self.search('"Report_Alpha"'), {self.json_job.pk})

    def test_empty_search_keeps_the_full_queryset(self):
        self.assertEqual(
            self.search(""),
            {
                self.json_job.pk,
                self.processing_job.pk,
                self.delivery_job.pk,
                self.unicode_job.pk,
            },
        )

    def test_search_without_a_match_returns_nothing(self):
        self.assertEqual(self.search("absent_term"), set())


class JobAdminDeletionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="admin-delete-bot",
            telegram_api_token="telegram-token",
        )
        cls.user = get_user_model().objects.create_superuser(
            username="admin",
            email="admin@example.com",
            password="password",
        )

    def setUp(self):
        self.client.force_login(self.user)

    def _job(self) -> Job:
        return Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=123,
            raw_input=[],
        )

    def _delete_url(self, job: Job) -> str:
        return reverse("admin:telegram_job_delete", args=[job.pk])

    def test_admin_delete_job_removes_database_attachments(self):
        job = self._job()
        attachment = JobAttachment.objects.create(
            job=job,
            attach_id="db",
            filename="db.txt",
            content=b"database",
            file="",
        )

        response = self.client.post(self._delete_url(job), {"post": "yes"})

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Job.objects.filter(pk=job.pk).exists())
        self.assertFalse(JobAttachment.objects.filter(pk=attachment.pk).exists())

    @override_settings(TELEGRAM_ATTACHMENT_STORAGE_BACKEND="storage")
    def test_admin_delete_job_removes_storage_files_after_commit(self):
        job = self._job()
        attachment = JobAttachment(
            job=job,
            attach_id="storage",
            filename="storage.txt",
            content=None,
        )
        attachment.file.save("storage.txt", ContentFile(b"storage"), save=True)
        name = attachment.file.name

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self._delete_url(job), {"post": "yes"})

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Job.objects.filter(pk=job.pk).exists())
        self.assertFalse(JobAttachment.objects.filter(pk=attachment.pk).exists())
        self.assertFalse(get_attachment_storage().exists(name))


class JobAdminDeletePermissionTests(TestCase):
    """Deletion uses the standard Django Admin permission checks."""

    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="admin-delete-permission-bot",
            telegram_api_token="telegram-token",
        )
        cls.delete_permission = Permission.objects.get(
            content_type__app_label="telegram",
            codename="delete_job",
        )

    def _user(self, username: str, *, can_delete: bool):
        user = get_user_model().objects.create_user(
            username=username,
            password="password",
            is_staff=True,
        )
        if can_delete:
            user.user_permissions.add(self.delete_permission)
        return user

    def _job(self) -> Job:
        return Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=123,
            raw_input=[],
        )

    def _delete_url(self, job: Job) -> str:
        return reverse("admin:telegram_job_delete", args=[job.pk])

    def test_staff_user_with_delete_permission_can_delete_job(self):
        self.client.force_login(self._user("job-deleter", can_delete=True))
        job = self._job()

        response = self.client.post(self._delete_url(job), {"post": "yes"})

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Job.objects.filter(pk=job.pk).exists())

    def test_staff_user_without_delete_permission_cannot_delete_job(self):
        self.client.force_login(self._user("job-viewer", can_delete=False))
        job = self._job()

        response = self.client.post(self._delete_url(job), {"post": "yes"})

        self.assertEqual(response.status_code, 403)
        self.assertTrue(Job.objects.filter(pk=job.pk).exists())
