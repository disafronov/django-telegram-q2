"""Concurrent claim and creation tests that require PostgreSQL row locks.

SQLite ignores ``select_for_update()`` and serializes writers at the database
level, so these tests are skipped there. Run them with ``DATABASE_HOST`` set.
"""

import asyncio
import threading
import time
from datetime import timedelta
from typing import Any
from unittest import skipUnless
from unittest.mock import MagicMock, patch

from aiogram.types import BotFullInfo, WebhookInfo
from aiogram.utils.serialization import deserialize_telegram_object_to_python
from django.contrib.admin.sites import AdminSite
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from .. import admin as admin_module
from .. import intake as intake_module
from ..admin import JobAdmin
from ..intake import _flush_intake, _lock_subscriber_tail, accept_telegram_update
from ..models import Bot, IntakeBuffer, Job, generate_webhook_secret
from ..tasks import (
    _manage_webhook_for_bot,
    refresh_bot_identity,
    telegram_ack_cleanup,
    telegram_deliver,
    telegram_flush_intake_buffers,
    telegram_ingest,
)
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
            telegram_bot_id=111,
            telegram_usernames=["RaceBot"],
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
                ack_cleanup_finished_at=timezone.now(),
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
            telegram_bot_id=222,
            telegram_usernames=["RaceBot"],
            ack_reaction="\U0001f914",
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


@skipUnless(connection.vendor == "postgresql", "row locks require PostgreSQL")
class ConcurrentAckCleanupTests(TransactionTestCase):
    """The cleanup attempt is exclusive and gates the delivery claim."""

    def setUp(self):
        self.bot = Bot.objects.create(
            name="cleanup-race-bot",
            telegram_api_token="telegram-token",
            telegram_bot_id=333,
            telegram_usernames=["RaceBot"],
            ack_reaction="\U0001f914",
        )

    def job(self, *, user_id: int = 1, processed: bool = True, **overrides) -> Job:
        values = {
            "bot": self.bot,
            "chat_id": 1,
            "user_id": user_id,
            "message_id": 1,
            "raw_input": [],
            "ack_finished_at": timezone.now(),
            "ack_reaction": "\U0001f914",
        }
        if processed:
            values.update(
                raw_output=[],
                processing_started_at=timezone.now(),
                processing_finished_at=timezone.now(),
            )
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

    def start_cleanup(
        self,
        job: Job,
        bot: Any,
        errors: list[BaseException],
    ) -> threading.Thread:
        """Run telegram_ack_cleanup in a thread with a blocking Bot transport."""
        from asgiref.sync import async_to_sync

        def run_bot(_token, action):
            async def _invoke():
                return await action(bot)

            return async_to_sync(_invoke)()

        def invoke() -> None:
            with patch("django_telegram_q2.telegram.tasks.run_bot", run_bot):
                telegram_ack_cleanup(job.pk)

        return self.run_thread(invoke, errors)

    def test_concurrent_cleanup_removes_the_reaction_once(self):
        job = self.job()
        entered = threading.Event()
        release = threading.Event()
        calls: list[dict] = []
        errors: list[BaseException] = []
        holder = self.start_cleanup(
            job,
            _BlockingReactionBot(entered, release, calls),
            errors,
        )
        self.assertTrue(entered.wait(10))

        # The duplicate finds the row claimed and leaves the message alone.
        telegram_ack_cleanup(job.pk)

        release.set()
        holder.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["reaction"], [])

        job.refresh_from_db()
        self.assertIsNotNone(job.ack_cleanup_finished_at)

    def test_delivery_cannot_claim_while_cleanup_holds_the_row(self):
        job = self.job()
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []
        holder = self.start_cleanup(
            job,
            _BlockingReactionBot(entered, release, []),
            errors,
        )
        self.assertTrue(entered.wait(10))

        telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertIsNone(job.delivery_started_at)
        self.assertIsNone(job.ack_cleanup_finished_at)

        release.set()
        holder.join(10)
        self.assertEqual(errors, [])

        telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertIsNotNone(job.ack_cleanup_finished_at)
        self.assertIsNotNone(job.delivery_finished_at)

    def test_admin_retry_waits_for_a_concurrent_cleanup(self):
        job = self.job()
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []
        admin_done = threading.Event()

        def run_admin() -> None:
            try:
                admin = JobAdmin(Job, AdminSite())
                admin.message_user = MagicMock()
                admin.retry_jobs(MagicMock(), Job.objects.filter(pk=job.pk))
                admin_done.set()
            finally:
                connection.close()

        holder = self.start_cleanup(
            job,
            _BlockingReactionBot(entered, release, []),
            errors,
        )
        self.assertTrue(entered.wait(10))

        admin_thread = threading.Thread(target=run_admin)
        admin_thread.start()
        # The admin reset must wait for the open cleanup transaction instead of
        # clearing ACK state under it.
        time.sleep(0.3)
        job.refresh_from_db()
        self.assertIsNone(job.ack_cleanup_finished_at)
        self.assertFalse(admin_done.is_set())

        release.set()
        holder.join(10)
        admin_thread.join(10)
        self.assertEqual(errors, [])

        job.refresh_from_db()
        self.assertIsNone(job.ack_cleanup_finished_at)
        self.assertIsNone(job.ack_finished_at)

    def test_cleanup_of_independent_subscribers_overlap(self):
        blocked = self.job(user_id=1)
        other = self.job(user_id=2, message_id=2)
        entered = threading.Event()
        release = threading.Event()
        calls: list[dict] = []
        errors: list[BaseException] = []
        from asgiref.sync import async_to_sync

        blocking = _BlockingReactionBot(entered, release, calls)

        class _PlainReactionBot:
            async def set_message_reaction(self, **kwargs) -> None:
                return None

        class _DispatchBot:
            async def set_message_reaction(self, **kwargs):
                if kwargs["message_id"] == 2:
                    return await _PlainReactionBot().set_message_reaction(**kwargs)
                return await blocking.set_message_reaction(**kwargs)

        def run_bot(_token, action):
            async def _invoke():
                return await action(_DispatchBot())

            return async_to_sync(_invoke)()

        def invoke() -> None:
            telegram_ack_cleanup(blocked.pk)

        with patch("django_telegram_q2.telegram.tasks.run_bot", run_bot):
            holder = self.run_thread(invoke, errors)
            self.assertTrue(entered.wait(10))

            # The first cleanup holds only its own Job row, so another
            # subscriber's cleanup completes while it is still in flight.
            telegram_ack_cleanup(other.pk)

            other.refresh_from_db()
            self.assertIsNotNone(other.ack_cleanup_finished_at)
            blocked.refresh_from_db()
            self.assertIsNone(blocked.ack_cleanup_finished_at)

            release.set()
            holder.join(10)

        self.assertEqual(errors, [])
        blocked.refresh_from_db()
        self.assertIsNotNone(blocked.ack_cleanup_finished_at)


