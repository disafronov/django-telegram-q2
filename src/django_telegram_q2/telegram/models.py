import os
import secrets
from datetime import datetime
from typing import Any

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

from ..common.fields import EncryptedCharField
from .storage import get_attachment_storage, get_attachment_storage_alias


def generate_webhook_secret() -> str:
    """Generate a 32-char hex string for X-Telegram-Bot-Api-Secret-Token."""
    return secrets.token_hex(16)


class JobQuerySet(models.QuerySet["Job"]):
    """QuerySet methods for Job pipeline state queries."""

    def stale_processing(self, cutoff: datetime) -> "JobQuerySet":
        """Processing started but not finished — candidates for re-queue."""
        return self.filter(
            processing_started_at__lt=cutoff,
            processing_finished_at__isnull=True,
            processing_error__isnull=True,
        )

    def stale_delivery(self, cutoff: datetime) -> "JobQuerySet":
        """Delivery started but not finished — candidates for re-queue.

        A recorded ``delivery_error`` does not make a claim terminal: a retry
        attempt can crash while the error from the previous temporary failure
        is still stored, and that claim must still be released.
        """
        return self.filter(
            delivery_started_at__lt=cutoff,
            delivery_finished_at__isnull=True,
        )

    def ready_for_processing(self) -> "JobQuerySet":
        """Jobs waiting for processing (never started, no processing error)."""
        return self.filter(
            processing_started_at__isnull=True,
            processing_finished_at__isnull=True,
            processing_error__isnull=True,
        )

    def ready_for_delivery(self, at: datetime | None = None) -> "JobQuerySet":
        """Jobs with processing output ready to be sent to the user.

        A Job whose next delivery attempt is scheduled in the future is not
        ready, so scheduled retries, poll-driven delivery, and stale recovery
        all observe the same availability rule.
        """
        now = at or timezone.now()
        return (
            self.filter(
                processing_finished_at__isnull=False,
                delivery_started_at__isnull=True,
                delivery_finished_at__isnull=True,
            )
            .filter(
                models.Q(delivery_next_retry_at__isnull=True)
                | models.Q(delivery_next_retry_at__lte=now)
            )
            .exclude(raw_output__isnull=True, processing_error__isnull=True)
        )


class Bot(models.Model):
    """Telegram endpoint / transport identity."""

    name = models.CharField(max_length=255, unique=True)
    telegram_api_token = EncryptedCharField(max_length=512)

    webhook_secret = EncryptedCharField(
        max_length=64,
        default=generate_webhook_secret,
    )

    enabled = models.BooleanField(default=True)
    telegram_update_offset = models.IntegerField(default=0)
    webhook_enabled_at = models.DateTimeField(null=True, blank=True)
    webhook_disabled_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Bot"
        verbose_name_plural = "Bots"
        app_label = "telegram"
        db_table = "telegram_bot"

    def __str__(self) -> str:
        return self.name

    def rotate_webhook_secret(self) -> None:
        """Generate a new webhook_secret and invalidate current webhook registration."""
        type(self).objects.filter(pk=self.pk).update(
            webhook_secret=generate_webhook_secret(),
            webhook_enabled_at=None,
        )


class TelegramUpdateReceipt(models.Model):
    """Durable idempotency receipt for an update accepted from Telegram."""

    bot = models.ForeignKey(Bot, on_delete=models.CASCADE)
    update_id = models.BigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Telegram Update Receipt"
        verbose_name_plural = "Telegram Update Receipts"
        app_label = "telegram"
        db_table = "telegram_updatereceipt"
        constraints = [
            models.UniqueConstraint(
                fields=["bot", "update_id"],
                name="tg_uniq_update_receipt_per_bot",
            ),
        ]


