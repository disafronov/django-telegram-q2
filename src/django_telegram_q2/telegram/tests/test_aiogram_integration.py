"""Integration tests for the aiogram delegation layer.

The tests drive the production tasks with a real ``aiogram.Bot`` while the
HTTP transport is replaced by ``FakeTelegramTransport``. They cover request
serialization, response deserialization, SDK error mapping, resource cleanup,
and per-token client isolation without contacting Telegram.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from typing import Any, Iterator
from unittest.mock import patch

from aiogram.exceptions import TelegramBadRequest, TelegramServerError
from aiogram.methods import (
    EditMessageReplyMarkup,
    EditMessageText,
    SendDocument,
    SendMediaGroup,
    SendMessage,
    SendPhoto,
    SetMessageReaction,
)
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaDocument,
    InputMediaPhoto,
    LinkPreviewOptions,
    MessageEntity,
    ReactionTypeEmoji,
    ReplyParameters,
    Update,
)
from aiogram.utils.serialization import deserialize_telegram_object
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from django_q.models import Schedule

from .. import outputs
from ..models import Bot, IntakeBuffer, Job
from ..sdk import run_bot
from ..tasks import (
    telegram_ack,
    telegram_ack_cleanup,
    telegram_deliver,
    telegram_flush_intake_buffers,
    telegram_ingest,
    telegram_setup,
)

_TOKEN = "123456:ABC-DEF1234abcdef"
_OTHER_TOKEN = "654321:ZYX-WVU9876fedcba"
_FAKE_SESSION_TARGET = "aiogram.client.session.aiohttp.AiohttpSession.create_session"
_MESSAGE_RESULT = {
    "message_id": 1,
    "date": 1700000000,
    "chat": {"id": 123, "type": "private"},
}


class RecordedRequest:
    """A multipart request captured by the fake transport."""

    def __init__(self, url: str, fields: dict[str, tuple[Any, str | None]]) -> None:
        self.url = url
        self.method = url.rsplit("/", 1)[-1]
        self.fields = fields

    @property
    def token(self) -> str:
        """Return the bot token embedded in the Bot API URL."""
        return self.url.split("/bot", 1)[1].split("/", 1)[0]

    def field(self, name: str) -> Any:
        """Return the raw value of a form field."""
        return self.fields[name][0]

    def upload(self, name: str) -> tuple[bytes, str | None]:
        """Return the content and filename of an ``attach://`` file field."""
        reference = self.field(name)
        key = reference.removeprefix("attach://")
        return self.fields[key]


def normalized_request(request: RecordedRequest) -> tuple:
    """Normalize random attach:// names to uploaded bytes and filenames."""
    attachments = {
        name: (value, filename)
        for name, (value, filename) in request.fields.items()
        if filename is not None
    }

    def resolve(value):
        if isinstance(value, str):
            if value.startswith("attach://"):
                data, filename = attachments[value[len("attach://") :]]
                return ("attach", data, filename)
            if "attach://" in value:
                return resolve(json.loads(value))
            return value
        if isinstance(value, dict):
            return {key: resolve(item) for key, item in value.items()}
        if isinstance(value, list):
            return [resolve(item) for item in value]
        return value

    return (
        request.method,
        {
            name: resolve(value)
            for name, (value, filename) in request.fields.items()
            if filename is None
        },
    )


class _FakeResponse:
    """Minimal aiohttp response used by ``AiohttpSession.make_request``."""

    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self._body = body

    async def text(self) -> str:
        return self._body

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


async def _collect_fields(form: Any) -> dict[str, tuple[Any, str | None]]:
    """Read the fields that aiohttp would encode into the multipart body."""
    fields: dict[str, tuple[Any, str | None]] = {}
    for headers, _options, value in form._fields:
        name = headers["name"]
        filename = headers.get("filename")
        if hasattr(value, "__aiter__"):
            value = b"".join([chunk async for chunk in value])
        fields[name] = (value, filename)
    return fields


class _FakeRequestContext:
    """Async context manager returned by the fake session's ``post``."""

    def __init__(self, transport: FakeTelegramTransport, url: str, form: Any) -> None:
        self._transport = transport
        self._url = url
        self._form = form

    async def __aenter__(self) -> _FakeResponse:
        fields = await _collect_fields(self._form)
        request = RecordedRequest(self._url, fields)
        self._transport.requests.append(request)
        status, payload = self._transport.respond(request)
        return _FakeResponse(status, json.dumps(payload))

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


class FakeClientSession:
    """Stand-in for ``aiohttp.ClientSession``."""

    def __init__(self, transport: FakeTelegramTransport) -> None:
        self.closed = False
        self._transport = transport

    def post(self, url: str, data: Any = None, timeout: Any = None) -> Any:
        return _FakeRequestContext(self._transport, str(url), data)

    async def close(self) -> None:
        self.closed = True


