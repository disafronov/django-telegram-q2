from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import MagicMock, patch

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramConflictError,
    TelegramServerError,
)
from aiogram.methods import GetUpdates, SetMessageReaction
from aiogram.types import BotFullInfo, Update, WebhookInfo
from aiogram.utils.serialization import deserialize_telegram_object_to_python
from django.test import TestCase, override_settings
from django.utils import timezone

from ..intake import accept_telegram_update
from ..models import Bot, IntakeBuffer, Job, TelegramUpdateReceipt
from ..tasks import (
    refresh_bot_identity,
    telegram_ack,
    telegram_deliver,
    telegram_ingest,
    telegram_setup,
)

_TOKEN = "123456:ABC-DEF1234abcdef"
_OTHER_TOKEN = "654321:ZYX-WVU9876fedcba"


def make_update(
    update_id: int,
    *,
    text: str | None = "hello",
    entities: list[dict] | None = None,
    message_id: int = 7,
    chat_id: int = 123,
    date: int = 1700000000,
) -> Update:
    """Build an aiogram Update containing a single text-capable message."""
    message = {
        "message_id": message_id,
        "date": date,
        "chat": {"id": chat_id, "type": "private"},
        "from": {"id": 7, "is_bot": False, "first_name": "Alice"},
    }
    if text is not None:
        message["text"] = text
    if entities is not None:
        message["entities"] = entities
    return Update.model_validate({"update_id": update_id, "message": message})


def command_entities(text: str) -> list[dict]:
    """Return a leading ``bot_command`` entity for the command token of *text*."""
    token = text.split(" ", 1)[0]
    return [{"type": "bot_command", "offset": 0, "length": len(token)}]


def make_command(
    update_id: int,
    *,
    text: str = "/start",
    message_id: int = 7,
    chat_id: int = 123,
) -> Update:
    """Build an aiogram Update containing a single bot command message."""
    return make_update(
        update_id,
        text=text,
        entities=command_entities(text),
        message_id=message_id,
        chat_id=chat_id,
    )


def make_callback(
    update_id: int,
    *,
    data: str = "payload",
    message_id: int = 7,
    chat_id: int = 123,
    user_id: int = 7,
) -> Update:
    """Build an aiogram Update containing a callback query."""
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


def update_payload(update: Update) -> dict:
    """Serialize an update the same way the intake layer stores it."""
    return deserialize_telegram_object_to_python(
        update,
        include_api_method_name=False,
    )


def restored_updates(payloads: list[dict]) -> list[Update]:
    """Restore native updates from stored JSON payloads."""
    return [Update.model_validate(payload) for payload in payloads]


def message_texts(payloads: list[dict]) -> list[str]:
    """Return the message texts from stored payloads, in order."""
    return [update.message.text for update in restored_updates(payloads)]


def make_webhook_info(
    *,
    url: str = "",
    pending: int = 0,
    last_error: str | None = None,
    allowed_updates: list[str] | None = None,
) -> WebhookInfo:
    return WebhookInfo(
        url=url,
        has_custom_certificate=False,
        pending_update_count=pending,
        last_error_message=last_error,
        allowed_updates=allowed_updates,
    )


def make_bot_info(
    username: str | None = "TaskBot",
    *,
    active_usernames: list[str] | None = None,
) -> BotFullInfo:
    """Build the ``getMe`` result of the installed aiogram version."""
    return BotFullInfo(
        id=123,
        is_bot=True,
        first_name="Task Bot",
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
        active_usernames=active_usernames,
    )


class PipelineTaskBranchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.now = datetime.now(dt_timezone.utc)
        cls.bot = Bot.objects.create(
            name="task-bot",
            telegram_api_token=_TOKEN,
            telegram_bot_id=123,
            telegram_usernames=["TaskBot"],
            intake_debounce_seconds=10,
        )

    @patch(
        "django_telegram_q2.telegram.tasks.Bot.objects.select_for_update",
        return_value=Bot.objects.none(),
    )
    def test_ingest_skips_bot_locked_by_another_worker(self, mock_sfu):
        telegram_ingest()

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_update_offset, 0)
        self.assertFalse(Job.objects.exists())

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_ingest_skips_a_bot_invalidated_after_iteration(self, run_bot):
        locked = Bot(
            pk=self.bot.pk,
            name=self.bot.name,
            telegram_api_token=self.bot.telegram_api_token,
            telegram_bot_id=self.bot.telegram_bot_id,
            telegram_usernames=[],
        )
        with patch(
            "django_telegram_q2.telegram.tasks.Bot.objects.select_for_update"
        ) as select_for_update:
            select_for_update.return_value.filter.return_value.first.return_value = (
                locked
            )

            telegram_ingest()

        run_bot.assert_not_called()
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_update_offset, 0)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_ingest_skips_bot_deleted_between_transactions(self, run_bot):
        def _delete_and_return(_token, _action):
            self.bot.delete()
            return [make_update(10)]

        run_bot.side_effect = _delete_and_return

        telegram_ingest()

        self.assertFalse(Job.objects.exists())

    @patch("aiogram.Bot.get_updates", autospec=True)
    def test_ingest_skips_when_offset_already_advanced(self, get_updates):
        self.bot.telegram_update_offset = 100
        self.bot.save(update_fields=["telegram_update_offset"])
        get_updates.return_value = [Update(update_id=50)]

        telegram_ingest()

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_update_offset, 100)
        self.assertFalse(Job.objects.exists())

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_ingest_skips_offset_already_advanced_inside_merged_block(self, run_bot):
        self.bot.telegram_update_offset = 0
        self.bot.save(update_fields=["telegram_update_offset"])

        def advance_offset_and_return(_token, _action):
            Bot.objects.filter(pk=self.bot.pk).update(telegram_update_offset=20)
            return [make_update(15)]

        run_bot.side_effect = advance_offset_and_return

        telegram_ingest()

        self.bot.refresh_from_db()
        # Offset advanced by the concurrent worker, not by this cycle
        self.assertEqual(self.bot.telegram_update_offset, 20)
        self.assertFalse(Job.objects.exists())

    @patch("aiogram.Bot.get_updates", autospec=True, return_value=[])
    def test_ingest_no_updates_leaves_offset_unchanged(self, get_updates):
        telegram_ingest()

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_update_offset, 0)
        get_updates.assert_awaited_once()
        self.assertEqual(
            get_updates.await_args.kwargs,
            {
                "offset": None,
                "timeout": 10,
                "allowed_updates": ["message", "callback_query"],
            },
        )

    @patch(
        "aiogram.Bot.get_updates",
        autospec=True,
        return_value=[Update(update_id=10)],
    )
    def test_ingest_with_only_non_message_updates_creates_no_jobs(self, get_updates):
        telegram_ingest()

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_update_offset, 11)
        self.assertFalse(Job.objects.exists())

    @patch("aiogram.Bot.get_updates", autospec=True)
    def test_ingest_ignores_non_prompt_messages(self, get_updates):
        get_updates.return_value = [
            make_update(10, text="   ", message_id=8),
            make_update(11, text=None, message_id=9),
            make_update(12, text="hello", message_id=10),
        ]

        telegram_ingest()

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_update_offset, 13)
        buffer = IntakeBuffer.objects.get()
        self.assertEqual(message_texts(buffer.updates), ["hello"])
        self.assertFalse(Job.objects.exists())

    @patch("aiogram.Bot.get_updates", autospec=True)
    def test_ingest_accepts_commands_and_callback_queries(self, get_updates):
        get_updates.return_value = [
            make_update(10, text="hello", message_id=7),
            make_command(11, message_id=8),
            make_callback(12, message_id=9),
        ]

        telegram_ingest()

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_update_offset, 13)
        jobs = list(Job.objects.order_by("created_at", "id"))
        self.assertEqual(
            [job.raw_input[0]["message"]["text"] for job in jobs[:2]],
            ["hello", "/start"],
        )
        self.assertIn("callback_query", jobs[2].raw_input[0])
        self.assertFalse(IntakeBuffer.objects.filter(flushed_at__isnull=True).exists())

    @patch("django_telegram_q2.telegram.tasks.logger")
    @patch("aiogram.Bot.get_updates", autospec=True)
    def test_ingest_skips_non_message_update(self, get_updates, logger):
        get_updates.return_value = [Update(update_id=10), make_update(11)]

        telegram_ingest()

        self.assertEqual(message_texts(IntakeBuffer.objects.get().updates), ["hello"])
        self.assertFalse(Job.objects.exists())
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_update_offset, 12)

    @patch("aiogram.Bot.get_updates", autospec=True)
    def test_ingest_skips_update_already_accepted_by_webhook(self, get_updates):
        update = make_update(11)
        accept_telegram_update(self.bot, update)
        get_updates.return_value = [update]

        telegram_ingest()

        buffer = IntakeBuffer.objects.get()
        self.assertEqual(message_texts(buffer.updates), ["hello"])
        self.assertEqual(buffer.message_count, 1)
        self.assertEqual(TelegramUpdateReceipt.objects.count(), 1)
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_update_offset, 12)

    @patch("django_telegram_q2.telegram.tasks.logger")
    @patch("aiogram.Bot.get_updates", autospec=True)
    def test_ingest_logs_bot_failure(self, get_updates, logger):
        get_updates.side_effect = TelegramServerError(GetUpdates(), "telegram down")

        telegram_ingest()

        logger.error.assert_called_once()

    @patch("django_telegram_q2.telegram.tasks.logger")
    @patch("aiogram.Bot.get_updates", autospec=True)
    def test_ingest_logs_warning_on_409_conflict(self, get_updates, logger):
        get_updates.side_effect = TelegramConflictError(
            GetUpdates(), "Conflict: terminated by setWebhook request"
        )

        telegram_ingest()

        logger.warning.assert_called_once()
        logger.error.assert_not_called()

    @patch("django_telegram_q2.telegram.tasks.logger")
    @patch("aiogram.Bot.get_updates", autospec=True)
    def test_ingest_logs_error_on_unexpected_exception(self, get_updates, logger):
        get_updates.side_effect = ValueError("unexpected error")

        telegram_ingest()

        logger.error.assert_called_once()

    @patch("django_telegram_q2.telegram.tasks.logger")
    @patch(
        "django_telegram_q2.telegram.tasks.Bot.objects.filter",
        side_effect=RuntimeError("db down"),
    )
    def test_ingest_logs_global_failure(self, filter_mock, logger):
        telegram_ingest()

        logger.critical.assert_called_once()

    def assert_updates_were_dropped(self) -> None:
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_update_offset, 0)
        self.assertFalse(IntakeBuffer.objects.exists())
        self.assertFalse(Job.objects.exists())
        self.assertFalse(TelegramUpdateReceipt.objects.exists())

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_ingest_drops_updates_when_the_token_changed(self, run_bot):
        def replace_token(_token, _action):
            Bot.objects.filter(pk=self.bot.pk).update(telegram_api_token=_OTHER_TOKEN)
            return [make_update(10)]

        run_bot.side_effect = replace_token

        telegram_ingest()

        self.assertEqual(run_bot.call_args.args[0], _TOKEN)
        self.assert_updates_were_dropped()

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_ingest_drops_updates_when_the_bot_was_disabled(self, run_bot):
        def disable_bot(_token, _action):
            Bot.objects.filter(pk=self.bot.pk).update(enabled=False)
            return [make_update(10)]

        run_bot.side_effect = disable_bot

        telegram_ingest()

        self.assert_updates_were_dropped()

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_ingest_drops_updates_when_the_identity_was_invalidated(self, run_bot):
        def invalidate_identity(_token, _action):
            Bot.objects.filter(pk=self.bot.pk).update(telegram_usernames=[])
            return [make_update(10)]

        run_bot.side_effect = invalidate_identity

        telegram_ingest()

        self.assert_updates_were_dropped()

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_ingest_keeps_the_offset_when_the_token_changed(self, run_bot):
        self.bot.telegram_update_offset = 50
        self.bot.save(update_fields=["telegram_update_offset"])

        def replace_token(_token, _action):
            Bot.objects.filter(pk=self.bot.pk).update(telegram_api_token=_OTHER_TOKEN)
            return [make_update(60), make_update(61)]

        run_bot.side_effect = replace_token

        telegram_ingest()

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_update_offset, 50)
        self.assertFalse(TelegramUpdateReceipt.objects.exists())

    @override_settings(BASE_URL="https://example.com")
    @patch("aiogram.Bot.get_updates", autospec=True, return_value=[])
    def test_ingest_skips_bot_with_active_webhook(self, get_updates):
        self.bot.webhook_enabled_at = self.now
        self.bot.save(update_fields=["webhook_enabled_at"])

        telegram_ingest()

        get_updates.assert_not_awaited()
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_update_offset, 0)