class Job(models.Model):
    """A single pipeline execution artifact — from Telegram message to response."""

    bot = models.ForeignKey(Bot, on_delete=models.PROTECT)
    reply_target = models.TextField()
    reply_to_message_id = models.PositiveBigIntegerField(null=True, blank=True)
    # JSON-compatible aiogram Update payloads, in the order they were accepted.
    raw_input = models.JSONField(default=list)
    # JSON list of serialized aiogram TelegramMethod payloads; [] is success.
    raw_output = models.JSONField(null=True, blank=True)
    delivery_cursor = models.PositiveIntegerField(default=0)
    # Failed delivery attempts recorded for the operation at delivery_cursor.
    # Reset by a confirmed operation, a manual retry, or a new processing
    # result; a terminal failure keeps the value for the admin.
    delivery_attempt_count = models.PositiveIntegerField(default=0)
    # Earliest time the next delivery attempt may run; NULL means no retry is
    # scheduled. ready_for_delivery() enforces it for every selection path.
    delivery_next_retry_at = models.DateTimeField(null=True, blank=True)
    processing_error = models.TextField(null=True, blank=True)
    delivery_error = models.TextField(null=True, blank=True)

    processing_started_at = models.DateTimeField(null=True, blank=True)
    processing_finished_at = models.DateTimeField(null=True, blank=True)
    delivery_started_at = models.DateTimeField(null=True, blank=True)
    delivery_finished_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = JobQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Job"
        verbose_name_plural = "Jobs"
        app_label = "telegram"
        db_table = "telegram_job"
        indexes = [
            models.Index(
                fields=["created_at", "id"],
                name="tg_job_ready_processing_idx",
                condition=models.Q(
                    processing_started_at__isnull=True,
                    processing_finished_at__isnull=True,
                    processing_error__isnull=True,
                ),
            ),
            models.Index(
                fields=["processing_started_at"],
                name="tg_job_stale_processing_idx",
                condition=models.Q(
                    processing_started_at__isnull=False,
                    processing_finished_at__isnull=True,
                    processing_error__isnull=True,
                ),
            ),
            models.Index(
                fields=["delivery_started_at"],
                name="tg_job_stale_delivery_idx",
                condition=models.Q(
                    delivery_started_at__isnull=False,
                    delivery_finished_at__isnull=True,
                ),
            ),
            models.Index(
                fields=["processing_finished_at", "id"],
                name="tg_job_ready_delivery_idx",
                condition=models.Q(
                    processing_finished_at__isnull=False,
                    delivery_started_at__isnull=True,
                    delivery_finished_at__isnull=True,
                )
                & (
                    models.Q(raw_output__isnull=False)
                    | models.Q(processing_error__isnull=False)
                ),
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(raw_output__isnull=True)
                    | models.Q(processing_finished_at__isnull=False)
                ),
                name="tg_job_raw_output_requires_processing_finished",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(processing_finished_at__isnull=True)
                    | models.Q(raw_output__isnull=False)
                    | models.Q(processing_error__isnull=False)
                ),
                name="tg_job_processing_finished_requires_result_or_error",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(processing_finished_at__isnull=True)
                    | models.Q(processing_started_at__isnull=False)
                ),
                name="tg_job_processing_finished_requires_started",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(delivery_started_at__isnull=True)
                    | (
                        models.Q(processing_finished_at__isnull=False)
                        & (
                            models.Q(raw_output__isnull=False)
                            | models.Q(processing_error__isnull=False)
                        )
                    )
                ),
                name="tg_job_delivery_started_requires_output",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(delivery_finished_at__isnull=True)
                    | models.Q(delivery_started_at__isnull=False)
                ),
                name="tg_job_delivery_finished_requires_started",
            ),
        ]

    def __str__(self) -> str:
        return f"Job #{self.pk} [{self.bot.name}]"


def attachment_upload_path(instance: "JobAttachment", filename: str) -> str:
    """Build a storage path scoped to the job and attachment identifier."""
    safe_filename = os.path.basename(filename) or instance.attach_id
    safe_id = instance.attach_id.replace("/", "_").replace("\\", "_")
    return f"telegram-attachments/{instance.job_id}/{safe_id}/{safe_filename}"


class JobAttachment(models.Model):
    """A binary aiogram InputFile referenced by an ``attach://`` name."""

    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="attachments")
    attach_id = models.CharField(max_length=255)
    filename = models.CharField(max_length=255, blank=True)
    content = models.BinaryField(null=True, blank=True)
    file = models.FileField(
        upload_to=attachment_upload_path,
        storage=get_attachment_storage,
        max_length=255,
        blank=True,
        default="",
    )
    # Alias from settings.STORAGES used to write an external file. Reading and
    # deleting the file must use this saved alias, not the current setting.
    storage_alias = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Job Attachment"
        verbose_name_plural = "Job Attachments"
        app_label = "telegram"
        db_table = "telegram_jobattachment"
        constraints = [
            models.UniqueConstraint(
                fields=["job", "attach_id"],
                name="tg_uniq_attachment_per_job",
            ),
            models.CheckConstraint(
                condition=(
                    (
                        models.Q(content__isnull=False)
                        & models.Q(file="")
                        & models.Q(storage_alias="")
                    )
                    | (
                        models.Q(content__isnull=True)
                        & ~models.Q(file="")
                        & ~models.Q(storage_alias="")
                    )
                ),
                name="tg_attachment_exactly_one_storage",
            ),
        ]

    def __str__(self) -> str:
        return f"Attachment {self.attach_id} for job #{self.job_id}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Record the write alias before an external file is first saved."""
        if self.file and not self.storage_alias:
            self.storage_alias = get_attachment_storage_alias()
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = [*update_fields, "storage_alias"]
        super().save(*args, **kwargs)

    def clean(self) -> None:
        """Require exactly one payload and a saved alias for external files."""
        super().clean()
        if self.content is not None:
            if self.file or self.storage_alias:
                raise ValidationError(
                    "Database attachments must not have a file or storage alias."
                )
        elif not self.file or not self.storage_alias:
            raise ValidationError(
                "Storage attachments require both a file and a storage alias."
            )


class IntakeBuffer(models.Model):
    """Mutable accumulator for consecutive Telegram messages before Job creation."""

    bot = models.ForeignKey(Bot, on_delete=models.CASCADE)
    chat_id = models.CharField(max_length=255)
    reply_to_message_id = models.PositiveBigIntegerField(null=True, blank=True)
    # JSON-compatible aiogram Update payloads, in arrival order.
    updates = models.JSONField(default=list)
    message_count = models.PositiveIntegerField(default=1)
    last_message_ts = models.PositiveBigIntegerField()
    last_received_at = models.DateTimeField()
    flushed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Intake Buffer"
        verbose_name_plural = "Intake Buffers"
        app_label = "telegram"
        db_table = "telegram_intakebuffer"
        constraints = [
            models.UniqueConstraint(
                fields=["bot", "chat_id"],
                condition=Q(flushed_at__isnull=True),
                name="tg_uniq_open_intake_buffer_per_bot_chat",
            ),
        ]

    def __str__(self) -> str:
        return f"IntakeBuffer #{self.pk} [{self.bot.name}] #{self.chat_id}"
