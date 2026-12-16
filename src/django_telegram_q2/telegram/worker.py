"""Abstract base class for processing pipeline workers.

Subclasses implement business logic in :meth:`process`; everything else
— Job selection, transaction management, error handling — lives here.
"""

from __future__ import annotations

import abc
import logging
from datetime import timedelta
from functools import partial
from typing import Any

from aiogram.methods.base import TelegramMethod
from aiogram.types import Update
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import outputs
from .models import Job
from .tasks import enqueue_ack_chain

logger = logging.getLogger(__name__)


class Worker(abc.ABC):
    """Base processing worker.

    Subclasses override :meth:`process` (the business logic) and optionally
    set class attributes to control Job selection:

    * ``poll_filters`` — keyword arguments passed to ``.filter()`` in
      poll mode (e.g. ``{"bot__worker__enabled": True}``).
    * ``poll_select_related`` — relation paths to preload in poll mode.
    * ``pk_select_related`` — relation paths to preload in pk mode.

    Multiple subclasses may exist; the active worker is selected by the
    configured task function (``settings.Q2_PROCESSING_FUNC``).
    """

    poll_filters: dict = {}
    poll_select_related: tuple[str, ...] = ()
    pk_select_related: tuple[str, ...] = ()

    def run(self, job_pk: int | None = None) -> None:
        """Main entry point — select a Job, run process(), save result."""
        with transaction.atomic():
            job = self._get_job(job_pk)
            if job is None:
                return
            job.processing_started_at = timezone.now()
            job.save(update_fields=["processing_started_at", "updated_at"])

        try:
            updates = [Update.model_validate(payload) for payload in job.raw_input]
            methods, error = self.process(bot_id=job.bot_id, updates=updates)
        except Exception as exc:
            logger.error(
                "Worker %s: job %d failed",
                type(self).__name__,
                job.pk,
                exc_info=settings.DEBUG,
            )
            outputs.store_error(job, str(exc))
            raise
        self._save_result(job, methods, error)

    def _get_job(self, job_pk: int | None) -> Job | None:
        """Return the next Job to process, or ``None``."""
        if job_pk is not None:
            return self._get_job_by_pk(job_pk)
        return self._poll_next_job()

    def _get_job_by_pk(self, job_pk: int) -> Job | None:
        """Lock a specific Job only while it is ready for processing."""
        try:
            job = (
                # Lock only the Job row. Without ``of`` PostgreSQL would also
                # lock the joined Bot row, serializing unrelated subscribers
                # that share the bot.
                Job.objects.select_for_update(skip_locked=True, of=("self",))
                .ready_for_processing()
                .select_related("bot", *self.pk_select_related)
                .get(pk=job_pk)
            )
        except Job.DoesNotExist:
            logger.debug(
                "Worker %s: job %d is unavailable for processing, skipping",
                type(self).__name__,
                job_pk,
            )
            return None
        return job

    def _poll_next_job(self) -> Job | None:
        """Find the next pending Job (poll mode)."""
        self._reset_stale_jobs()
        self._recover_ack_chains()
        # Only the Job row is locked; preloaded relations stay read-only.
        qs = Job.objects.select_for_update(skip_locked=True, of=("self",))
        if self.poll_filters:
            qs = qs.filter(**self.poll_filters)
        if self.poll_select_related:
            qs = qs.select_related(*self.poll_select_related)
        return qs.ready_for_processing().order_by("created_at", "id").first()

    def _recover_ack_chains(self) -> None:
        """Re-plan ACK → processing for queue heads whose chain was lost.

        The Q2 chain is the normal scheduling path, but a chain can be lost,
        for example when a worker dies between executing the ACK task and
        saving its result. The periodic processing poll re-plans the chain for
        the processing head of every subscriber queue. Only the head is
        selected: later Jobs cannot be processed before it anyway, and this
        keeps recovery from enqueueing one duplicate chain per pending Job on
        every poll.
        """
        queue = Job.objects.awaiting_ack()
        if self.poll_filters:
            queue = queue.filter(**self.poll_filters)
        pks = list(queue.order_by("created_at", "id").values_list("pk", flat=True))
        for job_pk in pks:
            # partial() keeps the pk binding explicit for type checkers; the
            # enqueue itself waits for the claim transaction to commit.
            transaction.on_commit(partial(enqueue_ack_chain, job_pk))

    def _reset_stale_jobs(self) -> None:
        """Unstick Jobs that were claimed but never finished."""
        stale_cutoff = timezone.now() - timedelta(
            seconds=settings.Q2_PROCESSING_STALE_JOB_SECONDS
        )
        Job.objects.select_for_update(skip_locked=True, of=("self",)).stale_processing(
            stale_cutoff
        ).update(processing_started_at=None, updated_at=timezone.now())

    def _save_result(
        self,
        job: Job,
        methods: list[TelegramMethod[Any]] | None,
        error: str | None,
    ) -> None:
        """Persist the processing outcome on *job*."""
        if error is not None:
            outputs.store_error(job, error)
            return

        if methods is None:
            message = "process() returned None without an error"
            outputs.store_error(job, message)
            raise ValueError(message)

        try:
            outputs.store_result(job, methods)
        except Exception as exc:
            logger.error(
                "Worker %s: job %d result serialization failed",
                type(self).__name__,
                job.pk,
                exc_info=settings.DEBUG,
            )
            outputs.store_error(job, str(exc))
            raise

        logger.info(
            "Worker %s: job %d completed (%d operation(s))",
            type(self).__name__,
            job.pk,
            len(methods),
        )

    @abc.abstractmethod
    def process(
        self,
        *,
        bot_id: int,
        updates: list[Update],
    ) -> tuple[list[TelegramMethod[Any]] | None, str | None]:
        """Business logic — return ``(methods, error)``.

        Subclasses receive the minimum required data (``bot_id`` and the
        restored aiogram updates) rather than the full ``Job`` model, keeping
        the package boundary clean. Updates are deserialized from the stored
        JSON payloads before this method is called, inside the same error
        handling block that persists processing failures.

        Return ``([], None)`` for a successful result with no outgoing
        operations. Return ``([method, ...], None)`` for a successful result
        with native aiogram methods. Return ``(None, error_message)`` on a
        handled error (no re-raise). Raise an exception on unexpected failure
        (re-raised by :meth:`run`).
        """
