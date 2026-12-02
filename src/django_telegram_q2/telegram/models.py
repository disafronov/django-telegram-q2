import os
import secrets
from datetime import datetime, timedelta
from typing import Any

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from ..common.fields import EncryptedCharField
from .storage import get_attachment_storage, get_attachment_storage_alias


def generate_webhook_secret() -> str:
    """Generate a 32-char hex string for X-Telegram-Bot-Api-Secret-Token."""
    return secrets.token_hex(16)


def _earlier_job_exists(stage_incomplete: Q) -> Exists:
    """Return an ``Exists`` subquery for an earlier Job of the same subscriber.

    "Earlier" follows the ordering every pipeline list uses: ``created_at``
    first and ``id`` as the tie-breaker for Jobs created in the same instant.
    ``stage_incomplete`` selects Jobs whose relevant stage has not finished.
    """
    earlier = (
        Job.objects.filter(
            bot_id=OuterRef("bot_id"),
            chat_id=OuterRef("chat_id"),
            user_id=OuterRef("user_id"),
        )
        .filter(stage_incomplete)
        .filter(
            Q(created_at__lt=OuterRef("created_at"))
            | Q(created_at=OuterRef("created_at"), id__lt=OuterRef("id"))
        )
    )
    return Exists(earlier)


def _active_stage_claim(started_field: str, finished_field: str) -> Exists:
    """Return an ``Exists`` subquery for any other Job claimed for a stage.

    Normally the FIFO check already prevents two Jobs of one subscriber from
    running the same stage. The extra check also covers admin retries that
    reopen a historical Job while a later Job of the same subscriber is
    already claimed, so a stage is never executed twice in parallel.
    """
    claims = Job.objects.filter(
        bot_id=OuterRef("bot_id"),
        chat_id=OuterRef("chat_id"),
        user_id=OuterRef("user_id"),
        **{f"{started_field}__isnull": False, f"{finished_field}__isnull": True},
    ).exclude(pk=OuterRef("pk"))
    return Exists(claims)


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

    def processing_queue_head(self) -> "JobQuerySet":
        """Jobs at the head of their subscriber's processing queue.

        A Job is at the head when it has not been processed yet, every earlier
        Job of the same subscriber has finished processing, and no other Job of
        that subscriber holds an active processing claim. This is the FIFO
        shape shared by the ACK and the processing stages.
        """
        return (
            self.filter(
                processing_started_at__isnull=True,
                processing_finished_at__isnull=True,
                processing_error__isnull=True,
            )
            .filter(
                ~_earlier_job_exists(
                    Q(
                        processing_finished_at__isnull=True,
                        processing_error__isnull=True,
                    )
                )
            )
            .filter(
                ~_active_stage_claim(
                    "processing_started_at",
                    "processing_finished_at",
                )
            )
        )

    def ready_for_processing(self) -> "JobQuerySet":
        """Jobs waiting for processing, in per-subscriber FIFO order.

        A Job is ready only when its ACK attempt is finished, every earlier
        Job of the same subscriber has finished processing, and no other Job
        of that subscriber holds an active processing claim. The ACK condition
        is persistent: it holds for direct, poll, FIFO hand-off, stale
        recovery, and admin replay paths alike, not only for the Q2 chain that
        normally runs the ACK first.
        """
        return self.processing_queue_head().filter(ack_finished_at__isnull=False)

    def awaiting_ack(self) -> "JobQuerySet":
        """Jobs at their subscriber's processing head whose ACK never ran.

        Used by the periodic processing poll to re-plan a lost ACK → processing
        chain. Only the queue head is returned: a later Job cannot be processed
        before the head anyway, and limiting the result keeps recovery from
        enqueueing one duplicate chain per pending Job on every poll.
        """
        return self.processing_queue_head().filter(ack_finished_at__isnull=True)

    def awaiting_ack_cleanup(self) -> "JobQuerySet":
        """Jobs at their subscriber's delivery head whose cleanup never ran.

        Used by the periodic delivery poll to re-plan a lost
        ``ACK cleanup -> Delivery`` chain. Only the delivery head is returned:
        it is the next Job that can be delivered, so a lost cleanup of a later
        Job is recovered when it reaches the head, and the poll does not
        enqueue one duplicate chain per pending Job on every cycle.
        """
        return self.filter(
            processing_finished_at__isnull=False,
            ack_cleanup_finished_at__isnull=True,
            delivery_started_at__isnull=True,
        ).filter(~_earlier_job_exists(Q(delivery_finished_at__isnull=True)))

    def ready_for_delivery(self, at: datetime | None = None) -> "JobQuerySet":
        """Jobs with processing output ready to be sent to the user.

        A Job is ready only when its ACK cleanup attempt is finished, every
        earlier Job of the same subscriber has finished delivery, and no other
        Job of that subscriber holds an active delivery claim. The cleanup
        condition is persistent: delivery never starts before the service
        reaction was removed, whatever order Q2 runs the chain in.

        A Job whose next delivery attempt is scheduled in the future is not
        ready, so scheduled retries, poll-driven delivery, and stale recovery
        all observe the same availability rule.

        A terminal delivery failure marks the delivery stage finished and
        therefore does not block later Jobs. A temporary failure keeps the
        stage unfinished and does block them.
        """
        now = at or timezone.now()
        return (
            self.filter(
                processing_finished_at__isnull=False,
                ack_cleanup_finished_at__isnull=False,
                delivery_started_at__isnull=True,
                delivery_finished_at__isnull=True,
            )
            .filter(
                Q(delivery_next_retry_at__isnull=True)
                | Q(delivery_next_retry_at__lte=now)
            )
            .filter(~_earlier_job_exists(Q(delivery_finished_at__isnull=True)))
            .filter(
                ~_active_stage_claim(
                    "delivery_started_at",
                    "delivery_finished_at",
                )
            )
        )


