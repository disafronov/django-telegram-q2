from datetime import timedelta

from aiogram.types import Update
from aiogram.utils.serialization import deserialize_telegram_object_to_python
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from ..models import Bot, IntakeBuffer, Job, generate_webhook_secret


class BotModelTests(TestCase):
    def test_bot_string_is_name(self):
        bot = Bot.objects.create(
            name="bot-name",
            telegram_api_token="telegram-token",
        )
        self.assertEqual(str(bot), "bot-name")

    def test_webhook_secret_generated_on_create(self):
        bot = Bot.objects.create(
            name="secret-bot",
            telegram_api_token="telegram-token",
        )
        self.assertEqual(len(bot.webhook_secret), 32)
        self.assertTrue(bot.webhook_secret.isalnum())

    def test_rotate_webhook_secret_updates_db(self):
        bot = Bot.objects.create(
            name="rotate-bot",
            telegram_api_token="telegram-token",
        )
        original_secret = bot.webhook_secret
        bot.webhook_enabled_at = None

        bot.rotate_webhook_secret()
        bot.refresh_from_db()

        self.assertNotEqual(bot.webhook_secret, original_secret)
        self.assertIsNone(bot.webhook_enabled_at)

    def test_generate_webhook_secret_returns_32_hex_chars(self):
        secret = generate_webhook_secret()
        self.assertEqual(len(secret), 32)
        # hex chars = 0-9, a-f only
        int(secret, 16)

    def test_new_bot_has_no_delay_and_no_ack_reaction(self):
        bot = Bot.objects.create(name="defaults-bot", telegram_api_token="token")

        self.assertEqual(bot.intake_debounce_seconds, 0)
        self.assertEqual(bot.ack_reaction, "")


class BotIdentityTests(TestCase):
    """Stored Telegram usernames belong to the token that produced them."""

    def create_bot(self, **overrides) -> Bot:
        values = {
            "name": "identity-bot",
            "telegram_api_token": "first-token",
            "telegram_usernames": ["KnownBot"],
        }
        values.update(overrides)
        return Bot.objects.create(**values)

    def test_new_bot_has_no_identity(self):
        bot = Bot.objects.create(name="new-bot", telegram_api_token="token")

        self.assertIsNone(bot.telegram_bot_id)
        self.assertEqual(bot.telegram_usernames, [])
        self.assertFalse(bot.credentials_confirmed)

    def test_credentials_require_a_bot_id_and_usernames(self):
        bot = self.create_bot()
        cases = [
            (None, [], False),
            (None, ["KnownBot"], False),
            (111, [], False),
            (111, ["KnownBot"], True),
        ]

        for telegram_bot_id, usernames, expected in cases:
            with self.subTest(telegram_bot_id=telegram_bot_id, usernames=usernames):
                bot.telegram_bot_id = telegram_bot_id
                bot.telegram_usernames = usernames
                bot.save()

                self.assertEqual(bot.credentials_confirmed, expected)
                self.assertEqual(
                    Bot.objects.filter(
                        Bot.confirmed_credentials_q(),
                        pk=bot.pk,
                    ).exists(),
                    expected,
                )

    def test_saving_without_a_token_change_keeps_the_identity(self):
        bot = self.create_bot()

        bot.name = "renamed-bot"
        bot.save()

        bot.refresh_from_db()
        self.assertEqual(bot.telegram_usernames, ["KnownBot"])

    def test_replacing_the_token_invalidates_the_identity(self):
        bot = self.create_bot()
        bot.telegram_bot_id = 111
        bot.save()

        bot.telegram_api_token = "second-token"
        bot.save()

        bot.refresh_from_db()
        self.assertEqual(bot.telegram_api_token, "second-token")
        self.assertEqual(bot.telegram_bot_id, 111)
        self.assertEqual(bot.telegram_usernames, [])
        self.assertFalse(bot.credentials_confirmed)

    def test_replacing_the_token_with_update_fields_invalidates_the_identity(
        self,
    ):
        bot = self.create_bot()

        bot.telegram_api_token = "second-token"
        bot.save(update_fields=["telegram_api_token"])

        bot.refresh_from_db()
        self.assertEqual(bot.telegram_usernames, [])

    def test_an_unsaved_bot_keeps_the_configured_usernames(self):
        bot = Bot(
            name="unsaved-bot",
            telegram_api_token="token",
            telegram_usernames=["OfflineBot"],
        )

        bot.save()

        bot.refresh_from_db()
        self.assertEqual(bot.telegram_usernames, ["OfflineBot"])


class JobModelTests(TestCase):
    def test_processing_finished_requires_processing_started(self):
        bot = Bot.objects.create(
            name="constraint-bot",
            telegram_api_token="telegram-token",
        )

        with self.assertRaises(IntegrityError), transaction.atomic():
            Job.objects.create(
                user_id=1,
                bot=bot,
                chat_id=1,
                raw_input=[],
                raw_output=[],
                processing_finished_at="2024-01-01 00:00:00+00",
            )