class WebhookManagementTests(TestCase):
    """Tests for _manage_webhook_for_bot called inside telegram_setup."""

    @classmethod
    def setUpTestData(cls):
        cls.now = datetime.now(dt_timezone.utc)
        cls.bot = Bot.objects.create(
            name="webhook-bot",
            telegram_api_token=_TOKEN,
            telegram_bot_id=123,
        )

    def setUp(self):
        # telegram_setup always calls getMe, so every setup test needs it.
        patcher = patch(
            "aiogram.Bot.get_me",
            autospec=True,
            return_value=make_bot_info("WebhookBot"),
        )
        self.get_me = patcher.start()
        self.addCleanup(patcher.stop)

    @override_settings(BASE_URL="https://example.com")
    @patch("aiogram.Bot.get_webhook_info", autospec=True)
    @patch("aiogram.Bot.set_webhook", autospec=True, return_value=True)
    def test_webhook_auto_registers_when_not_set(
        self,
        mock_set,
        mock_info,
    ):
        mock_info.return_value = make_webhook_info(url="", pending=0)

        telegram_setup()

        self.bot.refresh_from_db()
        mock_set.assert_awaited_once()
        self.assertEqual(
            mock_set.await_args.kwargs,
            {
                "url": "https://example.com/webhook/",
                "secret_token": self.bot.webhook_secret,
                "drop_pending_updates": False,
                "allowed_updates": ["message", "callback_query"],
            },
        )
        self.assertIsNotNone(self.bot.webhook_enabled_at)
        self.assertIsNone(self.bot.webhook_disabled_at)
        self.assertEqual(self.bot.telegram_usernames, ["WebhookBot"])

    @override_settings(BASE_URL="https://example.com")
    @patch(
        "django_telegram_q2.telegram.tasks.fetch_bot_identity",
        return_value=(123, ["WebhookBot"]),
    )
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_setup_manages_multiple_bots_with_separate_tokens(
        self,
        run_bot,
        fetch_identity,
    ):
        second_bot = Bot.objects.create(
            name="webhook-bot-2",
            telegram_api_token=_OTHER_TOKEN,
        )
        run_bot.side_effect = lambda _token, _action: make_webhook_info(
            url="https://example.com/webhook/", pending=0
        )

        telegram_setup()

        self.assertEqual(
            [call.args[0].pk for call in fetch_identity.call_args_list],
            [self.bot.pk, second_bot.pk],
        )
        self.assertEqual(
            [call.args[0] for call in run_bot.call_args_list],
            [self.bot.telegram_api_token, second_bot.telegram_api_token],
        )
        self.bot.refresh_from_db()
        second_bot.refresh_from_db()
        self.assertIsNotNone(self.bot.webhook_enabled_at)
        self.assertIsNotNone(second_bot.webhook_enabled_at)

    @override_settings(BASE_URL="https://example.com")
    @patch("aiogram.Bot.get_webhook_info", autospec=True)
    @patch("aiogram.Bot.set_webhook", autospec=True)
    def test_webhook_skips_re_registration_when_healthy(
        self,
        mock_set,
        mock_info,
    ):
        mock_info.return_value = make_webhook_info(
            url="https://example.com/webhook/", pending=0
        )

        telegram_setup()

        mock_set.assert_not_awaited()
        self.bot.refresh_from_db()
        # webhook_enabled_at is set because it was None and webhook is healthy
        self.assertIsNotNone(self.bot.webhook_enabled_at)
        self.assertIsNone(self.bot.webhook_disabled_at)

    @override_settings(BASE_URL="https://example.com")
    @patch("aiogram.Bot.get_webhook_info", autospec=True)
    @patch("aiogram.Bot.delete_webhook", autospec=True, return_value=True)
    def test_webhook_falls_back_when_pending_threshold_exceeded(
        self,
        mock_delete,
        mock_info,
    ):
        mock_info.return_value = make_webhook_info(
            url="https://example.com/webhook/", pending=10
        )

        telegram_setup()

        mock_delete.assert_awaited_once()
        self.assertEqual(
            mock_delete.await_args.kwargs,
            {"drop_pending_updates": False},
        )
        self.bot.refresh_from_db()
        self.assertIsNone(self.bot.webhook_enabled_at)
        self.assertIsNotNone(self.bot.webhook_disabled_at)

    @override_settings(BASE_URL="https://example.com")
    @patch("aiogram.Bot.get_webhook_info", autospec=True)
    @patch("aiogram.Bot.set_webhook", autospec=True)
    def test_webhook_re_registers_when_allowed_updates_are_stale(
        self,
        mock_set,
        mock_info,
    ):
        mock_info.return_value = make_webhook_info(
            url="https://example.com/webhook/",
            pending=0,
            allowed_updates=["message"],
        )

        telegram_setup()

        mock_set.assert_awaited_once()
        self.assertEqual(
            mock_set.await_args.kwargs["allowed_updates"],
            ["message", "callback_query"],
        )

    @override_settings(BASE_URL="https://example.com")
    @patch("aiogram.Bot.get_webhook_info", autospec=True)
    @patch("aiogram.Bot.set_webhook", autospec=True)
    def test_webhook_accepts_a_wider_allowed_updates_set(
        self,
        mock_set,
        mock_info,
    ):
        mock_info.return_value = make_webhook_info(
            url="https://example.com/webhook/",
            pending=0,
            allowed_updates=["message", "callback_query", "edited_message"],
        )

        telegram_setup()

        mock_set.assert_not_awaited()
        self.bot.refresh_from_db()
        self.assertIsNotNone(self.bot.webhook_enabled_at)

    @override_settings(BASE_URL="https://example.com")
    @patch("aiogram.Bot.get_webhook_info", autospec=True)
    @patch("aiogram.Bot.set_webhook", autospec=True)
    def test_setup_skips_a_bot_without_an_identity(
        self,
        mock_set,
        mock_info,
    ):
        self.get_me.side_effect = TelegramServerError(GetUpdates(), "telegram down")

        telegram_setup()

        mock_info.assert_not_awaited()
        mock_set.assert_not_awaited()
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_usernames, [])
        self.assertIsNone(self.bot.webhook_enabled_at)

    @override_settings(BASE_URL="https://example.com")
    @patch("django_telegram_q2.telegram.tasks.logger")
    @patch("aiogram.Bot.get_webhook_info", autospec=True)
    @patch("aiogram.Bot.set_webhook", autospec=True)
    def test_setup_skips_a_bot_whose_get_me_reports_no_username(
        self,
        mock_set,
        mock_info,
        logger,
    ):
        self.get_me.return_value = make_bot_info(username=None, active_usernames=[])

        telegram_setup()

        mock_info.assert_not_awaited()
        mock_set.assert_not_awaited()
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_usernames, [])
        logger.warning.assert_called()

    @patch("django_telegram_q2.telegram.tasks.fetch_bot_identity")
    def test_identity_from_a_replaced_token_is_discarded(self, fetch_identity):
        self.bot.telegram_usernames = []
        self.bot.save()

        def replace_token(*_args, **_kwargs):
            Bot.objects.filter(pk=self.bot.pk).update(
                telegram_api_token=_OTHER_TOKEN,
                telegram_usernames=[],
            )
            return (123, ["StaleBot"])

        fetch_identity.side_effect = replace_token

        self.assertFalse(refresh_bot_identity(self.bot))
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_usernames, [])

    @override_settings(BASE_URL="https://example.com")
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_webhook_state_is_not_written_after_a_token_change(self, run_bot):
        self.bot.webhook_enabled_at = None
        self.bot.save()
        calls: list[str] = []

        def replace_token(token, _action):
            calls.append(token)
            if len(calls) == 1:
                return (123, ["WebhookBot"])
            if len(calls) == 2:
                # The token changes while getWebhookInfo is in flight.
                Bot.objects.filter(pk=self.bot.pk).update(
                    telegram_api_token=_OTHER_TOKEN
                )
                return make_webhook_info(url="", pending=0)
            return True

        run_bot.side_effect = replace_token

        telegram_setup()

        self.bot.refresh_from_db()
        self.assertIsNone(self.bot.webhook_enabled_at)
        self.assertIsNone(self.bot.webhook_disabled_at)
        self.assertEqual(calls, [_TOKEN, _TOKEN, _TOKEN])

    @override_settings(BASE_URL="https://example.com")
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_webhook_fallback_state_is_not_written_after_a_token_change(
        self,
        run_bot,
    ):
        self.bot.webhook_enabled_at = None
        self.bot.save()
        calls: list[str] = []

        def replace_token(token, action):
            calls.append(token)
            if len(calls) == 1:
                return (123, ["WebhookBot"])
            if len(calls) == 2:
                return make_webhook_info(url="")
            if len(calls) == 3:
                raise TelegramAPIError(GetUpdates(), "API down")
            # The token changes while deleteWebhook is in flight.
            Bot.objects.filter(pk=self.bot.pk).update(telegram_api_token=_OTHER_TOKEN)
            return True

        run_bot.side_effect = replace_token

        telegram_setup()

        self.bot.refresh_from_db()
        self.assertIsNone(self.bot.webhook_disabled_at)
        self.assertEqual(len(calls), 4)

    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_disabled_bot_state_is_not_written_after_a_token_change(self, run_bot):
        self.bot.enabled = False
        self.bot.webhook_enabled_at = self.now
        self.bot.telegram_bot_id = 123
        self.bot.telegram_usernames = ["WebhookBot"]
        self.bot.save()
        calls: list[str] = []

        def replace_token(token, _action):
            calls.append(token)
            if len(calls) == 1:
                return (123, ["WebhookBot"])
            # The token changes while deleteWebhook is in flight.
            Bot.objects.filter(pk=self.bot.pk).update(telegram_api_token=_OTHER_TOKEN)
            return True

        run_bot.side_effect = replace_token

        telegram_setup()

        self.bot.refresh_from_db()
        self.assertEqual(len(calls), 2)
        self.assertIsNotNone(self.bot.webhook_enabled_at)

    @override_settings(BASE_URL="https://example.com")
    @patch("aiogram.Bot.get_webhook_info", autospec=True)
    @patch("aiogram.Bot.set_webhook", autospec=True)
    def test_setup_replaces_the_stored_usernames(
        self,
        mock_set,
        mock_info,
    ):
        self.bot.telegram_usernames = ["OldBot"]
        self.bot.save()
        self.get_me.return_value = make_bot_info(
            "NewBot",
            active_usernames=["NewBot", "AltNewBot"],
        )
        mock_info.return_value = make_webhook_info(
            url="https://example.com/webhook/", pending=0
        )

        telegram_setup()

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_usernames, ["NewBot", "AltNewBot"])
        mock_set.assert_not_awaited()

    @override_settings(BASE_URL="https://example.com")
    @patch("aiogram.Bot.get_webhook_info", autospec=True)
    @patch("aiogram.Bot.set_webhook", autospec=True)
    def test_setup_keeps_the_identity_when_get_me_fails(
        self,
        mock_set,
        mock_info,
    ):
        self.bot.telegram_usernames = ["WebhookBot"]
        self.bot.save()
        self.get_me.side_effect = TelegramServerError(GetUpdates(), "telegram down")
        mock_info.return_value = make_webhook_info(
            url="https://example.com/webhook/", pending=0
        )

        telegram_setup()

        mock_info.assert_awaited_once()
        mock_set.assert_not_awaited()
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_usernames, ["WebhookBot"])

    @override_settings(BASE_URL="https://example.com")
    @patch("aiogram.Bot.get_webhook_info", autospec=True)
    @patch("aiogram.Bot.set_webhook", autospec=True, return_value=True)
    def test_webhook_re_registers_on_last_error(
        self,
        mock_set,
        mock_info,
    ):
        mock_info.return_value = make_webhook_info(
            url="https://example.com/webhook/",
            pending=0,
            last_error="Wrong URL",
        )

        telegram_setup()

        mock_set.assert_awaited_once()
        self.bot.refresh_from_db()
        self.assertIsNotNone(self.bot.webhook_enabled_at)
        self.assertIsNone(self.bot.webhook_disabled_at)

    @override_settings(BASE_URL="https://example.com")
    @patch("aiogram.Bot.get_webhook_info", autospec=True)
    @patch("aiogram.Bot.set_webhook", autospec=True)
    @patch("aiogram.Bot.delete_webhook", autospec=True, return_value=True)
    def test_webhook_falls_back_when_registration_fails(
        self,
        mock_delete,
        mock_set,
        mock_info,
    ):
        mock_info.return_value = make_webhook_info(url="", pending=0)
        mock_set.side_effect = TelegramAPIError(GetUpdates(), "API down")

        telegram_setup()

        mock_delete.assert_awaited_once()
        self.assertEqual(
            mock_delete.await_args.kwargs,
            {"drop_pending_updates": False},
        )
        self.bot.refresh_from_db()
        self.assertIsNotNone(self.bot.webhook_disabled_at)

    @override_settings(BASE_URL="https://example.com")
    @patch("aiogram.Bot.get_webhook_info", autospec=True)
    def test_webhook_respects_cooldown_after_fallback(
        self,
        mock_info,
    ):
        self.bot.webhook_disabled_at = self.now
        self.bot.save(update_fields=["webhook_disabled_at"])

        telegram_setup()

        # Cooldown (300s) is active — no webhook API calls
        mock_info.assert_not_awaited()

    @override_settings(BASE_URL="https://example.com")
    @patch("aiogram.Bot.get_webhook_info", autospec=True)
    @patch("aiogram.Bot.set_webhook", autospec=True)
    def test_webhook_retries_after_cooldown_expires(
        self,
        mock_set,
        mock_info,
    ):
        past = self.now - timedelta(seconds=400)
        self.bot.webhook_disabled_at = past
        self.bot.save(update_fields=["webhook_disabled_at"])

        mock_info.return_value = make_webhook_info(url="", pending=0)
        mock_set.return_value = True

        telegram_setup()

        mock_info.assert_awaited_once()
        mock_set.assert_awaited_once()
        self.bot.refresh_from_db()
        self.assertIsNotNone(self.bot.webhook_enabled_at)
        self.assertIsNone(self.bot.webhook_disabled_at)

    @override_settings(BASE_URL="https://example.com")
    @patch("aiogram.Bot.get_webhook_info", autospec=True)
    @patch("aiogram.Bot.set_webhook", autospec=True)
    def test_webhook_does_not_update_when_already_registered(
        self,
        mock_set,
        mock_info,
    ):
        self.bot.webhook_enabled_at = self.now
        self.bot.save(update_fields=["webhook_enabled_at"])

        mock_info.return_value = make_webhook_info(
            url="https://example.com/webhook/", pending=0
        )

        telegram_setup()

        mock_set.assert_not_awaited()
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.webhook_enabled_at, self.now)

    @override_settings(BASE_URL="https://example.com")
    @patch("aiogram.Bot.get_webhook_info", autospec=True)
    def test_webhook_handles_info_api_error(
        self,
        mock_info,
    ):
        mock_info.side_effect = TelegramAPIError(GetUpdates(), "API unreachable")

        telegram_setup()

        self.bot.refresh_from_db()
        self.assertIsNone(self.bot.webhook_enabled_at)
        self.assertIsNone(self.bot.webhook_disabled_at)

    @override_settings(BASE_URL="https://example.com")
    @patch("aiogram.Bot.get_webhook_info", autospec=True)
    @patch("aiogram.Bot.set_webhook", autospec=True)
    @patch("aiogram.Bot.delete_webhook", autospec=True)
    def test_webhook_handles_delete_error_during_fallback(
        self,
        mock_delete,
        mock_set,
        mock_info,
    ):
        mock_info.return_value = make_webhook_info(url="", pending=0)
        mock_set.side_effect = TelegramAPIError(GetUpdates(), "register failed")
        mock_delete.side_effect = TelegramAPIError(GetUpdates(), "delete failed")

        telegram_setup()

        self.bot.refresh_from_db()
        self.assertIsNotNone(self.bot.webhook_disabled_at)

    @patch("aiogram.Bot.delete_webhook", autospec=True, return_value=True)
    def test_setup_cleans_up_webhook_for_disabled_bot(self, delete_webhook):
        self.bot.enabled = False
        self.bot.webhook_enabled_at = self.now
        self.bot.save()

        telegram_setup()

        delete_webhook.assert_awaited_once()
        self.assertEqual(
            delete_webhook.await_args.kwargs,
            {"drop_pending_updates": False},
        )
        self.bot.refresh_from_db()
        self.assertIsNone(self.bot.webhook_enabled_at)

    @patch("django_telegram_q2.telegram.tasks.logger")
    @patch("aiogram.Bot.delete_webhook", autospec=True)
    def test_setup_logs_warning_when_disabled_bot_cleanup_fails(
        self, delete_webhook, logger
    ):
        self.bot.enabled = False
        self.bot.webhook_enabled_at = self.now
        self.bot.save()
        delete_webhook.side_effect = TelegramAPIError(GetUpdates(), "telegram down")

        telegram_setup()

        delete_webhook.assert_awaited_once()
        logger.warning.assert_called_once()
        self.bot.refresh_from_db()
        self.assertIsNotNone(self.bot.webhook_enabled_at)

    @override_settings(BASE_URL="https://example.com")
    @patch("django_telegram_q2.telegram.tasks.logger")
    @patch(
        "django_telegram_q2.telegram.tasks._manage_webhook_for_bot",
        side_effect=ValueError("boom"),
    )
    def test_setup_logs_error_when_bot_management_fails(
        self,
        manage_webhook,
        logger,
    ):
        telegram_setup()

        manage_webhook.assert_called_once()
        logger.error.assert_called_once()

    @patch("django_telegram_q2.telegram.tasks.logger")
    @patch(
        "django_telegram_q2.telegram.tasks.Bot.objects.filter",
        side_effect=RuntimeError("db down"),
    )
    def test_setup_logs_global_failure(self, filter_mock, logger):
        telegram_setup()

        logger.critical.assert_called_once()

    @patch("aiogram.Bot.get_webhook_info", autospec=True)
    @patch("aiogram.Bot.set_webhook", autospec=True)
    def test_setup_skips_enabled_bots_without_base_url(
        self,
        mock_set,
        mock_info,
    ):
        telegram_setup()

        mock_info.assert_not_awaited()
        mock_set.assert_not_awaited()


class TelegramAckTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="ack-bot",
            telegram_api_token=_TOKEN,
            telegram_bot_id=123,
            telegram_usernames=["TaskBot"],
            ack_reaction="\U0001f914",
        )

    @patch("aiogram.Bot.set_message_reaction", autospec=True)
    def test_ack_sends_reaction(self, mock_reaction):
        job = Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=123,
            message_id=456,
            raw_input=[],
        )

        telegram_ack(job.pk)

        mock_reaction.assert_awaited_once()
        kwargs = mock_reaction.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], 123)
        self.assertEqual(kwargs["message_id"], 456)
        self.assertEqual(len(kwargs["reaction"]), 1)
        self.assertEqual(kwargs["reaction"][0].emoji, "🤔")

    @patch("django_telegram_q2.telegram.tasks.logger")
    def test_ack_warns_when_job_not_found(self, mock_logger):
        telegram_ack(999)

        mock_logger.warning.assert_called_once()

    @patch("django_telegram_q2.telegram.tasks.logger")
    @patch("aiogram.Bot.set_message_reaction", autospec=True)
    def test_ack_logs_error_on_failure(self, mock_reaction, mock_logger):
        job = Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=123,
            message_id=789,
            raw_input=[],
        )
        mock_reaction.side_effect = TelegramAPIError(
            SetMessageReaction(chat_id="123", message_id=789),
            "ack down",
        )

        telegram_ack(job.pk)

        mock_logger.error.assert_called_once()

    def test_ack_skipped_when_reaction_empty(self):
        self.bot.ack_reaction = ""
        self.bot.save(update_fields=["ack_reaction"])
        job = Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=123,
            message_id=456,
            raw_input=[],
        )
        telegram_ack(job.pk)

    @patch("aiogram.Bot.set_message_reaction", autospec=True)
    def test_ack_skipped_when_no_reply_to_message_id(self, mock_reaction):
        job = Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=123,
            raw_input=[],
        )
        telegram_ack(job.pk)
        mock_reaction.assert_not_awaited()


class IntakeFlushTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="flush-bot",
            telegram_api_token=_TOKEN,
            intake_debounce_seconds=10,
        )

    def test_flush_creates_job_from_due_buffer(self):
        old = timezone.now() - timedelta(seconds=60)
        buffer = IntakeBuffer.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id="123",
            message_id=99,
            updates=[update_payload(make_update(1, text="hello world"))],
            last_message_ts=1700000000,
            last_received_at=old,
        )

        from ..tasks import telegram_flush_intake_buffers

        telegram_flush_intake_buffers()

        buffer.refresh_from_db()
        self.assertIsNotNone(buffer.flushed_at)
        job = Job.objects.get()
        self.assertEqual(job.bot, self.bot)
        self.assertEqual(job.chat_id, 123)
        self.assertEqual(job.message_id, 99)
        self.assertEqual(message_texts(job.raw_input), ["hello world"])

    def test_flush_skips_fresh_buffer(self):
        now = timezone.now()
        IntakeBuffer.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id="123",
            updates=[update_payload(make_update(1, text="fresh"))],
            last_message_ts=1700000000,
            last_received_at=now,
        )

        from ..tasks import telegram_flush_intake_buffers

        telegram_flush_intake_buffers()

        self.assertFalse(Job.objects.exists())
        self.assertEqual(
            IntakeBuffer.objects.filter(flushed_at__isnull=True).count(), 1
        )

    def test_flush_is_idempotent_when_already_flushed(self):
        old = timezone.now() - timedelta(seconds=60)
        buffer = IntakeBuffer.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id="123",
            updates=[update_payload(make_update(1, text="done"))],
            last_message_ts=1700000000,
            last_received_at=old,
            flushed_at=timezone.now(),
        )

        from ..tasks import telegram_flush_intake_buffers

        telegram_flush_intake_buffers()

        self.assertFalse(Job.objects.exists())
        buffer.refresh_from_db()
        self.assertIsNotNone(buffer.flushed_at)

    def test_flush_skips_when_buffer_claimed_under_lock(self):
        old = timezone.now() - timedelta(seconds=60)
        IntakeBuffer.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id="123",
            updates=[update_payload(make_update(1, text="claimed"))],
            last_message_ts=1700000000,
            last_received_at=old,
        )

        from ..tasks import telegram_flush_intake_buffers

        with patch.object(type(IntakeBuffer.objects), "select_for_update") as mock_sfu:
            mock_qs = MagicMock()
            mock_sfu.return_value = mock_qs
            mock_qs.select_related.return_value = mock_qs
            mock_qs.filter.return_value.first.return_value = None
            telegram_flush_intake_buffers()

        self.assertFalse(Job.objects.exists())

    def test_flush_due_buffer_flushes_ripe_buffer(self):
        old = timezone.now() - timedelta(seconds=60)
        buffer = IntakeBuffer.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id="123",
            message_id=7,
            updates=[update_payload(make_update(1, text="ripe"))],
            last_message_ts=1700000000,
            last_received_at=old,
        )

        from ..tasks import _flush_due_buffer

        _flush_due_buffer(buffer.pk)

        buffer.refresh_from_db()
        self.assertIsNotNone(buffer.flushed_at)
        job = Job.objects.get()
        self.assertEqual(message_texts(job.raw_input), ["ripe"])

    def test_flush_due_buffer_skips_fresh_buffer(self):
        buffer = IntakeBuffer.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id="123",
            updates=[update_payload(make_update(1, text="fresh"))],
            last_message_ts=1700000000,
            last_received_at=timezone.now(),
        )

        from ..tasks import _flush_due_buffer

        _flush_due_buffer(buffer.pk)

        self.assertFalse(Job.objects.exists())
        buffer.refresh_from_db()
        self.assertIsNone(buffer.flushed_at)

    def test_flush_due_buffer_rechecks_after_the_lock(self):
        old = timezone.now() - timedelta(seconds=60)
        buffer = IntakeBuffer.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id="123",
            updates=[update_payload(make_update(1, text="raced"))],
            last_message_ts=1700000000,
            last_received_at=old,
        )
        # Simulate an append committed by a concurrent intake after this flush
        # read the row but before it acquired the lock.
        fresh = IntakeBuffer.objects.get(pk=buffer.pk)
        # The Telegram timestamp stays old; the fresh acceptance time must win.
        fresh.last_received_at = timezone.now()

        from ..tasks import _flush_due_buffer

        with patch.object(type(IntakeBuffer.objects), "select_for_update") as mock_sfu:
            mock_qs = MagicMock()
            mock_sfu.return_value = mock_qs
            mock_qs.select_related.return_value = mock_qs
            mock_qs.filter.return_value = mock_qs
            mock_qs.first.return_value = fresh
            _flush_due_buffer(buffer.pk)

        self.assertFalse(Job.objects.exists())
        buffer.refresh_from_db()
        self.assertIsNone(buffer.flushed_at)

    def test_periodic_flush_rechecks_after_the_lock(self):
        old = timezone.now() - timedelta(seconds=60)
        buffer = IntakeBuffer.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id="123",
            updates=[update_payload(make_update(1, text="raced"))],
            last_message_ts=1700000000,
            last_received_at=old,
        )
        fresh = IntakeBuffer.objects.get(pk=buffer.pk)
        # The Telegram timestamp stays old; the fresh acceptance time must win.
        fresh.last_received_at = timezone.now()

        from ..tasks import telegram_flush_intake_buffers

        with patch.object(type(IntakeBuffer.objects), "select_for_update") as mock_sfu:
            mock_qs = MagicMock()
            mock_sfu.return_value = mock_qs
            mock_qs.select_related.return_value = mock_qs
            mock_qs.filter.return_value.first.return_value = fresh
            telegram_flush_intake_buffers()

        self.assertFalse(Job.objects.exists())
        buffer.refresh_from_db()
        self.assertIsNone(buffer.flushed_at)

    def test_flush_due_buffer_skips_already_flushed_buffer(self):
        buffer = IntakeBuffer.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id="123",
            updates=[update_payload(make_update(1, text="done"))],
            last_message_ts=1700000000,
            last_received_at=timezone.now() - timedelta(seconds=60),
            flushed_at=timezone.now(),
        )

        from ..tasks import _flush_due_buffer

        _flush_due_buffer(buffer.pk)

        self.assertFalse(Job.objects.exists())