class FakeTelegramTransport:
    """Capture aiogram requests and return canned Bot API responses.

    The production code under test uses a real ``aiogram.Bot`` and the real
    ``AiohttpSession`` pipeline; only the underlying HTTP client session is
    replaced. Request serialization and response deserialization therefore stay
    in the code under test while no network access is performed.
    """

    def __init__(self) -> None:
        self.requests: list[RecordedRequest] = []
        self.sessions: list[FakeClientSession] = []
        self.updates: dict[str, list[dict[str, Any]]] = {}
        self.errors: dict[str, tuple[int, str]] = {}
        self.webhook_info: dict[str, Any] = {
            "url": "",
            "has_custom_certificate": False,
            "pending_update_count": 0,
        }
        # The installed aiogram version returns BotFullInfo from getMe: the
        # main username plus the optional list of active usernames.
        self.bot_info: dict[str, Any] = {
            "id": 123,
            "is_bot": True,
            "first_name": "Integration Bot",
            "username": "integration_bot",
            "active_usernames": ["integration_bot", "integration_alt"],
            "can_join_groups": True,
            "can_read_all_group_messages": False,
            "supports_guest_queries": False,
            "supports_inline_queries": False,
            "needs_inline_query_location": False,
            "can_connect_to_business": False,
            "has_main_web_app": False,
            "has_topics_enabled": False,
            "allows_users_to_create_topics": False,
            "has_topic_sidebar": False,
            "can_manage_bots": False,
            "supports_join_request_queries": False,
        }

    def _attach_session(self, session_self: Any) -> FakeClientSession:
        """Store a fake session on the ``AiohttpSession`` being patched."""
        session = FakeClientSession(self)
        self.sessions.append(session)
        session_self._session = session
        return session

    def fail(
        self,
        method: str,
        status: int,
        description: str,
        parameters: dict[str, Any] | None = None,
    ) -> None:
        """Make *method* return a Bot API error response."""
        self.errors[method] = (status, description, parameters)

    def set_updates(self, token: str, updates: list[dict[str, Any]]) -> None:
        """Return *updates* for ``getUpdates`` calls using *token*."""
        self.updates[token] = updates

    def respond(self, request: RecordedRequest) -> tuple[int, dict[str, Any]]:
        """Build a Bot API response for a captured request."""
        if request.method in self.errors:
            status, description, parameters = self.errors[request.method]
            error: dict[str, Any] = {
                "ok": False,
                "error_code": status,
                "description": description,
            }
            if parameters is not None:
                error["parameters"] = parameters
            return status, error
        if request.method == "getMe":
            return 200, {"ok": True, "result": self.bot_info}
        if request.method == "getUpdates":
            return 200, {"ok": True, "result": self.updates.get(request.token, [])}
        if request.method == "getWebhookInfo":
            return 200, {"ok": True, "result": self.webhook_info}
        if request.method == "sendMediaGroup":
            return 200, {"ok": True, "result": [_MESSAGE_RESULT]}
        if request.method in {
            "sendMessage",
            "sendDocument",
            "sendPhoto",
            "editMessageText",
            "editMessageReplyMarkup",
        }:
            return 200, {"ok": True, "result": _MESSAGE_RESULT}
        return 200, {"ok": True, "result": True}

    @contextmanager
    def patch(self) -> Iterator[FakeTelegramTransport]:
        """Install the fake transport for the duration of the context."""

        async def create_session(session_self: Any) -> FakeClientSession:
            # Mirror the real AiohttpSession: an open client session is reused
            # for every request instead of being recreated.
            existing = getattr(session_self, "_session", None)
            if existing is not None and not existing.closed:
                return existing
            # A plain function is required: it is a descriptor, so accessing
            # the patched class attribute binds the AiohttpSession instance.
            return self._attach_session(session_self)

        with patch(_FAKE_SESSION_TARGET, create_session):
            yield self


def message_payload(
    update_id: int,
    *,
    text: str = "hello",
    message_id: int = 456,
    chat_id: int = 123,
    date: int = 1700000000,
) -> dict:
    """Build a Telegram ``Update`` JSON payload with a text message."""
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id,
            "date": date,
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": 7, "is_bot": False, "first_name": "Alice"},
            "text": text,
        },
    }


def method_payload(method) -> dict:
    """Serialize a TelegramMethod for storage in Job.raw_output."""
    return deserialize_telegram_object(method).data


def callback_payload(
    update_id: int,
    *,
    callback_id: str = "callback-1",
    data: str = "open",
    chat_id: int = 123,
    message_id: int = 456,
    user_id: int = 7,
) -> dict:
    """Build a Telegram ``Update`` JSON payload with a callback query."""
    return {
        "update_id": update_id,
        "callback_query": {
            "id": callback_id,
            "from": {"id": user_id, "is_bot": False, "first_name": "Alice"},
            "chat_instance": "chat-instance",
            "data": data,
            "message": {
                "message_id": message_id,
                "date": 1700000000,
                "chat": {"id": chat_id, "type": "private"},
            },
        },
    }