def intake_message(
    update_id: int,
    *,
    text: str,
    chat_id: int = 1,
    user_id: int = 1,
    message_id: int | None = None,
) -> Any:
    """Build a plain text update for the intake race tests."""
    from aiogram.types import Update

    return Update.model_validate(
        {
            "update_id": update_id,
            "message": {
                "message_id": message_id if message_id is not None else update_id,
                "date": 1700000000,
                "chat": {"id": chat_id, "type": "private"},
                "from": {"id": user_id, "is_bot": False, "first_name": "Alice"},
                "text": text,
            },
        }
    )


def intake_command(
    update_id: int,
    *,
    text: str = "/start",
    chat_id: int = 1,
    user_id: int = 1,
) -> Any:
    """Build a bot command update for the intake race tests."""
    from aiogram.types import Update

    token = text.split(" ", 1)[0]
    return Update.model_validate(
        {
            "update_id": update_id,
            "message": {
                "message_id": update_id,
                "date": 1700000000,
                "chat": {"id": chat_id, "type": "private"},
                "from": {"id": user_id, "is_bot": False, "first_name": "Alice"},
                "text": text,
                "entities": [
                    {"type": "bot_command", "offset": 0, "length": len(token)}
                ],
            },
        }
    )


def intake_callback(
    update_id: int,
    *,
    data: str = "payload",
    chat_id: int = 1,
    user_id: int = 1,
    message_id: int = 1,
) -> Any:
    """Build a callback query update for the intake race tests."""
    from aiogram.types import Update

    return Update.model_validate(
        {
            "update_id": update_id,
            "callback_query": {
                "id": f"callback-{update_id}",
                "from": {"id": user_id, "is_bot": False, "first_name": "Alice"},
                "chat_instance": "chat-instance",
                "data": data,
                "message": {
                    "chat": {"id": chat_id, "type": "private"},
                    "message_id": message_id,
                    "date": 1700000000,
                },
            },
        }
    )


