"""Concurrent claim and creation tests that require PostgreSQL row locks.

SQLite ignores ``select_for_update()`` and serializes writers at the database
level, so these tests are skipped there. Run them with ``DATABASE_HOST`` set.
"""

import threading
import time
from unittest import skipUnless

from django.db import connection, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from ..intake import _flush_intake, _lock_subscriber_tail
from ..models import Bot, IntakeBuffer, Job


def claim_next_job() -> Job | None:
    """Claim one processing-ready Job the way the worker poll does."""
    return (
        Job.objects.select_for_update(skip_locked=True)
        .ready_for_processing()
        .order_by("created_at", "id")
        .first()
    )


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