class RunBotIntegrationTests(SimpleTestCase):
    """Verify the sync bridge against a real Bot and a fake transport."""

    def test_runs_request_with_bot_token_and_closes_session(self):
        transport = FakeTelegramTransport()

        with transport.patch():
            info = run_bot(_TOKEN, lambda bot: bot.get_webhook_info())

        self.assertEqual(info.url, "")
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(transport.requests[0].method, "getWebhookInfo")
        self.assertEqual(transport.requests[0].token, _TOKEN)
        self.assertEqual(len(transport.sessions), 1)
        self.assertTrue(transport.sessions[0].closed)

    def test_closes_session_when_request_fails(self):
        transport = FakeTelegramTransport()
        transport.fail("getWebhookInfo", 500, "api down")

        with transport.patch():
            with self.assertRaisesRegex(TelegramServerError, "api down"):
                run_bot(_TOKEN, lambda bot: bot.get_webhook_info())

        self.assertEqual(len(transport.sessions), 1)
        self.assertTrue(transport.sessions[0].closed)


class IngestIntegrationTests(TestCase):
    """Verify polling deserialization and offset advancement."""

    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="ingest-bot",
            telegram_api_token=_TOKEN,
            telegram_bot_id=123,
            telegram_usernames=["integration_bot"],
            intake_debounce_seconds=10,
        )

    def test_get_updates_are_deserialized_and_ingested(self):
        transport = FakeTelegramTransport()
        transport.set_updates(
            _TOKEN,
            [message_payload(100, text="  hello  ", message_id=456, chat_id=123)],
        )

        with transport.patch():
            telegram_ingest()

        self.assertEqual(len(transport.requests), 1)
        request = transport.requests[0]
        self.assertEqual(request.method, "getUpdates")
        self.assertEqual(request.token, _TOKEN)
        self.assertEqual(request.field("timeout"), "10")
        self.assertEqual(
            json.loads(request.field("allowed_updates")),
            ["message", "callback_query"],
        )
        self.assertNotIn("offset", request.fields)

        buffer = IntakeBuffer.objects.get()
        self.assertEqual(buffer.bot, self.bot)
        self.assertEqual(buffer.chat_id, 123)
        self.assertEqual(buffer.message_id, 456)
        self.assertEqual(buffer.last_message_ts, 1700000000)
        stored = Update.model_validate(buffer.updates[0])
        self.assertEqual(stored.update_id, 100)
        self.assertEqual(stored.message.text, "  hello  ")
        self.assertEqual(stored.message.message_id, 456)
        self.assertEqual(stored.message.chat.id, 123)
        self.assertEqual(int(stored.message.date.timestamp()), 1700000000)
        self.assertFalse(Job.objects.exists())

        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_update_offset, 101)
        self.assertTrue(transport.sessions[0].closed)

        transport.set_updates(_TOKEN, [])
        with transport.patch():
            telegram_ingest()

        retry = transport.requests[1]
        self.assertEqual(retry.method, "getUpdates")
        self.assertEqual(retry.field("offset"), "101")
        self.assertTrue(transport.sessions[1].closed)

    def test_multiple_updates_are_grouped_and_flushed_in_order(self):
        transport = FakeTelegramTransport()
        transport.set_updates(
            _TOKEN,
            [
                message_payload(100, text="first", message_id=1, date=1700000000),
                message_payload(101, text="second", message_id=2, date=1700000005),
            ],
        )

        with transport.patch():
            telegram_ingest()

        buffer = IntakeBuffer.objects.get()
        stored = [Update.model_validate(item) for item in buffer.updates]
        self.assertEqual([update.update_id for update in stored], [100, 101])
        self.assertEqual(
            [update.message.text for update in stored],
            ["first", "second"],
        )
        self.assertEqual(buffer.message_count, 2)

        IntakeBuffer.objects.filter(pk=buffer.pk).update(
            last_received_at=datetime.now(dt_timezone.utc) - timedelta(seconds=60)
        )
        telegram_flush_intake_buffers()

        job = Job.objects.get()
        restored = [Update.model_validate(item) for item in job.raw_input]
        self.assertEqual([update.update_id for update in restored], [100, 101])
        self.assertEqual(
            [update.message.text for update in restored],
            ["first", "second"],
        )

    def test_ingest_stores_the_identity_reported_by_get_me(self):
        self.bot.telegram_usernames = []
        self.bot.save()
        transport = FakeTelegramTransport()

        with transport.patch():
            telegram_ingest()

        self.assertEqual(
            [request.method for request in transport.requests],
            ["getMe", "getUpdates"],
        )
        self.bot.refresh_from_db()
        self.assertEqual(
            self.bot.telegram_usernames,
            ["integration_bot", "integration_alt"],
        )

    def test_ingest_skips_polling_while_the_identity_is_unavailable(self):
        self.bot.telegram_usernames = []
        self.bot.save()
        transport = FakeTelegramTransport()
        transport.fail("getMe", 401, "Unauthorized")

        with transport.patch():
            telegram_ingest()

        self.assertEqual(
            [request.method for request in transport.requests],
            ["getMe"],
        )
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_usernames, [])
        self.assertEqual(self.bot.telegram_update_offset, 0)
        self.assertFalse(Job.objects.exists())

    @patch("django_telegram_q2.telegram.tasks.logger")
    def test_conflict_error_is_mapped_and_logged(self, logger):
        transport = FakeTelegramTransport()
        transport.fail(
            "getUpdates",
            409,
            "Conflict: terminated by setWebhook request",
        )

        with transport.patch():
            telegram_ingest()

        logger.warning.assert_called_once()
        logger.error.assert_not_called()
        self.bot.refresh_from_db()
        self.assertEqual(self.bot.telegram_update_offset, 0)
        self.assertFalse(IntakeBuffer.objects.exists())
        self.assertTrue(transport.sessions[0].closed)