def job_event_kinds() -> list[list[str]]:
    """Return the stored event kind of every Job in creation order."""
    kinds: list[list[str]] = []
    for job in Job.objects.order_by("created_at", "id"):
        payloads = []
        for payload in job.raw_input:
            if "callback_query" in payload:
                payloads.append("callback_query")
            elif "message" in payload:
                payloads.append(payload["message"].get("text", ""))
            else:  # pragma: no cover - diagnostics for unexpected payloads
                payloads.append("unknown")
        kinds.append(payloads)
    return kinds


@skipUnless(connection.vendor == "postgresql", "row locks require PostgreSQL")
class ConcurrentIntakeTests(TransactionTestCase):
    """Direct events share the open buffer row as the per-subscriber lock."""

    def setUp(self):
        self.bot = Bot.objects.create(
            name="intake-race-bot",
            telegram_api_token="telegram-token",
            telegram_bot_id=123,
            telegram_usernames=["RaceBot"],
            intake_debounce_seconds=10,
        )

    def start(self, target, errors: list[BaseException]) -> threading.Thread:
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

    def test_command_waits_for_a_concurrent_first_buffer(self):
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []
        accepted: dict[str, bool] = {}

        def earlier() -> None:
            # The buffer row stays uncommitted, so the command cannot see it
            # but must still be serialized behind it by the unique index.
            with transaction.atomic():
                accept_telegram_update(
                    self.bot,
                    intake_message(100, text="first"),
                )
                entered.set()
                release.wait(10)

        def later() -> None:
            accepted["value"] = accept_telegram_update(
                self.bot,
                intake_command(101),
            )

        holder = self.start(earlier, errors)
        self.assertTrue(entered.wait(10))
        contender = self.start(later, errors)
        time.sleep(0.3)
        self.assertEqual(accepted, {})
        self.assertFalse(Job.objects.exists())

        release.set()
        holder.join(10)
        contender.join(10)

        self.assertEqual(errors, [])
        self.assertEqual(accepted, {"value": "accepted"})
        self.assertEqual(
            job_event_kinds(),
            [["first"], ["/start"]],
        )
        self.assertFalse(IntakeBuffer.objects.filter(flushed_at__isnull=True).exists())

    def test_callback_query_waits_for_a_concurrent_first_buffer(self):
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []
        accepted: dict[str, bool] = {}

        def earlier() -> None:
            with transaction.atomic():
                accept_telegram_update(
                    self.bot,
                    intake_message(100, text="first"),
                )
                entered.set()
                release.wait(10)

        def later() -> None:
            accepted["value"] = accept_telegram_update(
                self.bot,
                intake_callback(101),
            )

        holder = self.start(earlier, errors)
        self.assertTrue(entered.wait(10))
        contender = self.start(later, errors)
        time.sleep(0.3)
        self.assertEqual(accepted, {})

        release.set()
        holder.join(10)
        contender.join(10)

        self.assertEqual(errors, [])
        self.assertEqual(accepted, {"value": "accepted"})
        self.assertEqual(
            job_event_kinds(),
            [["first"], ["callback_query"]],
        )

    def test_two_direct_events_keep_creation_order(self):
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def earlier() -> None:
            with transaction.atomic():
                accept_telegram_update(
                    self.bot,
                    intake_callback(100, data="first"),
                )
                entered.set()
                release.wait(10)

        def later() -> None:
            accept_telegram_update(
                self.bot,
                intake_callback(101, data="second"),
            )

        holder = self.start(earlier, errors)
        self.assertTrue(entered.wait(10))
        contender = self.start(later, errors)
        time.sleep(0.3)
        # The first transaction holds the subscriber's intake row; the second
        # event is not committed ahead of it.
        self.assertFalse(Job.objects.exists())

        release.set()
        holder.join(10)
        contender.join(10)

        self.assertEqual(errors, [])
        jobs = list(Job.objects.order_by("created_at", "id"))
        self.assertEqual(len(jobs), 2)
        self.assertEqual(
            [job.raw_input[0]["callback_query"]["data"] for job in jobs],
            ["first", "second"],
        )

    def test_zero_debounce_serializes_concurrent_first_jobs(self):
        self.bot.intake_debounce_seconds = 0
        self.bot.save(update_fields=["intake_debounce_seconds"])
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def earlier() -> None:
            with transaction.atomic():
                accept_telegram_update(
                    self.bot,
                    intake_message(100, text="first"),
                )
                entered.set()
                release.wait(10)

        def later() -> None:
            accept_telegram_update(
                self.bot,
                intake_message(101, text="second"),
            )

        holder = self.start(earlier, errors)
        self.assertTrue(entered.wait(10))
        contender = self.start(later, errors)
        time.sleep(0.3)
        # The first agent created and flushed its buffer inside an uncommitted
        # transaction; the second cannot create the subscriber's first Job in
        # parallel and must not overtake it.
        self.assertFalse(Job.objects.exists())

        release.set()
        holder.join(10)
        contender.join(10)

        self.assertEqual(errors, [])
        self.assertEqual(job_event_kinds(), [["first"], ["second"]])
        self.assertFalse(IntakeBuffer.objects.filter(flushed_at__isnull=True).exists())

    def test_periodic_flush_does_not_flush_a_concurrently_appended_buffer(self):
        buffer = IntakeBuffer.objects.create(
            bot=self.bot,
            chat_id=1,
            user_id=1,
            updates=[
                deserialize_telegram_object_to_python(
                    intake_message(100, text="first"),
                    include_api_method_name=False,
                )
            ],
            last_message_ts=1700000000,
            last_received_at=timezone.now() - timedelta(seconds=60),
        )
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def append_under_lock() -> None:
            with transaction.atomic():
                locked = IntakeBuffer.objects.select_for_update().get(pk=buffer.pk)
                locked.updates = [
                    *locked.updates,
                    deserialize_telegram_object_to_python(
                        intake_message(101, text="second"),
                        include_api_method_name=False,
                    ),
                ]
                locked.last_received_at = timezone.now()
                locked.save(update_fields=["updates", "last_received_at"])
                entered.set()
                release.wait(10)

        holder = self.start(append_under_lock, errors)
        self.assertTrue(entered.wait(10))

        # The buffer row is locked by the append; the backstop must not flush
        # the stale snapshot it selected before the lock.
        telegram_flush_intake_buffers()
        self.assertFalse(Job.objects.exists())

        release.set()
        holder.join(10)
        self.assertEqual(errors, [])

        # After the append commits, the buffer is fresh and still not due.
        telegram_flush_intake_buffers()
        self.assertFalse(Job.objects.exists())

    def test_direct_event_waits_for_a_concurrent_buffer_flush(self):
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []
        accepted: dict[str, bool] = {}

        def flush_holder() -> None:
            # The open buffer is created first, then locked by the flush.
            accept_telegram_update(self.bot, intake_message(100, text="first"))
            with transaction.atomic():
                buffer = IntakeBuffer.objects.select_for_update().get(
                    flushed_at__isnull=True
                )
                _flush_intake(buffer)
                entered.set()
                release.wait(10)

        def later() -> None:
            accepted["value"] = accept_telegram_update(
                self.bot,
                intake_command(101),
            )

        holder = self.start(flush_holder, errors)
        self.assertTrue(entered.wait(10))
        contender = self.start(later, errors)
        time.sleep(0.3)
        self.assertEqual(accepted, {})

        release.set()
        holder.join(10)
        contender.join(10)

        self.assertEqual(errors, [])
        self.assertEqual(accepted, {"value": "accepted"})
        self.assertEqual(
            job_event_kinds(),
            [["first"], ["/start"]],
        )
        self.assertFalse(IntakeBuffer.objects.filter(flushed_at__isnull=True).exists())

    def test_direct_event_waits_for_an_admin_reset(self):
        historical = Job.objects.create(
            bot=self.bot,
            chat_id=1,
            user_id=1,
            message_id=1,
            raw_input=[],
            raw_output=[],
            ack_finished_at=timezone.now(),
            processing_started_at=timezone.now(),
            processing_finished_at=timezone.now(),
        )
        entered = threading.Event()
        release = threading.Event()
        admin_done = threading.Event()
        errors: list[BaseException] = []
        accepted: dict[str, bool] = {}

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

        real_lock = admin_module._lock_subscriber_jobs

        def blocking_lock(subscribers):
            locked = real_lock(subscribers)
            entered.set()
            release.wait(10)
            return locked

        def later() -> None:
            accepted["value"] = accept_telegram_update(
                self.bot,
                intake_command(101),
            )

        with patch.object(admin_module, "_lock_subscriber_jobs", blocking_lock):
            admin_thread = threading.Thread(target=run_admin)
            admin_thread.start()
            self.assertTrue(entered.wait(10))

            contender = self.start(later, errors)
            time.sleep(0.3)
            # The tail Job is locked by the admin action, so the new Job cannot
            # be created while the reset is in flight.
            self.assertEqual(accepted, {})
            self.assertEqual(Job.objects.count(), 1)

            release.set()
            admin_thread.join(10)
            contender.join(10)

        self.assertTrue(admin_done.is_set())
        self.assertEqual(errors, [])
        self.assertEqual(accepted, {"value": "accepted"})
        # The historical Job stays in place; the new Job is appended after it.
        self.assertEqual(job_event_kinds(), [[], ["/start"]])
        historical.refresh_from_db()
        self.assertIsNone(historical.processing_started_at)


