"""Concurrent claim and creation tests that require PostgreSQL row locks.

SQLite ignores ``select_for_update()`` and serializes writers at the database
level, so these tests are skipped there. Run them with ``DATABASE_HOST`` set.
"""

import asyncio
import threading
import time
from typing import Any
from unittest import skipUnless
from unittest.mock import MagicMock, patch

from django.contrib.admin.sites import AdminSite
from django.db import connection, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from ..admin import JobAdmin
from ..intake import _flush_intake, _lock_subscriber_tail
from ..models import Bot, IntakeBuffer, Job
from ..tasks import telegram_deliver
from ..worker import Worker


def claim_next_job() -> Job | None:
    """Claim one processing-ready Job the way the worker poll does."""
    return (
        Job.objects.select_for_update(skip_locked=True)
        .ready_for_processing()
        .order_by("created_at", "id")
        .first()
    )


class BlockingClaimWorker(Worker):
    """Worker that can hold its claim transaction open.

    The wait happens inside ``Worker.run``'s ``transaction.atomic()`` block,
    after the real claim query acquired its row locks and before the claim is
    committed.
    """

    def __init__(
        self,
        claimed: threading.Event,
        release: threading.Event,
        *,
        block: bool,
    ) -> None:
        self.claimed = claimed
        self.release = release
        self.block = block

    def _get_job_by_pk(self, job_pk: int) -> Job | None:
        job = super()._get_job_by_pk(job_pk)
        if job is not None and self.block:
            self.claimed.set()
            self.release.wait(10)
        return job

    def process(self, *, bot_id, updates):
        return [], None


@skipUnless(connection.vendor == "postgresql", "row locks require PostgreSQL")
class ConcurrentClaimTests(TransactionTestCase):
    def setUp(self):
        self.bot = Bot.objects.create(
            name="concurrency-bot",
            telegram_api_token="telegram-token",
        )

    def job(self, *, chat_id: int = 1, user_id: int = 1) -> Job:
        return Job.objects.create(
            bot=self.bot,
            chat_id=chat_id,
            user_id=user_id,
            message_id=1,
            raw_input=[],
            ack_finished_at=timezone.now(),
        )

    def run_claim_race(
        self,
    ) -> tuple[int | None, int | None]:
        """Claim once while another connection holds the first Job's lock."""
        locked = threading.Event()
        checked = threading.Event()
        results: dict[str, int | None] = {}

        def holder() -> None:
            try:
                with transaction.atomic():
                    job = claim_next_job()
                    results["holder"] = None if job is None else job.pk
                    locked.set()
                    checked.wait(10)
            finally:
                connection.close()

        def contender() -> None:
            try:
                locked.wait(10)
                with transaction.atomic():
                    job = claim_next_job()
                    results["contender"] = None if job is None else job.pk
                checked.set()
            finally:
                connection.close()

        threads = [
            threading.Thread(target=holder),
            threading.Thread(target=contender),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)

        return results["holder"], results["contender"]

    def test_two_workers_cannot_claim_two_jobs_of_one_subscriber(self):
        first = self.job()
        second = self.job()

        holder_pk, contender_pk = self.run_claim_race()

        self.assertEqual(holder_pk, first.pk)
        # The second Job is not skipped into: the earlier Job is unfinished,
        # so the contender finds nothing even though the first row is locked.
        self.assertIsNone(contender_pk)
        self.assertNotEqual(second.pk, first.pk)

    def test_workers_claim_jobs_of_different_subscribers_in_parallel(self):
        first = self.job(user_id=1)
        second = self.job(user_id=2)

        holder_pk, contender_pk = self.run_claim_race()

        self.assertEqual(holder_pk, first.pk)
        self.assertEqual(contender_pk, second.pk)


@skipUnless(connection.vendor == "postgresql", "row locks require PostgreSQL")
class ConcurrentCreationTests(TransactionTestCase):
    def setUp(self):
        self.bot = Bot.objects.create(
            name="creation-bot",
            telegram_api_token="telegram-token",
        )
        self.tail = Job.objects.create(
            bot=self.bot,
            chat_id=1,
            user_id=1,
            message_id=0,
            raw_input=[],
        )
        self.buffer = IntakeBuffer.objects.create(
            bot=self.bot,
            chat_id=1,
            user_id=1,
            message_id=1,
            updates=[],
            last_message_ts=1700000000,
            last_received_at=timezone.now(),
        )

    def test_later_job_creation_waits_for_the_earlier_transaction(self):
        events: list[str] = []
        created: dict[str, int] = {}
        locked = threading.Event()
        release = threading.Event()

        def earlier() -> None:
            try:
                with transaction.atomic():
                    _lock_subscriber_tail(
                        self.tail.bot_id,
                        self.tail.chat_id,
                        self.tail.user_id,
                    )
                    locked.set()
                    release.wait(10)
                    job = Job.objects.create(
                        bot_id=self.tail.bot_id,
                        chat_id=self.tail.chat_id,
                        user_id=self.tail.user_id,
                        message_id=2,
                        raw_input=[],
                    )
                    created["earlier"] = job.pk
                    events.append("earlier")
                events.append("earlier-committed")
            finally:
                connection.close()

        def later() -> None:
            try:
                locked.wait(10)
                with transaction.atomic():
                    _flush_intake(self.buffer)
                created["later"] = Job.objects.latest("id").pk
                events.append("later")
            finally:
                connection.close()

        threads = [
            threading.Thread(target=earlier),
            threading.Thread(target=later),
        ]
        threads[0].start()
        threads[1].start()
        # Give the second transaction time to reach the tail lock. The test is
        # skipped unless PostgreSQL provides real row locks.
        time.sleep(0.2)
        release.set()
        for thread in threads:
            thread.join(10)

        self.assertEqual(
            events,
            ["earlier", "earlier-committed", "later"],
        )
        self.assertGreater(created["later"], created["earlier"])


