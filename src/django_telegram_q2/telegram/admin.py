import json
from typing import Any

from django.contrib import admin, messages
from django.db import transaction
from django.db.models import Q, QuerySet, TextField
from django.db.models.functions import Cast
from django.http import HttpRequest
from django.utils import timezone
from django.utils.text import Truncator, smart_split, unescape_string_literal
from django.utils.translation import ngettext

from ..common.admin import CHANGES_FIELDSET, AdminModelForm
from .models import Bot, Job, JobAttachment
from .tasks import enqueue_ack_chain, enqueue_delivery

JOB_PREVIEW_LENGTH = 80


def preview_text(value: str | None) -> str:
    if not value:
        return ""
    return Truncator(value).chars(JOB_PREVIEW_LENGTH)


def _json_text_variants(term: str) -> tuple[str, ...]:
    """Return the literal and JSON-escaped spellings of a search term.

    Django's SQLite JSONField stores values with ``ensure_ascii=True``, so
    non-ASCII text is kept as ``\\uXXXX`` escapes, while PostgreSQL JSONB casts
    to text without escaping. Searching both spellings keeps admin search
    behaviour equivalent on the two supported backends.
    """
    escaped = json.dumps(term, ensure_ascii=True)[1:-1]
    if escaped == term:
        return (term,)
    return (term, escaped)


def _subscribers(pks: list[int]) -> set[tuple[int, int, int]]:
    """Return the subscriber keys of the selected Jobs."""
    if not pks:
        return set()
    return set(
        Job.objects.filter(pk__in=pks).values_list("bot_id", "chat_id", "user_id")
    )


def _lock_subscriber_jobs(
    subscribers: set[tuple[int, int, int]],
) -> dict[int, Job]:
    """Lock every Job of the given subscribers and return them by pk.

    Locking the whole subscriber sequence serializes an admin reset with
    concurrent stage claims and Job creation, so the state checked under the
    lock cannot change before the reset commits. The newest Job is locked
    again after the first snapshot: Job creation takes that lock too, so no
    new Job can appear for the subscriber while the admin transaction runs.
    """
    if not subscribers:
        return {}

    condition = Q()
    for bot_id, chat_id, user_id in subscribers:
        condition |= Q(bot_id=bot_id, chat_id=chat_id, user_id=user_id)

    locked = {
        job.pk: job
        for job in Job.objects.select_for_update(of=("self",))
        .filter(condition)
        .order_by("created_at", "id")
    }

    for bot_id, chat_id, user_id in sorted(subscribers):
        Job.objects.select_for_update(of=("self",)).filter(
            bot_id=bot_id,
            chat_id=chat_id,
            user_id=user_id,
        ).order_by("-created_at", "-id").values_list("pk", flat=True).first()

    return locked


def _stage_is_active(
    job: Job,
    *,
    processing: bool,
    delivery: bool,
) -> bool:
    """Return whether a requested stage still holds an open claim.

    ``*_started_at`` without ``*_finished_at`` means the stage is claimed (or
    crashed and not yet recovered as stale). Resetting such a Job would erase
    a running claim and let a second worker start the same stage.
    """
    if (
        processing
        and job.processing_started_at is not None
        and job.processing_finished_at is None
    ):
        return True
    if (
        delivery
        and job.delivery_started_at is not None
        and job.delivery_finished_at is None
    ):
        return True
    return False


class BotAdminForm(AdminModelForm):
    masked_fields = ("telegram_api_token",)

    class Meta:
        model = Bot
        exclude = ("webhook_secret",)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)