class BotIdentityRefreshTests(TestCase):
    """The Bot record is bound to exactly one Telegram bot id."""

    def setUp(self):
        self.bot = Bot.objects.create(
            name="bound-bot",
            telegram_api_token=_TOKEN,
        )

    def refresh(
        self,
        telegram_bot_id: int,
        usernames: tuple[str, ...] = ("BoundBot",),
    ) -> bool:
        with patch(
            "django_telegram_q2.telegram.tasks.fetch_bot_identity",
            return_value=(telegram_bot_id, list(usernames)),
        ):
            return refresh_bot_identity(self.bot)

    def test_first_get_me_binds_the_telegram_bot_id(self):
        self.assertTrue(self.refresh(111))

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_bot_id, 111)
        self.assertEqual(self.bot.telegram_usernames, ["BoundBot"])
        self.assertTrue(self.bot.credentials_confirmed)

    def test_token_rotation_of_the_same_bot_keeps_binding_and_history(self):
        self.assertTrue(self.refresh(111, ("FirstBot",)))
        receipt = TelegramUpdateReceipt.objects.create(bot=self.bot, update_id=1)
        job = Job.objects.create(
            bot=self.bot,
            chat_id=1,
            user_id=1,
            message_id=1,
            raw_input=[],
        )
        self.bot.telegram_update_offset = 42
        self.bot.webhook_enabled_at = timezone.now()
        self.bot.save()

        self.bot.telegram_api_token = _OTHER_TOKEN
        self.bot.save()
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_bot_id, 111)
        self.assertEqual(self.bot.telegram_usernames, [])
        self.assertFalse(self.bot.credentials_confirmed)

        self.assertTrue(self.refresh(111, ("SecondBot",)))

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_bot_id, 111)
        self.assertEqual(self.bot.telegram_usernames, ["SecondBot"])
        self.assertEqual(self.bot.telegram_update_offset, 42)
        self.assertIsNotNone(self.bot.webhook_enabled_at)
        self.assertTrue(TelegramUpdateReceipt.objects.filter(pk=receipt.pk).exists())
        self.assertTrue(Job.objects.filter(pk=job.pk).exists())

    @patch("django_telegram_q2.telegram.tasks.logger")
    def test_another_telegram_bot_is_refused(self, logger):
        self.assertTrue(self.refresh(111, ("BoundBot",)))

        self.assertFalse(self.refresh(222, ("OtherBot",)))

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_bot_id, 111)
        self.assertEqual(self.bot.telegram_usernames, [])
        logger.error.assert_called_once()
        self.assertNotIn(_TOKEN, str(logger.error.call_args))
        self.assertNotIn(_TOKEN, logger.error.call_args.args[0])

    def test_mismatch_blocks_intake_and_telegram_calls(self):
        self.assertTrue(self.refresh(111, ("BoundBot",)))
        self.assertFalse(self.refresh(222, ("OtherBot",)))

        self.assertEqual(
            accept_telegram_update(self.bot, make_update(100)),
            "unavailable",
        )
        self.assertFalse(self.bot.credentials_confirmed)

        job = Job.objects.create(
            bot=self.bot,
            chat_id=1,
            user_id=1,
            message_id=1,
            raw_input=[],
            raw_output=[],
            processing_started_at=timezone.now(),
            processing_finished_at=timezone.now(),
        )
        with patch("django_telegram_q2.telegram.tasks.run_bot") as run_bot:
            telegram_ack(job.pk)
            telegram_deliver(job_pk=job.pk)
        run_bot.assert_not_called()

        job.refresh_from_db()
        self.assertIsNone(job.ack_finished_at)
        self.assertIsNone(job.delivery_started_at)

        with patch(
            "django_telegram_q2.telegram.tasks.fetch_bot_identity",
            return_value=(222, ["OtherBot"]),
        ):
            with patch("django_telegram_q2.telegram.tasks.run_bot") as run_bot:
                telegram_ingest()
        run_bot.assert_not_called()

    @override_settings(BASE_URL="https://example.com")
    def test_mismatch_does_not_register_a_webhook(self):
        self.bot.telegram_bot_id = 111
        self.bot.save()
        with patch(
            "django_telegram_q2.telegram.tasks.fetch_bot_identity",
            return_value=(222, ["OtherBot"]),
        ):
            with patch("django_telegram_q2.telegram.tasks.run_bot") as run_bot:
                telegram_setup()

        run_bot.assert_not_called()
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_bot_id, 111)
        self.assertIsNone(self.bot.webhook_enabled_at)

    @patch("django_telegram_q2.telegram.tasks.fetch_bot_identity")
    def test_a_deleted_bot_discards_the_identity(self, fetch_identity):
        def delete_bot(*_args, **_kwargs):
            Bot.objects.filter(pk=self.bot.pk).delete()
            return (111, ["BoundBot"])

        fetch_identity.side_effect = delete_bot

        self.assertFalse(refresh_bot_identity(self.bot))

    @patch("django_telegram_q2.telegram.tasks.fetch_bot_identity")
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    @patch("django_telegram_q2.telegram.tasks.logger")
    def test_disabled_bot_cleanup_skips_unconfirmed_credentials(
        self,
        logger,
        run_bot,
        fetch_identity,
    ):
        self.bot.enabled = False
        self.bot.webhook_enabled_at = timezone.now()
        self.bot.telegram_bot_id = 111
        self.bot.telegram_usernames = []
        self.bot.save()
        fetch_identity.return_value = (222, ["OtherBot"])

        telegram_setup()

        run_bot.assert_not_called()
        logger.warning.assert_called()
        self.bot.refresh_from_db()
        self.assertIsNotNone(self.bot.webhook_enabled_at)

    @patch("django_telegram_q2.telegram.tasks.fetch_bot_identity")
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    @patch("django_telegram_q2.telegram.tasks.logger")
    def test_disabled_bot_cleanup_waits_for_a_confirmed_identity(
        self,
        logger,
        run_bot,
        fetch_identity,
    ):
        self.bot.enabled = False
        self.bot.webhook_enabled_at = timezone.now()
        self.bot.telegram_usernames = ["LegacyBot"]
        self.bot.save()
        fetch_identity.side_effect = RuntimeError("api down")

        telegram_setup()

        run_bot.assert_not_called()
        logger.warning.assert_called()
        self.bot.refresh_from_db()
        self.assertIsNotNone(self.bot.webhook_enabled_at)

    @patch("django_telegram_q2.telegram.tasks.fetch_bot_identity")
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_ingest_confirms_an_unbound_bot_before_polling(
        self,
        run_bot,
        fetch_identity,
    ):
        self.bot.telegram_usernames = ["LegacyBot"]
        self.bot.save()
        fetch_identity.return_value = (111, ["LegacyBot"])
        run_bot.return_value = []

        telegram_ingest()

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_bot_id, 111)
        run_bot.assert_called_once()
        self.assertEqual(run_bot.call_args.args[0], _TOKEN)

    @patch("django_telegram_q2.telegram.tasks.fetch_bot_identity")
    @patch("django_telegram_q2.telegram.tasks.run_bot")
    def test_ingest_does_not_poll_without_a_confirmed_identity(
        self,
        run_bot,
        fetch_identity,
    ):
        self.bot.telegram_usernames = ["LegacyBot"]
        self.bot.save()
        fetch_identity.side_effect = RuntimeError("api down")

        telegram_ingest()

        run_bot.assert_not_called()
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_update_offset, 0)

    def test_returning_the_correct_token_restores_the_identity(self):
        self.assertTrue(self.refresh(111, ("BoundBot",)))
        self.assertFalse(self.refresh(222, ("OtherBot",)))

        self.bot.telegram_api_token = _OTHER_TOKEN
        self.bot.save()
        self.assertTrue(self.refresh(111, ("RestoredBot",)))

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_bot_id, 111)
        self.assertEqual(self.bot.telegram_usernames, ["RestoredBot"])
        self.assertTrue(self.bot.credentials_confirmed)