@skipUnless(connection.vendor == "postgresql", "row locks require PostgreSQL")
class ConcurrentClaimPathTests(TransactionTestCase):
    """Real Worker and delivery claim paths must not lock the shared Bot row."""

    def setUp(self):
        self.bot = Bot.objects.create(
            name="claim-path-bot",
            telegram_api_token="telegram-token",
        )

    def job(self, *, user_id: int, processed: bool = False) -> Job:
        values = {
            "bot": self.bot,
            "chat_id": 1,
            "user_id": user_id,
            "message_id": 1,
            "raw_input": [],
            "ack_finished_at": timezone.now(),
        }
        if processed:
            values.update(
                raw_output=[],
                processing_started_at=timezone.now(),
                processing_finished_at=timezone.now(),
            )
        return Job.objects.create(**values)

    def run_thread(self, target, errors: list[BaseException]) -> threading.Thread:
        def wrapper() -> None:
            try:
                target()
            except BaseException as exc:  # pragma: no cover - failure diagnostics
                errors.append(exc)
            finally:
                connection.close()

        thread = threading.Thread(target=wrapper)
        thread.start()
        return thread

    def test_worker_claims_of_two_subscribers_are_independent(self):
        first = self.job(user_id=1)
        second = self.job(user_id=2)
        claimed = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        holder = self.run_thread(
            lambda: BlockingClaimWorker(claimed, release, block=True).run(
                job_pk=first.pk
            ),
            errors,
        )
        self.assertTrue(claimed.wait(10))

        # The first claim transaction is still open. A poll by another worker
        # must claim the other subscriber's Job instead of failing on the
        # shared Bot row (skip_locked would drop the whole joined row).
        BlockingClaimWorker(
            threading.Event(),
            threading.Event(),
            block=False,
        ).run()
        second.refresh_from_db()
        self.assertIsNotNone(second.processing_finished_at)

        first.refresh_from_db()
        self.assertIsNone(first.processing_started_at)

        release.set()
        holder.join(10)
        self.assertEqual(errors, [])
        first.refresh_from_db()
        self.assertIsNotNone(first.processing_finished_at)

    def test_delivery_claims_of_two_subscribers_are_independent(self):
        first = self.job(user_id=1, processed=True)
        second = self.job(user_id=2, processed=True)
        first_pk = first.pk
        claimed = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []
        real_save = Job.save

        def blocking_save(instance, *args, **kwargs):
            result = real_save(instance, *args, **kwargs)
            if (
                instance.pk == first_pk
                and instance.delivery_started_at is not None
                and not claimed.is_set()
            ):
                claimed.set()
                release.wait(10)
            return result

        def hold_claim() -> None:
            with patch.object(Job, "save", blocking_save):
                telegram_deliver(job_pk=first.pk)

        holder = self.run_thread(hold_claim, errors)
        self.assertTrue(claimed.wait(10))

        # The first delivery claim is still open. The periodic delivery task
        # must claim the other subscriber's Job, not skip it because of the
        # locked Bot row.
        telegram_deliver()
        second.refresh_from_db()
        self.assertIsNotNone(second.delivery_finished_at)

        first.refresh_from_db()
        self.assertIsNone(first.delivery_finished_at)

        release.set()
        holder.join(10)
        self.assertEqual(errors, [])
        first.refresh_from_db()
        self.assertIsNotNone(first.delivery_finished_at)