def make_bot_info(username: str = "LockBot") -> BotFullInfo:
    """Build the ``getMe`` result used by the identity lock tests."""
    return BotFullInfo(
        id=123,
        is_bot=True,
        first_name="Lock Bot",
        can_join_groups=True,
        can_read_all_group_messages=False,
        supports_guest_queries=False,
        supports_inline_queries=False,
        needs_inline_query_location=False,
        can_connect_to_business=False,
        has_main_web_app=False,
        has_topics_enabled=False,
        allows_users_to_create_topics=False,
        has_topic_sidebar=False,
        can_manage_bots=False,
        supports_join_request_queries=False,
        username=username,
    )


@skipUnless(connection.vendor == "postgresql", "row locks require PostgreSQL")
class BotStateLockTests(TransactionTestCase):
    """Telegram network calls must not hold the shared Bot row lock."""

    def setUp(self):
        self.bot = Bot.objects.create(
            name="bot-state-lock",
            telegram_api_token="123456:ABC-DEF1234abcdef",
            telegram_bot_id=123,
            telegram_usernames=["LockBot"],
        )

    def start(self, target, errors: list[BaseException]) -> threading.Thread:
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

    def assert_bot_row_is_unlocked(self) -> None:
        with transaction.atomic():
            locked = (
                Bot.objects.select_for_update(nowait=True)
                .filter(pk=self.bot.pk)
                .first()
            )
        self.assertIsNotNone(locked)

    def test_long_poll_does_not_hold_the_bot_row_lock(self):
        polling = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def blocked_get_updates(*_args, **_kwargs):
            polling.set()
            release.wait(10)
            return []

        def poll() -> None:
            with patch(
                "aiogram.Bot.get_updates",
                autospec=True,
                side_effect=blocked_get_updates,
            ):
                telegram_ingest()

        thread = self.start(poll, errors)
        self.assertTrue(polling.wait(10))
        self.assert_bot_row_is_unlocked()

        release.set()
        thread.join(10)
        self.assertEqual(errors, [])

    def test_get_me_does_not_hold_the_bot_row_lock(self):
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def blocked_get_me(*_args, **_kwargs):
            entered.set()
            release.wait(10)
            return make_bot_info()

        def refresh() -> None:
            with patch("aiogram.Bot.get_me", autospec=True, side_effect=blocked_get_me):
                refresh_bot_identity(self.bot)

        thread = self.start(refresh, errors)
        self.assertTrue(entered.wait(10))
        self.assert_bot_row_is_unlocked()

        release.set()
        thread.join(10)
        self.assertEqual(errors, [])
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_usernames, ["LockBot"])

    @override_settings(BASE_URL="https://example.com")
    def test_webhook_check_does_not_hold_the_bot_row_lock(self):
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def blocked_webhook_info(*_args, **_kwargs):
            entered.set()
            release.wait(10)
            return WebhookInfo(
                url="https://example.com/webhook/",
                has_custom_certificate=False,
                pending_update_count=0,
            )

        def check() -> None:
            with patch(
                "aiogram.Bot.get_webhook_info",
                autospec=True,
                side_effect=blocked_webhook_info,
            ):
                _manage_webhook_for_bot(self.bot)

        thread = self.start(check, errors)
        self.assertTrue(entered.wait(10))
        self.assert_bot_row_is_unlocked()

        release.set()
        thread.join(10)
        self.assertEqual(errors, [])
        self.bot.refresh_from_db()
        self.assertIsNotNone(self.bot.webhook_enabled_at)

    def test_updates_are_dropped_when_the_token_changes_during_the_poll(self):
        polling = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def blocked_get_updates(*_args, **_kwargs):
            polling.set()
            release.wait(10)
            return [intake_message(100, text="late")]

        def poll() -> None:
            with patch(
                "aiogram.Bot.get_updates",
                autospec=True,
                side_effect=blocked_get_updates,
            ):
                telegram_ingest()

        thread = self.start(poll, errors)
        self.assertTrue(polling.wait(10))
        with transaction.atomic():
            Bot.objects.filter(pk=self.bot.pk).update(
                telegram_api_token="654321:ZYX-WVU9876fedcba"
            )

        release.set()
        thread.join(10)
        self.assertEqual(errors, [])

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_update_offset, 0)
        self.assertFalse(IntakeBuffer.objects.exists())
        self.assertFalse(Job.objects.exists())