class DeliveryIntegrationTests(TestCase):
    """Verify native method execution, cursor progress, and attachments."""

    @classmethod
    def setUpTestData(cls):
        cls.now = datetime.now(dt_timezone.utc)
        cls.bot = Bot.objects.create(
            name="delivery-bot",
            telegram_api_token=_TOKEN,
            telegram_bot_id=123,
            telegram_usernames=["integration_bot"],
        )

    def _job(self, methods: list | None = None, **overrides) -> Job:
        values = {
            "bot": self.bot,
            "chat_id": 123,
            "user_id": 1,
            "message_id": 456,
            "raw_input": [],
            "raw_output": (
                [method_payload(method) for method in methods]
                if methods is not None
                else []
            ),
            "ack_cleanup_finished_at": self.now,
            "processing_started_at": self.now,
            "processing_finished_at": self.now,
        }
        values.update(overrides)
        return Job.objects.create(**values)

    def test_executes_serialized_methods_in_order(self):
        transport = FakeTelegramTransport()
        first = SendMessage(chat_id="123", text="first ✅")
        second = SendMessage(chat_id="123", text="second")
        job = self._job([first, second])

        with transport.patch():
            telegram_deliver(job_pk=job.pk)

        self.assertEqual(
            [request.method for request in transport.requests],
            ["sendMessage", "sendMessage"],
        )
        self.assertEqual(transport.requests[0].field("text"), "first ✅")
        self.assertEqual(transport.requests[1].field("text"), "second")
        self.assertEqual(len(transport.sessions), 1)
        self.assertTrue(transport.sessions[0].closed)

        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 2)
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertIsNone(job.delivery_error)

    def test_resumes_from_saved_cursor(self):
        transport = FakeTelegramTransport()
        first = SendMessage(chat_id="123", text="first")
        second = SendMessage(chat_id="123", text="second")
        job = self._job([first, second], delivery_cursor=1)

        with transport.patch():
            telegram_deliver(job_pk=job.pk)

        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(transport.requests[0].field("text"), "second")
        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 2)

    def test_empty_method_list_finishes_without_request(self):
        transport = FakeTelegramTransport()
        job = self._job([])

        with transport.patch():
            telegram_deliver(job_pk=job.pk)

        self.assertEqual(transport.requests, [])
        self.assertEqual(transport.sessions, [])
        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 0)
        self.assertIsNotNone(job.delivery_finished_at)

    def test_failure_keeps_cursor_and_records_delivery_error(self):
        transport = FakeTelegramTransport()
        first = SendMessage(chat_id="123", text="first")
        second = SendMessage(chat_id="123", text="second")
        job = self._job([first, second])
        transport.fail("sendMessage", 400, "bad request")

        with transport.patch():
            with self.assertRaisesRegex(TelegramBadRequest, "bad request"):
                telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 0)
        self.assertIn("bad request", job.delivery_error)
        self.assertEqual(job.delivery_attempt_count, 1)
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertIsNone(job.delivery_next_retry_at)
        self.assertEqual(len(transport.sessions), 1)
        self.assertTrue(transport.sessions[0].closed)

    def test_temporary_failure_schedules_retry_and_closes_session(self):
        transport = FakeTelegramTransport()
        first = SendMessage(chat_id="123", text="first")
        second = SendMessage(chat_id="123", text="second")
        job = self._job([first, second])
        transport.fail("sendMessage", 500, "api down")

        with transport.patch():
            telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 0)
        self.assertEqual(job.delivery_attempt_count, 1)
        self.assertIn("api down", job.delivery_error)
        self.assertIsNone(job.delivery_started_at)
        self.assertIsNone(job.delivery_finished_at)
        self.assertIsNotNone(job.delivery_next_retry_at)
        self.assertTrue(transport.sessions[0].closed)

        schedule = Schedule.objects.get(schedule_type=Schedule.ONCE)
        self.assertEqual(schedule.args, str(job.pk))
        self.assertEqual(schedule.next_run, job.delivery_next_retry_at)

    @override_settings(
        TELEGRAM_DELIVERY_RETRY_BASE_SECONDS=1,
        TELEGRAM_DELIVERY_RETRY_JITTER=0,
    )
    def test_retry_after_response_sets_the_minimum_retry_time(self):
        transport = FakeTelegramTransport()
        job = self._job([SendMessage(chat_id="123", text="output")])
        transport.fail(
            "sendMessage",
            429,
            "Too Many Requests: retry after 600",
            parameters={"retry_after": 600},
        )

        before = timezone.now()
        with transport.patch():
            telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertGreaterEqual(
            job.delivery_next_retry_at,
            before + timedelta(seconds=600),
        )

    @override_settings(
        TELEGRAM_DELIVERY_RETRY_BASE_SECONDS=1,
        TELEGRAM_DELIVERY_RETRY_JITTER=0,
    )
    def test_retry_delivers_only_the_unconfirmed_operation(self):
        transport = FakeTelegramTransport()
        first = SendMessage(chat_id="123", text="first")
        second = SendMessage(chat_id="123", text="second")
        job = self._job([first, second], delivery_cursor=1)
        transport.fail("sendMessage", 500, "api down")

        with transport.patch():
            telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 1)
        Job.objects.filter(pk=job.pk).update(
            delivery_next_retry_at=timezone.now() - timedelta(seconds=1)
        )

        transport.errors.pop("sendMessage")
        with transport.patch():
            telegram_deliver(job_pk=job.pk)

        self.assertEqual(
            [request.field("text") for request in transport.requests],
            ["second", "second"],
        )
        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 2)
        self.assertEqual(job.delivery_attempt_count, 0)
        self.assertIsNone(job.delivery_next_retry_at)
        self.assertIsNone(job.delivery_error)
        self.assertIsNotNone(job.delivery_finished_at)

    def test_buffered_attachment_is_restored_and_uploaded(self):
        transport = FakeTelegramTransport()
        content = b"attachment bytes \xf0\x9f\x93\x8e"
        method = SendDocument(
            chat_id="123",
            document=BufferedInputFile(content, filename="report.txt"),
            caption="Report ✅",
        )
        job = self._job()
        outputs.store_result(job, [method])

        with transport.patch():
            telegram_deliver(job_pk=job.pk)

        request = transport.requests[0]
        self.assertEqual(request.method, "sendDocument")
        uploaded, filename = request.upload("document")
        self.assertEqual(uploaded, content)
        self.assertEqual(filename, "report.txt")
        self.assertEqual(request.field("caption"), "Report ✅")

    def test_restore_error_is_recorded_without_request(self):
        transport = FakeTelegramTransport()
        job = self._job(raw_output=[{"method": "unknownMethod"}])

        with transport.patch():
            with self.assertRaisesRegex(ValueError, "Unknown aiogram method"):
                telegram_deliver(job_pk=job.pk)

        self.assertEqual(transport.requests, [])
        job.refresh_from_db()
        self.assertIn("Unknown aiogram method", job.delivery_error)
        self.assertIsNotNone(job.delivery_finished_at)

    def test_restored_method_requests_are_equivalent(self):
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Open", callback_data="open")]]
        )
        methods = [
            SendMessage(
                chat_id="123",
                text="Hello ✅",
                parse_mode="HTML",
                entities=[MessageEntity(type="bold", offset=0, length=5)],
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                reply_parameters=ReplyParameters(message_id=9),
                reply_markup=keyboard,
            ),
            SendDocument(
                chat_id="123",
                document=BufferedInputFile(b"document", filename="doc.txt"),
                thumbnail=BufferedInputFile(b"thumb", filename="thumb.jpg"),
                caption="Document ✅",
                reply_parameters=ReplyParameters(message_id=9),
            ),
            SendPhoto(
                chat_id="123",
                photo=BufferedInputFile(b"photo", filename="photo.jpg"),
                caption="Photo ✅",
            ),
            EditMessageText(
                chat_id="123",
                message_id=9,
                text="Edited ✅",
                parse_mode="HTML",
                reply_markup=keyboard,
            ),
            EditMessageReplyMarkup(
                chat_id="123",
                message_id=9,
                reply_markup=keyboard,
            ),
            SendMediaGroup(
                chat_id="123",
                media=[
                    InputMediaDocument(
                        media=BufferedInputFile(b"media-document", filename="a.txt"),
                        caption="A",
                    ),
                    InputMediaPhoto(
                        media=BufferedInputFile(b"media-photo", filename="b.jpg"),
                        caption="B",
                    ),
                ],
            ),
            SetMessageReaction(
                chat_id="123",
                message_id=9,
                reaction=[ReactionTypeEmoji(emoji="🤔")],
            ),
        ]
        job = self._job()
        outputs.store_result(job, methods)
        restored = outputs.restore_methods(job)

        self.assertEqual(len(restored), len(methods))
        for original, restored_method in zip(methods, restored, strict=True):
            original_request = self._capture_request(original)
            restored_request = self._capture_request(restored_method)
            self.assertEqual(
                normalized_request(original_request),
                normalized_request(restored_request),
            )

    def _capture_request(self, method):
        transport = FakeTelegramTransport()
        with transport.patch():
            run_bot(_TOKEN, lambda bot: bot(method))
        self.assertEqual(len(transport.requests), 1)
        self.assertTrue(transport.sessions[0].closed)
        return transport.requests[0]

    def test_sends_processing_error_as_message(self):
        transport = FakeTelegramTransport()
        job = self._job()
        outputs.store_error(job, "Something went wrong")

        with transport.patch():
            telegram_deliver(job_pk=job.pk)

        request = transport.requests[0]
        self.assertEqual(request.method, "sendMessage")
        self.assertEqual(request.field("chat_id"), "123")
        self.assertEqual(request.field("text"), "Something went wrong")
        self.assertEqual(request.field("reply_to_message_id"), "456")
        self.assertEqual(request.field("allow_sending_without_reply"), "true")

        job.refresh_from_db()
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertIsNone(job.delivery_error)
        self.assertTrue(transport.sessions[0].closed)

    def test_records_sdk_error_and_closes_session(self):
        transport = FakeTelegramTransport()
        transport.fail("sendMessage", 400, "bad request")
        job = self._job([SendMessage(chat_id="123", text="output")])

        with transport.patch():
            with self.assertRaisesRegex(TelegramBadRequest, "bad request"):
                telegram_deliver(job_pk=job.pk)

        job.refresh_from_db()
        self.assertEqual(job.delivery_cursor, 0)
        self.assertIn("bad request", job.delivery_error)
        self.assertEqual(job.delivery_attempt_count, 1)
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertTrue(transport.sessions[0].closed)