class Bot(models.Model):
    """Telegram endpoint / transport identity."""

    name = models.CharField(max_length=255, unique=True)
    telegram_api_token = EncryptedCharField(max_length=512)

    webhook_secret = EncryptedCharField(
        max_length=64,
        default=generate_webhook_secret,
    )

    # Native Telegram identifier of the bot this record is bound to, as
    # reported by ``getMe``. It stays NULL until the first successful identity
    # fetch: nothing is derived from a token before Telegram confirmed it. Once
    # set, the record never moves to another Telegram bot; only the token may be
    # rotated for the same one.
    telegram_bot_id = models.PositiveBigIntegerField(null=True, blank=True)
    # Telegram usernames of this bot as reported by ``getMe``: the main
    # username followed by the active ones, in the order the SDK returns them.
    # Empty until the current token was confirmed, which blocks event intake: a
    # command naming a bot cannot be matched without it, and neither intake nor
    # Telegram calls may use a token that a change invalidated.
    telegram_usernames = models.JSONField(default=list, blank=True)

    # Seconds consecutive plain messages of one subscriber are grouped into a
    # single Job. Zero means every accepted Update becomes its own Job
    # immediately: no buffer is kept open and no delayed flush is scheduled.
    intake_debounce_seconds = models.PositiveIntegerField(default=0)
    # Emoji of the service ACK reaction Telegram sets on the source message.
    # Empty disables the reaction; the ACK attempt still finishes and keeps its
    # place in the Job lifecycle.
    ack_reaction = models.CharField(max_length=64, blank=True, default="")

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

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Drop stored usernames when the API token changes.

        Usernames belong to the bot the token authenticates. Replacing the
        token invalidates them, so intake stops until ``telegram_setup``
        fetches the identity of the new bot. Saving without the token in
        ``update_fields`` cannot change it, so the extra lookup is skipped.
        """
        update_fields = kwargs.get("update_fields")
        if self.pk is not None and (
            update_fields is None or "telegram_api_token" in update_fields
        ):
            previous = (
                type(self)
                .objects.filter(pk=self.pk)
                .values_list("telegram_api_token", flat=True)
                .first()
            )
            if previous is not None and previous != self.telegram_api_token:
                self.telegram_usernames = []
                if update_fields is not None:
                    kwargs["update_fields"] = [*update_fields, "telegram_usernames"]
        super().save(*args, **kwargs)

    @property
    def credentials_confirmed(self) -> bool:
        """Whether the current token is confirmed for this Telegram bot.

        Confirmation needs both halves of the ``getMe`` result: the Telegram
        bot id, which binds the record to one bot, and a non-empty username
        list, which commands are matched against. Neither value is derived
        from the token, and ``save()`` clears the usernames when the token
        changes, so a record missing either half has no identity yet. Only an
        identity fetch may run for such a bot; intake, ACK, delivery, polling,
        and webhook changes must wait until ``getMe`` confirms it.
        """
        return self.telegram_bot_id is not None and bool(self.telegram_usernames)

    @classmethod
    def confirmed_credentials_q(cls, prefix: str = "") -> Q:
        """Return the ORM form of :attr:`credentials_confirmed`.

        ``prefix`` names the relation to the Bot (``"bot__"`` from a Job), so
        queries apply exactly the same rule as the Python property instead of
        approximating it.
        """
        return Q(**{f"{prefix}telegram_bot_id__isnull": False}) & ~Q(
            **{f"{prefix}telegram_usernames": []}
        )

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
    """A single pipeline execution artifact — from Telegram message to response.

    ``(bot_id, chat_id, user_id)`` identifies the subscriber whose Jobs share
    the two FIFO sequences: processing and delivery. ``chat_id`` keeps the
    native Telegram value, which is negative for groups and channels.
    """

    bot = models.ForeignKey(Bot, on_delete=models.PROTECT)
    # Native Telegram chat identifier (negative for groups and channels).
    chat_id = models.BigIntegerField()
    # Native Telegram sender identifier; part of the subscriber key.
    user_id = models.PositiveBigIntegerField()
    # Last accepted message in the chat; the reply target for the response.
    message_id = models.PositiveBigIntegerField(null=True, blank=True)
    # JSON-compatible aiogram Update payloads, in the order they were accepted.
    raw_input = models.JSONField(default=list)
    # JSON list of serialized aiogram TelegramMethod payloads that still have
    # to be delivered, in order. NULL only while processing has not finished;
    # a finished Job always stores a list, possibly empty. A processing error
    # persists the error message, so delivery is one cursor-tracked sequence in
    # both cases. The service reaction removal is not part of this list: it is
    # a separate cleanup attempt that runs before delivery.
    raw_output = models.JSONField(null=True, blank=True)
    delivery_cursor = models.PositiveIntegerField(default=0)
    # Failed delivery attempts for the operation at delivery_cursor, including
    # the attempt that ended as terminal. Reset by a confirmed operation, a
    # manual retry, or a new processing result.
    delivery_attempt_count = models.PositiveIntegerField(default=0)
    # Earliest time the next delivery attempt may run; NULL means no retry is
    # scheduled. ready_for_delivery() enforces it for every selection path.
    delivery_next_retry_at = models.DateTimeField(null=True, blank=True)
    # Sanitized processing failure. Delivery is driven by raw_output; this
    # field remains the explanation shown in the admin and the stored result
    # of the processing stage.
    processing_error = models.TextField(null=True, blank=True)
    delivery_error = models.TextField(null=True, blank=True)

    # Completion of the ACK attempt, whatever its outcome: the reaction was
    # set, Telegram returned an error, ACK is disabled, or the Job has no
    # message to react to. Processing requires a finished ACK attempt; the
    # attempt itself is auxiliary and never gates the business result.
    ack_finished_at = models.DateTimeField(null=True, blank=True)
    # The reaction this Job's ACK attempt actually set, or empty when none was
    # set. It snapshots the Bot setting at ACK time, so changing or clearing
    # the Bot reaction later cannot make cleanup remove a reaction the package
    # never set, nor skip the removal of one it did set.
    ack_reaction = models.CharField(max_length=64, blank=True, default="")
    # Completion of the ACK cleanup attempt, whatever its outcome: the removal
    # was sent, Telegram returned an error, ACK had set no reaction, or the Job
    # has no message to clean. Delivery requires a finished cleanup attempt;
    # the attempt itself is auxiliary and never gates the business result.
    ack_cleanup_finished_at = models.DateTimeField(null=True, blank=True)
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
                    ack_finished_at__isnull=False,
                    processing_started_at__isnull=True,
                    processing_finished_at__isnull=True,
                    processing_error__isnull=True,
                ),
            ),
            # The recovery poll looks for queue heads whose ACK never
            # finished; the ready-processing index above cannot serve that
            # query because its condition requires the opposite ACK state.
            models.Index(
                fields=["created_at", "id"],
                name="tg_job_awaiting_ack_idx",
                condition=models.Q(
                    ack_finished_at__isnull=True,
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
            # A finished processing stage always has a persisted output
            # (enforced by tg_job_processing_finished_requires_output), so the
            # index condition needs no output or error alternative.
            models.Index(
                fields=["created_at", "id"],
                name="tg_job_ready_delivery_idx",
                condition=models.Q(
                    processing_finished_at__isnull=False,
                    ack_cleanup_finished_at__isnull=False,
                    delivery_started_at__isnull=True,
                    delivery_finished_at__isnull=True,
                ),
            ),
            # The delivery poll recovers a lost cleanup chain for the delivery
            # head of each subscriber. The FIFO condition uses the delivery
            # index below; this one limits the outer scan to pending cleanups.
            models.Index(
                fields=["bot", "chat_id", "user_id", "created_at", "id"],
                name="tg_job_awaiting_cleanup_idx",
                condition=models.Q(
                    processing_finished_at__isnull=False,
                    ack_cleanup_finished_at__isnull=True,
                    delivery_started_at__isnull=True,
                ),
            ),
            # Per-subscriber FIFO checks look for earlier unfinished Jobs of
            # (bot, chat, user) ordered by (created_at, id). The partial
            # condition keeps only rows that can still block a later Job.
            models.Index(
                fields=["bot", "chat_id", "user_id", "created_at", "id"],
                name="tg_job_fifo_processing_idx",
                condition=models.Q(
                    processing_finished_at__isnull=True,
                    processing_error__isnull=True,
                ),
            ),
            models.Index(
                fields=["bot", "chat_id", "user_id", "created_at", "id"],
                name="tg_job_fifo_delivery_idx",
                condition=models.Q(delivery_finished_at__isnull=True),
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
            # A finished processing stage always leaves a delivery sequence,
            # successful or not. An empty list is a valid sequence; NULL is
            # not. processing_error is only the explanation of a failure.
            models.CheckConstraint(
                condition=(
                    models.Q(processing_finished_at__isnull=True)
                    | models.Q(raw_output__isnull=False)
                ),
                name="tg_job_processing_finished_requires_output",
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
                        & models.Q(raw_output__isnull=False)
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
            # Cleanup is an attempt after processing, never before it. The
            # stage can finish without a Telegram call (disabled ACK, no
            # message, no service reaction) but never without a finished
            # processing stage.
            models.CheckConstraint(
                condition=(
                    models.Q(ack_cleanup_finished_at__isnull=True)
                    | models.Q(processing_finished_at__isnull=False)
                ),
                name="tg_job_ack_cleanup_requires_processing_finished",
            ),
            # Delivery must never start before the cleanup attempt finished.
            # This is the persistent guarantee behind the readiness predicate:
            # a reordered, duplicated, or late Q2 task cannot claim delivery
            # while the service reaction is still pending removal.
            models.CheckConstraint(
                condition=(
                    models.Q(delivery_started_at__isnull=True)
                    | models.Q(ack_cleanup_finished_at__isnull=False)
                ),
                name="tg_job_delivery_started_requires_ack_cleanup",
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
    """Mutable accumulator for consecutive Telegram messages before Job creation.

    Buffers are scoped to one subscriber — ``(bot_id, chat_id, user_id)`` — so
    messages from different users of the same group chat never share a Job.
    """

    bot = models.ForeignKey(Bot, on_delete=models.CASCADE)
    # Native Telegram chat identifier (negative for groups and channels).
    chat_id = models.BigIntegerField()
    # Native Telegram sender identifier; part of the subscriber key.
    user_id = models.PositiveBigIntegerField()
    # Message identifier of the most recently appended update.
    message_id = models.PositiveBigIntegerField(null=True, blank=True)
    # JSON-compatible aiogram Update payloads, in arrival order.
    updates = models.JSONField(default=list)
    message_count = models.PositiveIntegerField(default=1)
    # Telegram message time of the most recently appended update. It is kept
    # for observability and never decides a debounce boundary: delayed delivery
    # must not close a buffer early.
    last_message_ts = models.PositiveBigIntegerField()
    # Local acceptance time, recorded under the subscriber's buffer lock. It
    # is the single source of the grouping boundary, the delayed flush
    # schedule, and flush readiness.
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
                fields=["bot", "chat_id", "user_id"],
                condition=Q(flushed_at__isnull=True),
                name="tg_uniq_open_intake_buffer_per_subscriber",
            ),
        ]

    def __str__(self) -> str:
        return f"IntakeBuffer #{self.pk} [{self.bot.name}] #{self.chat_id}"

    def is_due(self, now: datetime) -> bool:
        """Return whether the owning bot's silence window has elapsed.

        ``last_received_at`` is the single source of the boundary: intake
        compares the same value, and the flush tasks ask this method after they
        locked the row and re-read its current value. The Telegram message
        timestamp is informational only, so a delayed event cannot close a
        buffer early. The bot's configuration is read from the related row, so
        a settings change applies to an already open buffer without losing its
        events.
        """
        deadline = self.last_received_at + timedelta(
            seconds=self.bot.intake_debounce_seconds
        )
        return now >= deadline
