"""Signal-based orchestration for the Job pipeline."""

import logging
from collections.abc import Set as AbstractSet
from typing import Any

from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from .attachments import get_attachment_storage_for
from .models import Job, JobAttachment
from .tasks import enqueue_ack_chain, enqueue_delivery, enqueue_next_processing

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
        logger.debug("Signal: job %d created — scheduling ACK -> processing", job_pk)
        # on_commit: the post_save signal fires inside the caller's atomic block.
        # Enqueuing Q2 tasks before the transaction commits would create orphan
        # tasks if the outer transaction rolls back. The chain makes the
        # processing task run only after the ACK attempt returned; the
        # persisted ack_finished_at remains the actual gate.
        transaction.on_commit(lambda: enqueue_ack_chain(job_pk))
        return

    if (
        update_fields
        and "processing_finished_at" in update_fields
        and instance.processing_finished_at
    ):
        job_pk = instance.pk
        logger.debug(
            "Signal: job %d processing completed — scheduling ACK cleanup and "
            "delivery, and the next processing Job",
            job_pk,
        )
        # Delivery is scheduled through the cleanup-aware planner: a Job whose
        # cleanup already finished goes straight to delivery, while a fresh
        # result gets one ordered ACK cleanup -> delivery chain. The persisted
        # ack_cleanup_finished_at remains the actual gate.
        transaction.on_commit(lambda: enqueue_delivery(job_pk))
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