class JobOutputInvariantTests(TestCase):
    """A finished processing stage always stores a delivery sequence."""

    def setUp(self):
        self.bot = Bot.objects.create(
            name="output-invariant-bot",
            telegram_api_token="telegram-token",
        )
        self.now = timezone.now()

    def create_job(self, **overrides):
        values = {
            "user_id": 1,
            "bot": self.bot,
            "chat_id": 1,
            "raw_input": [],
            "processing_started_at": self.now,
        }
        values.update(overrides)
        return Job.objects.create(**values)

    def test_finished_processing_without_output_is_rejected(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.create_job(processing_finished_at=self.now)

    def test_finished_processing_error_without_output_is_rejected(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.create_job(
                processing_finished_at=self.now,
                processing_error="handler failed",
            )

    def test_empty_output_is_a_valid_finished_result(self):
        job = self.create_job(
            raw_output=[],
            processing_finished_at=self.now,
        )

        self.assertEqual(job.raw_output, [])

    def test_finished_error_with_output_is_valid(self):
        job = self.create_job(
            raw_output=[],
            processing_finished_at=self.now,
            processing_error="handler failed",
        )

        self.assertEqual(job.raw_output, [])

    def test_delivery_claim_requires_finished_processing(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.create_job(delivery_started_at=self.now)


class JobAckCleanupInvariantTests(TestCase):
    """The cleanup stage is recorded after processing and before delivery."""

    def setUp(self):
        self.bot = Bot.objects.create(
            name="cleanup-invariant-bot",
            telegram_api_token="telegram-token",
        )
        self.now = timezone.now()

    def create_job(self, **overrides):
        values = {
            "user_id": 1,
            "bot": self.bot,
            "chat_id": 1,
            "raw_input": [],
            "processing_started_at": self.now,
        }
        values.update(overrides)
        return Job.objects.create(**values)

    def test_cleanup_requires_finished_processing(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.create_job(ack_cleanup_finished_at=self.now)

    def test_cleanup_is_valid_with_finished_processing(self):
        job = self.create_job(
            raw_output=[],
            processing_finished_at=self.now,
            ack_cleanup_finished_at=self.now,
        )

        self.assertIsNotNone(job.ack_cleanup_finished_at)

    def test_delivery_claim_requires_finished_cleanup(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.create_job(
                raw_output=[],
                processing_finished_at=self.now,
                delivery_started_at=self.now,
            )

    def test_delivery_claim_with_finished_cleanup_is_valid(self):
        job = self.create_job(
            raw_output=[],
            processing_finished_at=self.now,
            ack_cleanup_finished_at=self.now,
            delivery_started_at=self.now,
        )

        self.assertIsNotNone(job.delivery_started_at)


class JsonInputStorageTests(TestCase):
    def setUp(self):
        self.bot = Bot.objects.create(
            name="json-bot",
            telegram_api_token="telegram-token",
        )
        raw = {
            "update_id": 100,
            "message": {
                "message_id": 7,
                "date": 1700000000,
                "chat": {"id": 42, "type": "private"},
                "from": {"id": 7, "is_bot": False, "first_name": "Alice"},
                "text": "hello ✅",
            },
        }
        self.update = Update.model_validate(raw)
        self.payload = deserialize_telegram_object_to_python(
            self.update,
            include_api_method_name=False,
        )

    def test_job_raw_input_roundtrips_through_jsonfield(self):
        job = Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=42,
            raw_input=[self.payload],
        )

        job.refresh_from_db()

        restored = [Update.model_validate(item) for item in job.raw_input]
        self.assertEqual(restored, [self.update])
        self.assertEqual(restored[0].message.from_user.first_name, "Alice")

    def test_intake_buffer_updates_roundtrip_through_jsonfield(self):
        from django.utils import timezone

        buffer = IntakeBuffer.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id="42",
            updates=[self.payload],
            last_message_ts=1700000000,
            last_received_at=timezone.now(),
        )

        buffer.refresh_from_db()

        restored = [Update.model_validate(item) for item in buffer.updates]
        self.assertEqual(restored, [self.update])
        self.assertEqual(buffer.message_count, 1)


class IntakeBufferDebounceTests(TestCase):
    """Readiness uses the acceptance clock and the owning bot's own window."""

    def create_buffer(self, *, debounce: int, age: timedelta) -> IntakeBuffer:
        bot = Bot.objects.create(
            name="debounce-bot",
            telegram_api_token="token",
            intake_debounce_seconds=debounce,
        )
        return IntakeBuffer.objects.create(
            bot=bot,
            chat_id=1,
            user_id=1,
            updates=[],
            # Deliberately far from the acceptance time: message.date must
            # never decide debounce readiness.
            last_message_ts=int((timezone.now() + timedelta(hours=1)).timestamp()),
            last_received_at=timezone.now() - age,
        )

    def test_due_at_the_exact_boundary(self):
        buffer = self.create_buffer(debounce=10, age=timedelta(seconds=10))

        self.assertTrue(buffer.is_due(buffer.last_received_at + timedelta(seconds=10)))

    def test_not_due_just_before_the_boundary(self):
        buffer = self.create_buffer(debounce=10, age=timedelta(seconds=10))

        self.assertFalse(
            buffer.is_due(
                buffer.last_received_at
                + timedelta(seconds=10)
                - timedelta(microseconds=1)
            )
        )

    def test_zero_debounce_is_due_immediately(self):
        buffer = self.create_buffer(debounce=0, age=timedelta(seconds=1))

        self.assertTrue(buffer.is_due(buffer.last_received_at))

    def test_message_timestamp_does_not_decide_readiness(self):
        buffer = self.create_buffer(debounce=10, age=timedelta(seconds=1))

        self.assertFalse(buffer.is_due(timezone.now()))