class AckIntegrationTests(TestCase):
    """Verify reaction serialization and error handling."""

    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="ack-bot",
            telegram_api_token=_TOKEN,
            telegram_bot_id=123,
            telegram_usernames=["integration_bot"],
            ack_reaction="\U0001f914",
        )

    def _job(self):
        return Job.objects.create(
            user_id=1,
            bot=self.bot,
            chat_id=123,
            message_id=456,
            raw_input=[],
        )

    def test_sets_reaction_with_expected_payload(self):
        transport = FakeTelegramTransport()
        job = self._job()

        with transport.patch():
            telegram_ack(job.pk)

        request = transport.requests[0]
        self.assertEqual(request.method, "setMessageReaction")
        self.assertEqual(request.token, _TOKEN)
        self.assertEqual(request.field("chat_id"), "123")
        self.assertEqual(request.field("message_id"), "456")
        self.assertEqual(
            json.loads(request.field("reaction")),
            [{"type": "emoji", "emoji": "🤔"}],
        )
        self.assertTrue(transport.sessions[0].closed)

    @patch("django_telegram_q2.telegram.tasks.logger")
    def test_logs_sdk_error_and_closes_session(self, logger):
        transport = FakeTelegramTransport()
        transport.fail("setMessageReaction", 400, "Bad Request: message not found")
        job = self._job()

        with transport.patch():
            telegram_ack(job.pk)

        logger.error.assert_called_once()
        self.assertTrue(transport.sessions[0].closed)

    def test_cleanup_removes_the_reaction_before_delivery(self):
        transport = FakeTelegramTransport()
        job = self._job()
        app_reaction = SetMessageReaction(
            chat_id=job.chat_id,
            message_id=job.message_id,
            reaction=[ReactionTypeEmoji(emoji="\U0001f44d")],
        )
        with transport.patch():
            telegram_ack(job.pk)
            job.processing_started_at = timezone.now()
            job.save(update_fields=["processing_started_at", "updated_at"])
            outputs.store_result(
                job,
                [SendMessage(chat_id=job.chat_id, text="done"), app_reaction],
            )
            telegram_ack_cleanup(job.pk)
            telegram_deliver(job_pk=job.pk)

        self.assertEqual(
            [request.method for request in transport.requests],
            [
                "setMessageReaction",
                "setMessageReaction",
                "sendMessage",
                "setMessageReaction",
            ],
        )
        self.assertEqual(
            json.loads(transport.requests[0].field("reaction")),
            [{"type": "emoji", "emoji": "\U0001f914"}],
        )
        self.assertEqual(
            json.loads(transport.requests[1].field("reaction")),
            [],
        )
        self.assertEqual(
            json.loads(transport.requests[3].field("reaction")),
            [{"type": "emoji", "emoji": "\U0001f44d"}],
        )
        job.refresh_from_db()
        self.assertIsNotNone(job.ack_cleanup_finished_at)
        self.assertIsNotNone(job.delivery_finished_at)

    @patch("django_telegram_q2.telegram.tasks.logger")
    def test_failed_cleanup_does_not_block_the_error_message(self, logger):
        transport = FakeTelegramTransport()
        job = self._job()
        Job.objects.filter(pk=job.pk).update(
            ack_finished_at=timezone.now(),
            ack_reaction="\U0001f914",
            processing_started_at=timezone.now(),
        )
        job.refresh_from_db()
        outputs.store_error(job, "handler failed")
        transport.fail("setMessageReaction", 400, "message to react not found")

        with transport.patch():
            telegram_ack_cleanup(job.pk)
            telegram_deliver(job_pk=job.pk)

        logger.error.assert_called_once()
        self.assertEqual(
            [request.method for request in transport.requests],
            ["setMessageReaction", "sendMessage"],
        )
        self.assertEqual(
            transport.requests[1].field("text"),
            "handler failed",
        )
        job.refresh_from_db()
        self.assertIsNotNone(job.ack_cleanup_finished_at)
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertIsNone(job.delivery_error)


