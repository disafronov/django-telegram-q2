from datetime import timedelta
from unittest.mock import patch

from aiogram.types import Update
from django.db import IntegrityError
from django.test import TestCase
from django.utils import timezone
from django_q.models import Schedule

from ..intake import (
    BUFFER_CREATE_ATTEMPTS,
    accept_telegram_message,
    accept_telegram_update,
)
from ..models import (
    Bot,
    IntakeBuffer,
    Job,
    TelegramUpdateReceipt,
    generate_webhook_secret,
)


def message_update(
    update_id: int,
    *,
    chat_id: int = 42,
    user_id: int | None = 7,
    message_id: int | None = None,
    date: int = 1700000000,
    text: str = "hello",
    entities: list[dict] | None = None,
) -> Update:
    """Build a text update with an optional sender and entities."""
    message: dict = {
        "message_id": message_id if message_id is not None else update_id,
        "date": date,
        "chat": {"id": chat_id, "type": "supergroup"},
        "text": text,
    }
    if user_id is not None:
        message["from"] = {
            "id": user_id,
            "is_bot": False,
            "first_name": "User",
        }
    if entities is not None:
        message["entities"] = entities
    return Update.model_validate({"update_id": update_id, "message": message})


def command_update(
    update_id: int,
    *,
    text: str = "/start",
    chat_id: int = 42,
    user_id: int = 7,
    message_id: int | None = None,
    date: int = 1700000000,
) -> Update:
    """Build a command update whose leading token carries the entity."""
    token = text.split(" ", 1)[0]
    return message_update(
        update_id,
        chat_id=chat_id,
        user_id=user_id,
        message_id=message_id,
        date=date,
        text=text,
        entities=[{"type": "bot_command", "offset": 0, "length": len(token)}],
    )


def callback_update(
    update_id: int,
    *,
    data: str = "payload",
    chat_id: int = -100,
    user_id: int = 9,
    message_id: int = 5,
    inaccessible: bool = False,
    inline: bool = False,
) -> Update:
    """Build a callback query update carrying a chat message."""
    query: dict = {
        "id": f"callback-{update_id}",
        "from": {"id": user_id, "is_bot": False, "first_name": "Bob"},
        "chat_instance": "chat-instance",
        "data": data,
    }
    if inline:
        query["inline_message_id"] = "inline-1"
    else:
        query["message"] = {
            "chat": {"id": chat_id, "type": "supergroup"},
            "message_id": message_id,
            "date": 0 if inaccessible else 1700000000,
        }
    return Update.model_validate({"update_id": update_id, "callback_query": query})


def update_texts(payloads: list[dict]) -> list[str]:
    """Return the message texts of stored payloads, in order."""
    return [Update.model_validate(item).message.text for item in payloads]


def stored_update(update_id: int, text: str) -> dict:
    """Serialize a plain message update for a manually created buffer."""
    from aiogram.utils.serialization import deserialize_telegram_object_to_python

    update = message_update(update_id, text=text)
    return deserialize_telegram_object_to_python(
        update,
        include_api_method_name=False,
    )


class TelegramUpdateIntakeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="intake-bot",
            telegram_api_token="telegram-token",
            telegram_bot_id=111,
            intake_debounce_seconds=10,
            telegram_usernames=["IntakeBot", "AltIntakeBot"],
        )

    def test_receipt_rolls_back_when_buffer_intake_fails(self):
        update = message_update(100)

        with patch(
            "django_telegram_q2.telegram.intake.accept_telegram_message",
            side_effect=RuntimeError("intake failed"),
        ):
            with self.assertRaisesRegex(RuntimeError, "intake failed"):
                accept_telegram_update(self.bot, update)

        self.assertFalse(TelegramUpdateReceipt.objects.exists())

    def test_ignores_unsupported_update(self):
        self.assertEqual(
            accept_telegram_update(self.bot, Update(update_id=100)),
            "ignored",
        )
        self.assertFalse(TelegramUpdateReceipt.objects.exists())

    def test_ignores_message_without_sender(self):
        update = message_update(100, user_id=None)

        self.assertEqual(accept_telegram_update(self.bot, update), "ignored")
        self.assertFalse(TelegramUpdateReceipt.objects.exists())
        self.assertFalse(IntakeBuffer.objects.exists())

    def test_accept_message_rejects_message_without_sender(self):
        update = message_update(100, user_id=None)

        with self.assertRaisesRegex(ValueError, "no sender"):
            accept_telegram_message(self.bot, update.message, update)
        assert update.message is not None

    def test_refuses_every_event_until_the_identity_is_known(self):
        self.bot.telegram_usernames = []
        self.bot.save()

        self.assertEqual(
            accept_telegram_update(self.bot, message_update(100)),
            "unavailable",
        )
        self.assertEqual(
            accept_telegram_update(self.bot, command_update(101)),
            "unavailable",
        )
        self.assertEqual(
            accept_telegram_update(self.bot, callback_update(102)),
            "unavailable",
        )

        self.assertFalse(TelegramUpdateReceipt.objects.exists())
        self.assertFalse(IntakeBuffer.objects.exists())
        self.assertFalse(Job.objects.exists())

    def test_refuses_events_until_the_telegram_bot_id_is_bound(self):
        self.bot.telegram_bot_id = None
        self.bot.telegram_usernames = ["IntakeBot", "AltIntakeBot"]
        self.bot.save()

        self.assertEqual(
            accept_telegram_update(self.bot, message_update(100)),
            "unavailable",
        )
        self.assertFalse(TelegramUpdateReceipt.objects.exists())
        self.assertFalse(IntakeBuffer.objects.exists())

    def test_separates_users_of_one_group_chat(self):
        accept_telegram_update(self.bot, message_update(100, user_id=1))
        accept_telegram_update(self.bot, message_update(101, user_id=2))

        buffers = IntakeBuffer.objects.order_by("user_id")
        self.assertEqual(
            list(buffers.values_list("chat_id", "user_id")),
            [(42, 1), (42, 2)],
        )
        self.assertEqual(buffers[0].message_count, 1)
        self.assertEqual(buffers[1].message_count, 1)

    def test_appends_and_tracks_the_latest_message_id(self):
        accept_telegram_update(
            self.bot,
            message_update(100, message_id=10, date=1700000000),
        )
        accept_telegram_update(
            self.bot,
            message_update(101, message_id=11, date=1700000005),
        )

        buffer = IntakeBuffer.objects.get()
        self.assertEqual(buffer.message_count, 2)
        self.assertEqual(buffer.message_id, 11)
        self.assertEqual(
            [Update.model_validate(item).update_id for item in buffer.updates],
            [100, 101],
        )
        self.assertEqual(buffer.last_message_ts, 1700000005)


class ConcurrentBufferCreationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="concurrent-bot",
            telegram_api_token="telegram-token",
            telegram_bot_id=111,
            intake_debounce_seconds=10,
            telegram_usernames=["IntakeBot"],
        )

    def test_concurrent_creation_appends_to_the_winning_buffer(self):
        accept_telegram_update(self.bot, message_update(100))
        winner = IntakeBuffer.objects.get()

        update = message_update(101, message_id=11, date=1700000005)
        with (
            patch(
                "django_telegram_q2.telegram.intake._lock_open_buffer",
                side_effect=[None, winner],
            ),
            patch(
                "django_telegram_q2.telegram.intake.IntakeBuffer.objects.create",
                side_effect=IntegrityError("duplicate open buffer"),
            ),
        ):
            buffer = accept_telegram_message(self.bot, update.message, update)

        self.assertEqual(buffer.pk, winner.pk)
        self.assertEqual(IntakeBuffer.objects.count(), 1)
        buffer.refresh_from_db()
        self.assertEqual(buffer.message_count, 2)
        self.assertEqual(buffer.message_id, 11)
        self.assertEqual(
            [Update.model_validate(item).update_id for item in buffer.updates],
            [100, 101],
        )

    def test_a_flushed_winning_buffer_is_retried(self):
        # The winning transaction created and immediately flushed its buffer
        # (a direct event), so no open buffer exists when the loser re-reads.
        # The loser must create its own buffer instead of failing the event.
        update = message_update(100)
        create = IntakeBuffer.objects.create
        calls = {"count": 0}

        def create_after_conflict(**kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise IntegrityError("duplicate open buffer")
            return create(**kwargs)

        with (
            patch(
                "django_telegram_q2.telegram.intake._lock_open_buffer",
                return_value=None,
            ),
            patch(
                "django_telegram_q2.telegram.intake.IntakeBuffer.objects.create",
                side_effect=create_after_conflict,
            ),
        ):
            buffer = accept_telegram_message(self.bot, update.message, update)

        self.assertEqual(IntakeBuffer.objects.count(), 1)
        self.assertEqual(buffer.pk, IntakeBuffer.objects.get().pk)

    def test_reraises_when_no_buffer_appears(self):
        update = message_update(100)

        with (
            patch(
                "django_telegram_q2.telegram.intake._lock_open_buffer",
                return_value=None,
            ),
            patch(
                "django_telegram_q2.telegram.intake.IntakeBuffer.objects.create",
                side_effect=IntegrityError("duplicate open buffer"),
            ) as create,
        ):
            with self.assertRaises(IntegrityError):
                accept_telegram_message(self.bot, update.message, update)

        self.assertEqual(create.call_count, BUFFER_CREATE_ATTEMPTS)
        self.assertFalse(IntakeBuffer.objects.exists())


class CommandIntakeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="command-bot",
            telegram_api_token="telegram-token",
            telegram_bot_id=111,
            intake_debounce_seconds=10,
            telegram_usernames=["CommandBot", "AltCommandBot"],
        )

    def test_command_is_not_debounced(self):
        self.assertEqual(
            accept_telegram_update(self.bot, command_update(100)),
            "accepted",
        )

        job = Job.objects.get()
        self.assertEqual(len(job.raw_input), 1)
        self.assertEqual(
            Update.model_validate(job.raw_input[0]).message.text,
            "/start",
        )
        self.assertEqual((job.chat_id, job.user_id, job.message_id), (42, 7, 100))
        self.assertFalse(IntakeBuffer.objects.filter(flushed_at__isnull=True))

    def test_command_flushes_the_open_buffer_first(self):
        accept_telegram_update(self.bot, message_update(100, text="first"))
        accept_telegram_update(self.bot, message_update(101, text="second"))
        accept_telegram_update(self.bot, command_update(102, text="/start now"))

        first, second = Job.objects.order_by("created_at", "id")
        self.assertEqual(update_texts(first.raw_input), ["first", "second"])
        self.assertEqual(
            [Update.model_validate(item).message.text for item in second.raw_input],
            ["/start now"],
        )
        self.assertFalse(IntakeBuffer.objects.filter(flushed_at__isnull=True))

    def test_message_after_a_command_starts_a_new_buffer(self):
        accept_telegram_update(self.bot, message_update(100, text="before"))
        accept_telegram_update(self.bot, command_update(101))
        accept_telegram_update(self.bot, message_update(102, text="after"))

        jobs = list(Job.objects.order_by("created_at", "id"))
        self.assertEqual(
            [update_texts(job.raw_input) for job in jobs],
            [["before"], ["/start"]],
        )
        # The message after the command starts a fresh buffer.
        buffer = IntakeBuffer.objects.get(flushed_at__isnull=True)
        self.assertEqual(update_texts(buffer.updates), ["after"])

    def test_command_for_another_bot_is_ignored(self):
        self.assertEqual(
            accept_telegram_update(self.bot, command_update(100, text="/start@Other")),
            "ignored",
        )

        self.assertFalse(TelegramUpdateReceipt.objects.exists())
        self.assertFalse(IntakeBuffer.objects.exists())
        self.assertFalse(Job.objects.exists())

    def test_command_with_a_known_username_is_accepted(self):
        self.assertTrue(
            accept_telegram_update(
                self.bot,
                command_update(100, text="/start@altcommandbot arg"),
            )
        )

        job = Job.objects.get()
        self.assertEqual(
            Update.model_validate(job.raw_input[0]).message.text,
            "/start@altcommandbot arg",
        )

    def test_command_entity_at_a_non_zero_offset_is_buffered(self):
        update = message_update(
            100,
            text="please /start",
            entities=[{"type": "bot_command", "offset": 7, "length": 6}],
        )

        self.assertEqual(accept_telegram_update(self.bot, update), "accepted")

        self.assertFalse(Job.objects.exists())
        self.assertEqual(
            update_texts(IntakeBuffer.objects.get().updates),
            ["please /start"],
        )

    def test_slash_text_without_an_entity_is_buffered(self):
        self.assertEqual(
            accept_telegram_update(self.bot, message_update(100, text="/x")),
            "accepted",
        )

        self.assertFalse(Job.objects.exists())
        buffer = IntakeBuffer.objects.get()
        self.assertEqual(update_texts(buffer.updates), ["/x"])

    def test_repeated_command_is_accepted_only_once(self):
        update = command_update(100)

        self.assertEqual(accept_telegram_update(self.bot, update), "accepted")
        self.assertEqual(accept_telegram_update(self.bot, update), "duplicate")

        self.assertEqual(Job.objects.count(), 1)
        self.assertEqual(TelegramUpdateReceipt.objects.count(), 1)


class CallbackQueryIntakeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="callback-bot",
            telegram_api_token="telegram-token",
            telegram_bot_id=111,
            intake_debounce_seconds=10,
            telegram_usernames=["CallbackBot"],
        )

    def test_callback_query_creates_a_job_for_the_pressing_user(self):
        self.assertEqual(
            accept_telegram_update(self.bot, callback_update(100)),
            "accepted",
        )

        job = Job.objects.get()
        self.assertEqual((job.chat_id, job.user_id, job.message_id), (-100, 9, 5))
        stored = Update.model_validate(job.raw_input[0])
        self.assertEqual(stored.callback_query.data, "payload")
        self.assertEqual(len(job.raw_input), 1)
        self.assertFalse(IntakeBuffer.objects.filter(flushed_at__isnull=True))

    def test_inaccessible_message_still_identifies_the_subscriber(self):
        self.assertTrue(
            accept_telegram_update(self.bot, callback_update(100, inaccessible=True))
        )

        job = Job.objects.get()
        self.assertEqual((job.chat_id, job.user_id, job.message_id), (-100, 9, 5))

    def test_callback_query_flushes_the_open_buffer_first(self):
        accept_telegram_update(self.bot, message_update(100, user_id=9, text="draft"))
        accept_telegram_update(self.bot, callback_update(101, chat_id=42, user_id=9))

        first, second = Job.objects.order_by("created_at", "id")
        self.assertEqual(update_texts(first.raw_input), ["draft"])
        self.assertIsNotNone(Update.model_validate(second.raw_input[0]).callback_query)

    def test_mixed_events_keep_the_subscriber_order(self):
        accept_telegram_update(self.bot, message_update(100, user_id=9, text="A"))
        accept_telegram_update(self.bot, message_update(101, user_id=9, text="B"))
        accept_telegram_update(self.bot, command_update(102, user_id=9, text="/start"))
        accept_telegram_update(self.bot, message_update(103, user_id=9, text="C"))
        accept_telegram_update(self.bot, callback_update(104, chat_id=42, user_id=9))

        jobs = list(Job.objects.order_by("created_at", "id"))
        self.assertEqual(len(jobs), 4)
        self.assertEqual(update_texts(jobs[0].raw_input), ["A", "B"])
        self.assertEqual(update_texts(jobs[1].raw_input), ["/start"])
        self.assertEqual(update_texts(jobs[2].raw_input), ["C"])
        self.assertIsNotNone(Update.model_validate(jobs[3].raw_input[0]).callback_query)

    def test_events_of_different_subscribers_do_not_mix(self):
        accept_telegram_update(self.bot, message_update(100, user_id=9, text="mine"))
        accept_telegram_update(self.bot, command_update(101, user_id=10))
        accept_telegram_update(self.bot, callback_update(102, user_id=11))

        jobs = Job.objects.order_by("created_at", "id")
        self.assertEqual([job.user_id for job in jobs], [10, 11])
        buffer = IntakeBuffer.objects.get(flushed_at__isnull=True)
        self.assertEqual(buffer.user_id, 9)
        self.assertEqual(update_texts(buffer.updates), ["mine"])

    def test_repeated_callback_query_is_accepted_only_once(self):
        update = callback_update(100)

        self.assertEqual(accept_telegram_update(self.bot, update), "accepted")
        self.assertEqual(accept_telegram_update(self.bot, update), "duplicate")

        self.assertEqual(Job.objects.count(), 1)

    def test_inline_only_callback_query_is_ignored(self):
        update = callback_update(100, inline=True)

        self.assertEqual(accept_telegram_update(self.bot, update), "ignored")
        self.assertFalse(TelegramUpdateReceipt.objects.exists())
        self.assertFalse(Job.objects.exists())