@admin.register(Bot)
class BotAdmin(admin.ModelAdmin):
    form = BotAdminForm
    fieldsets = (  # type: ignore[assignment]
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
                ),
            },
        ),
        (
            "Webhook",
            {
                "fields": (
                    "webhook_enabled_at",
                    "webhook_disabled_at",
                ),
            },
        ),
        CHANGES_FIELDSET,
    )
    readonly_fields = (
        "webhook_enabled_at",
        "webhook_disabled_at",
        "telegram_update_offset",
        "telegram_bot_id",
        "telegram_usernames",
        "updated_at",
        "created_at",
    )
    list_display = (
        "name",
        "enabled",
        "telegram_update_offset",
        "webhook_enabled_at",
        "webhook_disabled_at",
        "updated_at",
    )
    list_select_related = ()
    search_fields = ["name"]
    actions = ["rotate_webhook_secret"]

    @admin.action(description="Rotate webhook secret for selected bots")
    def rotate_webhook_secret(
        self,
        request: Any,
        queryset: Any,
    ) -> None:
        """Regenerate webhook_secret and invalidate webhook registration."""
        count = 0
        for bot in queryset:
            bot.rotate_webhook_secret()
            count += 1
        self.message_user(
            request,
            ngettext(
                "Rotated webhook secret for %d bot",
                "Rotated webhook secret for %d bots",
                count,
            )
            % count,
            messages.SUCCESS,
        )