@skipUnless(connection.vendor == "postgresql", "row locks require PostgreSQL")
class SharedBotLockTests(TransactionTestCase):
    """Intake holds a shared Bot row lock; state changes wait for it."""

    def setUp(self):
        self.bot = Bot.objects.create(
            name="shared-bot-lock",
            telegram_api_token="123456:ABC-DEF1234abcdef",
            telegram_bot_id=111,
            telegram_usernames=["LockBot"],
            intake_debounce_seconds=10,
        )

    def start(self, target, errors: list[BaseException]) -> threading.Thread:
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

    def hold_intake(
        self,
        entered: threading.Event,
        release: threading.Event,
        errors: list[BaseException],
    ) -> tuple[threading.Thread, dict[str, bool]]:
        """Start one intake and pause it right after the shared lock is taken."""
        real_lock = intake_module._share_lock_bot
        blocking = {"on": True}

        def wrapper(bot_pk: int) -> None:
            real_lock(bot_pk)
            if blocking["on"]:
                entered.set()
                release.wait(10)

        def run() -> None:
            with patch.object(intake_module, "_share_lock_bot", wrapper):
                accept_telegram_update(
                    self.bot,
                    intake_message(100, text="held", chat_id=1, user_id=1),
                )

        return self.start(run, errors), blocking

    def test_two_intakes_of_one_bot_share_the_lock(self):
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []
        holder, blocking = self.hold_intake(entered, release, errors)
        self.assertTrue(entered.wait(10))
        blocking["on"] = False

        result: dict[str, str] = {}

        def contender() -> None:
            result["value"] = accept_telegram_update(
                self.bot,
                intake_message(101, text="parallel", chat_id=2, user_id=2),
            )

        contender_thread = self.start(contender, errors)
        contender_thread.join(5)
        # A shared lock lets the second subscriber finish while the first
        # transaction is still open; an exclusive lock would block it.
        self.assertFalse(contender_thread.is_alive())
        self.assertEqual(result, {"value": "accepted"})

        release.set()
        holder.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(IntakeBuffer.objects.count(), 2)

    def assert_state_change_waits(self, **fields) -> None:
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []
        holder, blocking = self.hold_intake(entered, release, errors)
        self.assertTrue(entered.wait(10))
        blocking["on"] = False

        updated = threading.Event()

        def change_state() -> None:
            with transaction.atomic():
                Bot.objects.filter(pk=self.bot.pk).update(**fields)
            updated.set()

        changer = self.start(change_state, errors)
        self.assertFalse(updated.wait(0.5))

        release.set()
        holder.join(10)
        changer.join(10)
        self.assertTrue(updated.is_set())
        self.assertEqual(errors, [])

        self.bot.refresh_from_db()
        for field, value in fields.items():
            self.assertEqual(getattr(self.bot, field), value)

    def test_token_change_waits_for_intake(self):
        self.assert_state_change_waits(telegram_api_token="654321:ZYX-WVU9876fedcba")

    def test_disable_waits_for_intake(self):
        self.assert_state_change_waits(enabled=False)

    def test_webhook_secret_rotation_waits_for_intake(self):
        self.assert_state_change_waits(webhook_secret=generate_webhook_secret())

    def test_intake_after_a_committed_change_uses_the_current_state(self):
        stale = Bot.objects.get(pk=self.bot.pk)
        Bot.objects.filter(pk=self.bot.pk).update(
            telegram_api_token="654321:ZYX-WVU9876fedcba",
            telegram_usernames=[],
        )

        self.assertEqual(
            accept_telegram_update(stale, intake_message(100, text="late")),
            "unavailable",
        )
        self.assertFalse(IntakeBuffer.objects.exists())