class StaleBotInstanceTests(TestCase):
    """Intake decides on the current Bot row, never on a caller's instance."""

    def setUp(self):
        self.bot = Bot.objects.create(
            name="stale-bot",
            telegram_api_token="telegram-token",
            telegram_bot_id=111,
            telegram_usernames=["StaleBot"],
        )

    def stale(self) -> Bot:
        """Return an instance that still holds a usable identity."""
        instance = Bot.objects.get(pk=self.bot.pk)
        self.assertEqual(instance.telegram_usernames, ["StaleBot"])
        return instance

    def test_identity_invalidated_after_the_read_is_refused(self):
        stale = self.stale()
        Bot.objects.filter(pk=self.bot.pk).update(telegram_usernames=[])

        self.assertEqual(
            accept_telegram_update(stale, message_update(100)),
            "unavailable",
        )
        self.assertFalse(TelegramUpdateReceipt.objects.exists())
        self.assertFalse(IntakeBuffer.objects.exists())

    def test_token_change_after_the_read_is_refused(self):
        stale = self.stale()
        self.bot.telegram_api_token = "654321:NEW-TOKEN"
        self.bot.save()

        self.assertEqual(
            accept_telegram_update(stale, command_update(100)),
            "unavailable",
        )
        self.assertFalse(TelegramUpdateReceipt.objects.exists())
        self.assertFalse(Job.objects.exists())

    def test_disabled_bot_after_the_read_is_refused(self):
        stale = self.stale()
        Bot.objects.filter(pk=self.bot.pk).update(enabled=False)

        self.assertEqual(
            accept_telegram_update(stale, message_update(100)),
            "unavailable",
        )
        self.assertFalse(TelegramUpdateReceipt.objects.exists())

    def test_rotated_webhook_secret_is_refused(self):
        stale = self.stale()
        stale_secret = stale.webhook_secret
        Bot.objects.filter(pk=self.bot.pk).update(
            webhook_secret=generate_webhook_secret()
        )

        self.assertEqual(
            accept_telegram_update(
                stale,
                message_update(100),
                webhook_secret=stale_secret,
            ),
            "unavailable",
        )
        self.assertFalse(TelegramUpdateReceipt.objects.exists())

    def test_intake_does_not_lock_the_shared_bot_row(self):
        stale = self.stale()

        with patch.object(
            Bot.objects,
            "select_for_update",
            side_effect=AssertionError("the Bot row must not be locked"),
        ):
            result = accept_telegram_update(
                stale,
                message_update(100),
                webhook_secret=stale.webhook_secret,
            )

        self.assertEqual(result, "accepted")

    def test_current_webhook_secret_is_accepted(self):
        stale = self.stale()

        self.assertEqual(
            accept_telegram_update(
                stale,
                message_update(100),
                webhook_secret=stale.webhook_secret,
            ),
            "accepted",
        )
        self.assertTrue(TelegramUpdateReceipt.objects.exists())