class WebhookIntegrationTests(TestCase):
    """Verify webhook registration and polling fallback over the transport."""

    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="webhook-bot",
            telegram_api_token=_TOKEN,
        )

    @override_settings(BASE_URL="https://example.com")
    def test_registers_webhook_when_missing(self):
        transport = FakeTelegramTransport()

        with transport.patch():
            telegram_setup()

        self.assertEqual(
            [request.method for request in transport.requests],
            ["getMe", "getWebhookInfo", "setWebhook"],
        )
        register = transport.requests[2]
        self.assertEqual(register.token, _TOKEN)
        self.assertEqual(register.field("url"), "https://example.com/webhook/")
        self.assertEqual(register.field("secret_token"), self.bot.webhook_secret)
        self.assertEqual(register.field("drop_pending_updates"), "false")
        self.assertEqual(
            json.loads(register.field("allowed_updates")),
            ["message", "callback_query"],
        )

        self.bot.refresh_from_db()
        self.assertIsNotNone(self.bot.webhook_enabled_at)
        self.assertIsNone(self.bot.webhook_disabled_at)
        self.assertEqual(
            self.bot.telegram_usernames,
            ["integration_bot", "integration_alt"],
        )
        self.assertEqual(len(transport.sessions), 3)
        self.assertTrue(all(session.closed for session in transport.sessions))

    @override_settings(BASE_URL="https://example.com")
    def test_falls_back_to_polling_on_pending_updates(self):
        transport = FakeTelegramTransport()
        transport.webhook_info = {
            "url": "https://example.com/webhook/",
            "has_custom_certificate": False,
            "pending_update_count": 10,
        }

        with transport.patch():
            telegram_setup()

        self.assertEqual(
            [request.method for request in transport.requests],
            ["getMe", "getWebhookInfo", "deleteWebhook"],
        )
        delete = transport.requests[2]
        self.assertEqual(delete.field("drop_pending_updates"), "false")

        self.bot.refresh_from_db()
        self.assertIsNone(self.bot.webhook_enabled_at)
        self.assertIsNotNone(self.bot.webhook_disabled_at)
        self.assertTrue(all(session.closed for session in transport.sessions))