@skipUnless(connection.vendor == "postgresql", "row locks require PostgreSQL")
class ConcurrentAdminReopenTests(TransactionTestCase):
    def setUp(self):
        self.bot = Bot.objects.create(
            name="reopen-bot",
            telegram_api_token="telegram-token",
        )

    def job(self, **overrides) -> Job:
        values = {
            "bot": self.bot,
            "chat_id": 1,
            "user_id": 1,
            "message_id": 1,
            "raw_input": [],
            "ack_finished_at": timezone.now(),
        }
        values.update(overrides)
        return Job.objects.create(**values)

    def test_admin_retry_waits_for_a_concurrent_later_claim(self):
        historical = self.job(
            raw_output=[],
            processing_started_at=timezone.now(),
            processing_finished_at=timezone.now(),
            processing_error="failed",
        )
        later = self.job()
        claimed = threading.Event()
        release = threading.Event()
        admin_done = threading.Event()
        errors: list[BaseException] = []

        def run_admin() -> None:
            try:
                admin = JobAdmin(Job, AdminSite())
                admin.message_user = MagicMock()
                admin.retry_jobs(
                    MagicMock(),
                    Job.objects.filter(pk=historical.pk),
                )
                admin_done.set()
            finally:
                connection.close()

        def holder() -> None:
            try:
                BlockingClaimWorker(claimed, release, block=True).run(job_pk=later.pk)
            except BaseException as exc:  # pragma: no cover - diagnostics
                errors.append(exc)
            finally:
                connection.close()

        holder_thread = threading.Thread(target=holder)
        holder_thread.start()
        self.assertTrue(claimed.wait(10))

        admin_thread = threading.Thread(target=run_admin)
        admin_thread.start()
        # The admin reset must wait for the open claim transaction instead of
        # rewriting the historical Job under it.
        time.sleep(0.3)
        historical.refresh_from_db()
        self.assertIsNotNone(historical.processing_started_at)
        self.assertFalse(admin_done.is_set())

        release.set()
        holder_thread.join(10)
        admin_thread.join(10)
        self.assertEqual(errors, [])

        historical.refresh_from_db()
        later.refresh_from_db()
        self.assertIsNone(historical.processing_started_at)
        self.assertIsNotNone(later.processing_started_at)


class _BlockingReactionBot:
    """Bot whose reaction call blocks while the ACK transaction is open."""

    def __init__(
        self,
        entered: threading.Event,
        release: threading.Event,
        calls: list[dict],
    ) -> None:
        self.entered = entered
        self.release = release
        self.calls = calls

    async def set_message_reaction(self, **kwargs) -> None:
        self.calls.append(kwargs)
        self.entered.set()
        # Waiting on a thread event would block the event loop forever; poll
        # it while yielding so the enclosing transaction can stay open.
        while not self.release.is_set():
            await asyncio.sleep(0)


class _SilentWorker(Worker):
    """Worker that records the bot ids it processed."""

    def __init__(self, seen: list[int]) -> None:
        self.seen = seen

    def process(self, *, bot_id, updates):
        self.seen.append(bot_id)
        return [], None


@skipUnless(connection.vendor == "postgresql", "row locks require PostgreSQL")
class ConcurrentAckTests(TransactionTestCase):
    """The ACK attempt is exclusive and gates the processing claim."""

    def setUp(self):
        self.bot = Bot.objects.create(
            name="ack-race-bot",
            telegram_api_token="telegram-token",
        )

    def job(self, **overrides) -> Job:
        values = {
            "bot": self.bot,
            "chat_id": 1,
            "user_id": 1,
            "message_id": 1,
            "raw_input": [],
        }
        values.update(overrides)
        return Job.objects.create(**values)

    def run_thread(self, target, errors: list[BaseException]) -> threading.Thread:
        def wrapper() -> None:
            try:
                target()
            except BaseException as exc:  # pragma: no cover - diagnostics
                errors.append(exc)
            finally:
                connection.close()

        thread = threading.Thread(target=wrapper)
        thread.start()
        return thread

    def start_ack(self, job: Job, bot: Any, errors: list[BaseException]) -> Any:
        """Run telegram_ack in a thread with a blocking Bot transport."""
        from asgiref.sync import async_to_sync

        from ..tasks import telegram_ack

        def run_bot(_token, action):
            async def _invoke():
                return await action(bot)

            return async_to_sync(_invoke)()

        def invoke() -> None:
            with patch("django_telegram_q2.telegram.tasks.run_bot", run_bot):
                telegram_ack(job.pk)

        return self.run_thread(invoke, errors)

    def test_concurrent_ack_calls_set_the_reaction_once(self):
        job = self.job()
        entered = threading.Event()
        release = threading.Event()
        calls: list[dict] = []
        errors: list[BaseException] = []
        holder = self.start_ack(
            job,
            _BlockingReactionBot(entered, release, calls),
            errors,
        )
        self.assertTrue(entered.wait(10))

        # The second execution finds the row claimed and leaves the message
        # alone instead of adding a duplicate reaction.
        from ..tasks import telegram_ack

        telegram_ack(job.pk)

        release.set()
        holder.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 1)

        job.refresh_from_db()
        self.assertIsNotNone(job.ack_finished_at)

    def test_processing_cannot_claim_while_the_ack_holds_the_row(self):
        job = self.job()
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []
        seen: list[int] = []
        holder = self.start_ack(
            job,
            _BlockingReactionBot(entered, release, []),
            errors,
        )
        self.assertTrue(entered.wait(10))

        _SilentWorker(seen).run(job_pk=job.pk)
        self.assertEqual(seen, [])

        release.set()
        holder.join(10)
        self.assertEqual(errors, [])

        job.refresh_from_db()
        self.assertIsNotNone(job.ack_finished_at)
        self.assertIsNone(job.processing_started_at)

        _SilentWorker(seen).run(job_pk=job.pk)
        self.assertEqual(seen, [self.bot.pk])
