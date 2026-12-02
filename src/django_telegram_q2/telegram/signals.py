"""Signal-based orchestration for the Job pipeline."""

import logging
from collections.abc import Set as AbstractSet
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django_q.tasks import async_task

from .attachments import get_attachment_storage_for
from .models import Job, JobAttachment
from .tasks import enqueue_next_processing

logger = logging.getLogger(__name__)


@receiver(post_save, sender=Job)
def job_on_completion(
    sender: type[Job],
    instance: Job,
    created: bool,
    update_fields: AbstractSet[str] | None = None,
    **kwargs: Any,
) -> None:
    if created:
        job_pk = instance.pk
        logger.debug("Signal: job %d created — scheduling send_ack + worker", job_pk)
        # on_commit: the post_save signal fires inside the caller's atomic block.
        # Enqueuing Q2 tasks before the transaction commits would create orphan
        # tasks if the outer transaction rolls back.
        transaction.on_commit(
            lambda: async_task("django_telegram_q2.telegram.tasks.telegram_ack", job_pk)
        )
        transaction.on_commit(lambda: async_task(settings.Q2_PROCESSING_FUNC, job_pk))
        return

    if (
        update_fields
        and "processing_finished_at" in update_fields
        and instance.processing_finished_at
    ):
        job_pk = instance.pk
        logger.debug(
            "Signal: job %d processing completed — scheduling delivery and "
            "the next processing Job",
            job_pk,
        )
        transaction.on_commit(
            lambda: async_task(
                "django_telegram_q2.telegram.tasks.telegram_deliver", job_pk
            )
        )
        # Processing of a subscriber is one FIFO sequence. The next Job may
        # run as soon as this one finishes, even while its delivery is still
        # in progress.
        transaction.on_commit(lambda: enqueue_next_processing(job_pk))


@receiver(post_delete, sender=JobAttachment)
def attachment_on_delete(
    sender: type[JobAttachment],
    instance: JobAttachment,
    **kwargs: Any,
) -> None:
    """Delete the physical Storage file after the DB deletion commits."""
    if not instance.file:
        return

    storage = get_attachment_storage_for(instance)
    name = instance.file.name
    if name is None:
        return

    def _delete() -> None:
        try:
            storage.delete(name)
        except Exception:
            logger.warning(
                "Failed to delete attachment file %s from storage",
                name,
                exc_info=True,
            )

    transaction.on_commit(_delete)