class MultiBotIntegrationTests(TestCase):
    """Verify that bots with different tokens use isolated clients."""

    def test_ingest_uses_isolated_tokens_and_sessions(self):
        first = Bot.objects.create(
            name="first-bot",
            telegram_api_token=_TOKEN,
            telegram_bot_id=111,
            telegram_usernames=["first_bot"],
        )
        second = Bot.objects.create(
            name="second-bot",
            telegram_api_token=_OTHER_TOKEN,
            telegram_bot_id=222,
            telegram_usernames=["second_bot"],
        )
        transport = FakeTelegramTransport()
        transport.set_updates(
            _TOKEN,
            [message_payload(100, text="from-first", chat_id=1)],
        )
        transport.set_updates(
            _OTHER_TOKEN,
            [message_payload(200, text="from-second", chat_id=2)],
        )

        with transport.patch():
            telegram_ingest()

        self.assertEqual(len(transport.sessions), 2)
        self.assertIsNot(transport.sessions[0], transport.sessions[1])
        self.assertTrue(all(session.closed for session in transport.sessions))

        by_token = {request.token: request for request in transport.requests}
        self.assertEqual(set(by_token), {_TOKEN, _OTHER_TOKEN})
        self.assertEqual(by_token[_TOKEN].method, "getUpdates")
        self.assertEqual(by_token[_OTHER_TOKEN].method, "getUpdates")

        buffers = {
            (
                buffer.bot_id,
                Update.model_validate(buffer.updates[0]).message.text,
            )
            for buffer in IntakeBuffer.objects.all()
        }
        self.assertEqual(
            buffers,
            {(first.pk, "from-first"), (second.pk, "from-second")},
        )

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.telegram_update_offset, 101)
        self.assertEqual(second.telegram_update_offset, 201)