@admin.register(Job)
class JobAdmin(admin.ModelAdmin):
    actions = ("retry_jobs", "retry_delivery_jobs")
    list_display = (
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
    )
    list_select_related = ["bot"]
    # ``raw_input`` is a JSONField, so its text content is not a concrete
    # searchable column. Cast it to text in the queryset and search that
    # annotation; this works on both PostgreSQL (JSONB -> text) and SQLite
    # (JSON is stored as text) without a new field, index, or dependency.
    search_fields = ["raw_input_text", "processing_error", "delivery_error"]
    list_filter = (
        "created_at",
        "ack_cleanup_finished_at",
        "processing_started_at",
        "processing_finished_at",
        "delivery_started_at",
        "delivery_finished_at",
    )
    fieldsets = (  # type: ignore[assignment]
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
                ),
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
                ),
            },
        ),
        CHANGES_FIELDSET,
    )
    readonly_fields = (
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
    )

    def get_search_results(
        self,
        request: HttpRequest,
        queryset: QuerySet[Job],
        search_term: str,
    ) -> tuple[QuerySet[Job], bool]:
        """Search JSON text and both error columns with admin term rules.

        Django's default search uses one lookup per field. The JSON annotation
        needs two lookups per term: the literal spelling and the ASCII-escaped
        spelling that SQLite stores. The search is local to the Job row, so it
        cannot introduce duplicates.
        """
        if not search_term:
            return queryset, False

        # Annotate only for a search, so the normal changelist does not cast
        # the JSON column on every page load.
        queryset = queryset.annotate(
            raw_input_text=Cast("raw_input", output_field=TextField())
        )
        term_queries = []
        for bit in smart_split(search_term):
            if bit.startswith(('"', "'")) and bit[0] == bit[-1]:
                bit = unescape_string_literal(bit)
            condition = Q()
            for field in self.get_search_fields(request):
                if field == "raw_input_text":
                    for variant in _json_text_variants(bit):
                        condition |= Q(raw_input_text__icontains=variant)
                else:
                    condition |= Q(**{f"{field}__icontains": bit})
            term_queries.append(condition)
        return queryset.filter(*term_queries), False

    @admin.display(ordering="raw_input")
    def raw_input_preview(self, obj: Job) -> str:
        if not obj.raw_input:
            return ""
        return preview_text(json.dumps(obj.raw_input, ensure_ascii=False))

    @admin.display(ordering="raw_output")
    def raw_output_preview(self, obj: Job) -> str:
        if not obj.raw_output:
            return ""
        return preview_text(json.dumps(obj.raw_output, ensure_ascii=False))

    @admin.display(ordering="processing_error")
    def processing_error_preview(self, obj: Job) -> str:
        return preview_text(obj.processing_error)

    @admin.display(ordering="delivery_error")
    def delivery_error_preview(self, obj: Job) -> str:
        return preview_text(obj.delivery_error)

    @admin.action(description="Retry selected jobs")
    def retry_jobs(
        self,
        request: HttpRequest,
        queryset: QuerySet[Job],
    ) -> None:
        """Reopen selected Jobs for processing without bypassing FIFO.

        The subscriber's whole Job sequence is locked while each Job is
        checked and reset, so a concurrent claim cannot commit between the
        check and the update. A Job with an active processing or delivery
        claim is skipped, and its attachments are kept. Q2 tasks are enqueued
        only for reopened Jobs; the readiness predicate still admits only the
        earliest reopened Job of each subscriber.

        Reopening a historical Job whose later Jobs already finished does not
        reorder those Jobs: they stay finished, and only later unfinished Jobs
        wait for it.

        ``ack_finished_at``, ``ack_reaction``, and
        ``ack_cleanup_finished_at`` are reset as well, and the queued chain runs
        the ACK attempt before processing, so a replayed Job goes through the
        same ACK → processing → ACK cleanup lifecycle as a new one. Because the
        subscriber sequence is locked, the reset waits for an active cleanup
        transaction and cannot race it. Delivery retries leave both ACK states
        alone: they never re-run processing or re-add the reaction.
        """
        pks = list(queryset.values_list("pk", flat=True))
        reopen_pks: list[int] = []
        skipped = 0
        reopened = 0
        with transaction.atomic():
            locked = _lock_subscriber_jobs(_subscribers(pks))
            for pk in pks:
                job = locked.get(pk)
                if job is None or _stage_is_active(
                    job,
                    processing=True,
                    delivery=True,
                ):
                    skipped += 1
                    continue
                reopen_pks.append(pk)

            if reopen_pks:
                JobAttachment.objects.filter(job_id__in=reopen_pks).delete()
                reopened = Job.objects.filter(pk__in=reopen_pks).update(
                    ack_finished_at=None,
                    ack_reaction="",
                    ack_cleanup_finished_at=None,
                    processing_started_at=None,
                    processing_finished_at=None,
                    raw_output=None,
                    delivery_cursor=0,
                    delivery_attempt_count=0,
                    delivery_next_retry_at=None,
                    processing_error=None,
                    delivery_error=None,
                    delivery_started_at=None,
                    delivery_finished_at=None,
                    updated_at=timezone.now(),
                )
        for pk in reopen_pks:
            enqueue_ack_chain(pk)
        self.message_user(
            request,
            f"Reopened {reopened} job(s) for processing; skipped {skipped} "
            "job(s) with an active stage or a concurrent change.",
            level=messages.SUCCESS if reopened else messages.WARNING,
        )

    @admin.action(description="Retry selected delivery jobs")
    def retry_delivery_jobs(
        self,
        request: HttpRequest,
        queryset: QuerySet[Job],
    ) -> None:
        """Reopen selected Jobs for delivery without bypassing FIFO.

        The cursor, attachments, subscriber identifiers, and a finished ACK
        cleanup state are preserved. The subscriber's Job sequence is locked
        while each Job is checked and reset; a Job with an active delivery
        claim is skipped. The planner still prepends the cleanup attempt when
        it never finished, and the enqueued tasks pass through
        ``ready_for_delivery()``, so a Job whose earlier sibling is unfinished
        waits for its turn.
        """
        pks = list(queryset.values_list("pk", flat=True))
        reopen_pks: list[int] = []
        skipped = 0
        reopened = 0
        with transaction.atomic():
            locked = _lock_subscriber_jobs(_subscribers(pks))
            for pk in pks:
                job = locked.get(pk)
                if job is None or _stage_is_active(
                    job,
                    processing=False,
                    delivery=True,
                ):
                    skipped += 1
                    continue
                reopen_pks.append(pk)

            if reopen_pks:
                reopened = Job.objects.filter(pk__in=reopen_pks).update(
                    delivery_started_at=None,
                    delivery_finished_at=None,
                    delivery_attempt_count=0,
                    delivery_next_retry_at=None,
                    delivery_error=None,
                    updated_at=timezone.now(),
                )
        for pk in reopen_pks:
            enqueue_delivery(pk)
        self.message_user(
            request,
            f"Reopened {reopened} job(s) for delivery; skipped {skipped} "
            "job(s) with an active stage or a concurrent change.",
            level=messages.SUCCESS if reopened else messages.WARNING,
        )

    # Prevent create and edit; deletion follows the standard Django permission
    # check and cascades to attachments.
    def has_add_permission(self, _request: HttpRequest) -> bool:
        return False

    def has_change_permission(
        self,
        _request: HttpRequest,
        obj: Job | None = None,
    ) -> bool:
        return False