class PerBotIntakeSettingsTests(TestCase):
    """Each Bot controls its own window; the message clock decides."""

    def create_bot(self, name: str, **overrides) -> Bot:
        values = {
            "name": name,
            "telegram_api_token": "telegram-token",
            "telegram_bot_id": 111,
            "telegram_usernames": ["SettingsBot"],
        }
        values.update(overrides)
        return Bot.objects.create(**values)

    def job_texts(self) -> list[list[str]]:
        return [
            update_texts(job.raw_input)
            for job in Job.objects.order_by("created_at", "id")
        ]

    def test_zero_debounce_creates_a_job_for_every_update(self):
        bot = self.create_bot("immediate-bot")

        self.assertEqual(
            accept_telegram_update(bot, message_update(100, text="first")),
            "accepted",
        )
        self.assertEqual(
            accept_telegram_update(bot, message_update(101, text="second")),
            "accepted",
        )

        self.assertEqual(self.job_texts(), [["first"], ["second"]])
        self.assertFalse(IntakeBuffer.objects.filter(flushed_at__isnull=True))
        self.assertFalse(
            Schedule.objects.filter(
                func="django_telegram_q2.telegram.tasks._flush_due_buffer"
            ).exists()
        )

    def test_zero_debounce_flushes_an_existing_buffer_first(self):
        bot = self.create_bot("switch-bot", intake_debounce_seconds=10)
        accept_telegram_update(bot, message_update(100, text="buffered"))

        bot.intake_debounce_seconds = 0
        bot.save(update_fields=["intake_debounce_seconds"])
        accept_telegram_update(bot, message_update(101, text="immediate"))

        self.assertEqual(self.job_texts(), [["buffered"], ["immediate"]])
        self.assertFalse(IntakeBuffer.objects.filter(flushed_at__isnull=True))

    def test_grouping_uses_the_acceptance_clock(self):
        bot = self.create_bot("clock-bot", intake_debounce_seconds=10)

        # The Telegram timestamps are far apart and even reversed; only the
        # local acceptance time may decide the group.
        accept_telegram_update(bot, message_update(100, date=999999999, text="first"))
        accept_telegram_update(bot, message_update(101, date=1000, text="second"))

        self.assertFalse(Job.objects.exists())
        buffer = IntakeBuffer.objects.get()
        self.assertEqual(update_texts(buffer.updates), ["first", "second"])

    def test_delayed_message_is_grouped_by_acceptance_time(self):
        bot = self.create_bot("delayed-bot", intake_debounce_seconds=10)
        now_ts = int(timezone.now().timestamp())

        accept_telegram_update(
            bot,
            message_update(100, date=now_ts - 3600, text="delayed"),
        )
        accept_telegram_update(
            bot,
            message_update(101, date=now_ts, text="fresh"),
        )

        self.assertFalse(Job.objects.exists())
        self.assertEqual(
            update_texts(IntakeBuffer.objects.get().updates),
            ["delayed", "fresh"],
        )

    def test_grouping_ignores_equal_and_out_of_order_message_timestamps(self):
        bot = self.create_bot("timestamps-bot", intake_debounce_seconds=10)

        accept_telegram_update(bot, message_update(100, date=2000, text="first"))
        accept_telegram_update(bot, message_update(101, date=2000, text="same"))
        accept_telegram_update(bot, message_update(102, date=1000, text="older"))

        self.assertFalse(Job.objects.exists())
        self.assertEqual(
            update_texts(IntakeBuffer.objects.get().updates),
            ["first", "same", "older"],
        )

    def test_message_just_before_the_interval_is_grouped(self):
        bot = self.create_bot("just-before-bot", intake_debounce_seconds=10)
        started = timezone.now()

        with patch(
            "django_telegram_q2.telegram.intake.timezone.now",
            return_value=started,
        ):
            accept_telegram_update(bot, message_update(100, text="first"))

        with patch(
            "django_telegram_q2.telegram.intake.timezone.now",
            return_value=started + timedelta(seconds=10) - timedelta(microseconds=1),
        ):
            accept_telegram_update(bot, message_update(101, text="second"))

        self.assertFalse(Job.objects.exists())
        self.assertEqual(
            update_texts(IntakeBuffer.objects.get().updates),
            ["first", "second"],
        )

    def test_message_at_the_interval_starts_a_new_buffer(self):
        bot = self.create_bot("boundary-bot", intake_debounce_seconds=10)
        started = timezone.now()

        with patch(
            "django_telegram_q2.telegram.intake.timezone.now",
            return_value=started,
        ):
            accept_telegram_update(bot, message_update(100, text="first"))

        with patch(
            "django_telegram_q2.telegram.intake.timezone.now",
            return_value=started + timedelta(seconds=10),
        ):
            accept_telegram_update(bot, message_update(101, text="second"))

        self.assertEqual(self.job_texts(), [["first"]])
        self.assertEqual(
            update_texts(IntakeBuffer.objects.get(flushed_at__isnull=True).updates),
            ["second"],
        )

    def test_message_beyond_the_acceptance_window_starts_a_new_buffer(self):
        bot = self.create_bot("split-bot", intake_debounce_seconds=10)
        started = timezone.now()

        with patch(
            "django_telegram_q2.telegram.intake.timezone.now",
            return_value=started,
        ):
            accept_telegram_update(bot, message_update(100, date=2000, text="first"))

        with patch(
            "django_telegram_q2.telegram.intake.timezone.now",
            return_value=started + timedelta(seconds=11),
        ):
            accept_telegram_update(bot, message_update(101, date=1000, text="second"))

        self.assertEqual(self.job_texts(), [["first"]])
        self.assertEqual(
            update_texts(IntakeBuffer.objects.get(flushed_at__isnull=True).updates),
            ["second"],
        )

    def test_periodic_flush_applies_each_bot_window(self):
        slow = self.create_bot("slow-bot", intake_debounce_seconds=3600)
        immediate = self.create_bot("eventual-bot")
        now = timezone.now()
        # A far-future message timestamp must not make the slow buffer due.
        future_ts = int((now + timedelta(hours=1)).timestamp())
        slow_buffer = IntakeBuffer.objects.create(
            bot=slow,
            chat_id=1,
            user_id=1,
            updates=[stored_update(100, "slow")],
            last_message_ts=future_ts,
            last_received_at=now,
        )
        immediate_buffer = IntakeBuffer.objects.create(
            bot=immediate,
            chat_id=1,
            user_id=1,
            updates=[stored_update(101, "immediate")],
            last_message_ts=future_ts,
            last_received_at=now - timedelta(seconds=60),
        )

        from ..tasks import telegram_flush_intake_buffers

        telegram_flush_intake_buffers()

        slow_buffer.refresh_from_db()
        immediate_buffer.refresh_from_db()
        self.assertIsNone(slow_buffer.flushed_at)
        self.assertIsNotNone(immediate_buffer.flushed_at)
        self.assertEqual(self.job_texts(), [["immediate"]])

    def test_changing_debounce_flushes_an_open_buffer(self):
        bot = self.create_bot("shrinking-bot", intake_debounce_seconds=3600)
        buffer = IntakeBuffer.objects.create(
            bot=bot,
            chat_id=1,
            user_id=1,
            updates=[stored_update(100, "pending")],
            last_message_ts=int((timezone.now() + timedelta(hours=1)).timestamp()),
            last_received_at=timezone.now() - timedelta(seconds=60),
        )

        bot.intake_debounce_seconds = 0
        bot.save(update_fields=["intake_debounce_seconds"])

        from ..tasks import telegram_flush_intake_buffers

        telegram_flush_intake_buffers()

        buffer.refresh_from_db()
        self.assertIsNotNone(buffer.flushed_at)
        self.assertEqual(self.job_texts(), [["pending"]])