class CommandAckIntegrationTests(TestCase):
    """Verify the service reaction for a command message."""

    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="command-ack-bot",
            telegram_api_token=_TOKEN,
            telegram_bot_id=123,
            telegram_usernames=["integration_bot"],
            ack_reaction="\U0001f914",
        )

    def test_sets_the_reaction_for_a_command(self):
        transport = FakeTelegramTransport()
        command = "/start@integration_bot"
        payload = message_payload(100, text=f"{command} now")
        payload["message"]["entities"] = [
            {"type": "bot_command", "offset": 0, "length": len(command)}
        ]
        job = Job.objects.create(
            user_id=7,
            bot=self.bot,
            chat_id=123,
            message_id=456,
            raw_input=[payload],
        )

        with transport.patch():
            telegram_ack(job.pk)

        request = transport.requests[0]
        self.assertEqual(request.method, "setMessageReaction")
        self.assertEqual(
            json.loads(request.field("reaction")),
            [{"type": "emoji", "emoji": "🤔"}],
        )


class CallbackQueryIntegrationTests(TestCase):
    """Verify callback query acknowledgement and delivery over the transport."""

    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="callback-bot",
            telegram_api_token=_TOKEN,
            telegram_bot_id=123,
            telegram_usernames=["integration_bot"],
        )

    def _job(self, **overrides) -> Job:
        payload = callback_payload(100)
        values = {
            "bot": self.bot,
            "chat_id": payload["callback_query"]["message"]["chat"]["id"],
            "user_id": payload["callback_query"]["from"]["id"],
            "message_id": payload["callback_query"]["message"]["message_id"],
            "raw_input": [payload],
        }
        values.update(overrides)
        return Job.objects.create(**values)

    def test_answers_the_callback_query_without_a_reaction(self):
        transport = FakeTelegramTransport()
        job = self._job()

        with transport.patch():
            telegram_ack(job.pk)

        self.assertEqual(
            [request.method for request in transport.requests],
            ["answerCallbackQuery"],
        )
        request = transport.requests[0]
        self.assertEqual(request.field("callback_query_id"), "callback-1")
        self.assertNotIn("text", request.fields)
        self.assertNotIn("show_alert", request.fields)

        job.refresh_from_db()
        self.assertIsNotNone(job.ack_finished_at)
        self.assertTrue(transport.sessions[0].closed)

    def test_answers_the_callback_query_with_ack_disabled(self):
        self.bot.ack_reaction = ""
        self.bot.save(update_fields=["ack_reaction"])
        transport = FakeTelegramTransport()
        job = self._job()

        with transport.patch():
            telegram_ack(job.pk)

        self.assertEqual(transport.requests[0].method, "answerCallbackQuery")
        job.refresh_from_db()
        self.assertIsNotNone(job.ack_finished_at)

    @patch("django_telegram_q2.telegram.tasks.logger")
    def test_a_failed_answer_does_not_block_processing(self, logger):
        transport = FakeTelegramTransport()
        transport.fail("answerCallbackQuery", 400, "query is too old")
        job = self._job()

        with transport.patch():
            telegram_ack(job.pk)

        logger.error.assert_called_once()
        job.refresh_from_db()
        self.assertIsNotNone(job.ack_finished_at)

    def test_delivers_an_edited_keyboard_for_a_callback_query(self):
        transport = FakeTelegramTransport()
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Done", callback_data="done")]]
        )
        job = self._job()
        job.processing_started_at = timezone.now()
        job.save(update_fields=["processing_started_at", "updated_at"])
        outputs.store_result(
            job,
            [
                EditMessageReplyMarkup(
                    chat_id=str(job.chat_id),
                    message_id=job.message_id,
                    reply_markup=keyboard,
                )
            ],
        )
        Job.objects.filter(pk=job.pk).update(ack_cleanup_finished_at=timezone.now())

        with transport.patch():
            telegram_deliver(job_pk=job.pk)

        self.assertEqual(
            [request.method for request in transport.requests],
            ["editMessageReplyMarkup"],
        )
        job.refresh_from_db()
        self.assertEqual(len(job.raw_output), 1)
        self.assertNotIn("reaction", job.raw_output[0])
        self.assertIsNotNone(job.delivery_finished_at)
