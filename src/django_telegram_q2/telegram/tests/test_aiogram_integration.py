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

from aiogram.exceptions import TelegramServerError
from aiogram.types import Update
from django.test import SimpleTestCase, TestCase, override_settings

from ..models import Bot, IntakeBuffer, Job
from ..sdk import run_bot
from ..tasks import (
    telegram_ack,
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

    def _attach_session(self, session_self: Any) -> FakeClientSession:
        """Store a fake session on the ``AiohttpSession`` being patched."""
        session = FakeClientSession(self)
        self.sessions.append(session)
        session_self._session = session
        return session

    def fail(self, method: str, status: int, description: str) -> None:
        """Make *method* return a Bot API error response."""
        self.errors[method] = (status, description)

    def set_updates(self, token: str, updates: list[dict[str, Any]]) -> None:
        """Return *updates* for ``getUpdates`` calls using *token*."""
        self.updates[token] = updates

    def respond(self, request: RecordedRequest) -> tuple[int, dict[str, Any]]:
        """Build a Bot API response for a captured request."""
        if request.method in self.errors:
            status, description = self.errors[request.method]
            return status, {
                "ok": False,
                "error_code": status,
                "description": description,
            }
        if request.method == "getUpdates":
            return 200, {"ok": True, "result": self.updates.get(request.token, [])}
        if request.method == "getWebhookInfo":
            return 200, {"ok": True, "result": self.webhook_info}
        if request.method in {"sendMessage", "sendDocument"}:
            return 200, {"ok": True, "result": _MESSAGE_RESULT}
        return 200, {"ok": True, "result": True}

    @contextmanager
    def patch(self) -> Iterator[FakeTelegramTransport]:
        """Install the fake transport for the duration of the context."""

        async def create_session(session_self: Any) -> FakeClientSession:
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
            "text": text,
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
        self.assertNotIn("offset", request.fields)

        buffer = IntakeBuffer.objects.get()
        self.assertEqual(buffer.bot, self.bot)
        self.assertEqual(buffer.chat_id, "123")
        self.assertEqual(buffer.reply_to_message_id, 456)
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
    """Verify document and message delivery payloads."""

    @classmethod
    def setUpTestData(cls):
        cls.now = datetime.now(dt_timezone.utc)
        cls.bot = Bot.objects.create(
            name="delivery-bot",
            telegram_api_token=_TOKEN,
        )

    def _job(self, **overrides):
        values = {
            "bot": self.bot,
            "reply_target": "123",
            "reply_to_message_id": 456,
            "raw_input": [],
            "raw_output": "output",
            "processing_started_at": self.now,
            "processing_finished_at": self.now,
        }
        values.update(overrides)
        return Job.objects.create(**values)

    def test_sends_document_with_content_and_reply_parameters(self):
        transport = FakeTelegramTransport()
        content = "# Heading\n\n**bold** ✅"
        job = self._job(raw_output=content)

        with transport.patch():
            telegram_deliver()

        self.assertEqual(len(transport.requests), 1)
        request = transport.requests[0]
        self.assertEqual(request.method, "sendDocument")
        self.assertEqual(request.token, _TOKEN)
        self.assertEqual(request.field("chat_id"), "123")
        self.assertEqual(
            request.field("caption"), "Response is attached as a text file."
        )
        self.assertEqual(request.field("reply_to_message_id"), "456")
        self.assertEqual(request.field("allow_sending_without_reply"), "true")

        uploaded, filename = request.upload("document")
        self.assertEqual(filename, f"response-{job.pk}.md")
        self.assertEqual(uploaded, content.encode())

        job.refresh_from_db()
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertIsNone(job.delivery_error)
        self.assertTrue(transport.sessions[0].closed)

    def test_sends_processing_error_as_message(self):
        transport = FakeTelegramTransport()
        job = self._job(
            processing_error="Something went wrong",
            raw_output=None,
        )

        with transport.patch():
            telegram_deliver()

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
        transport.fail("sendDocument", 500, "api down")
        job = self._job()

        with transport.patch():
            with self.assertRaisesRegex(TelegramServerError, "api down"):
                telegram_deliver()

        job.refresh_from_db()
        self.assertIn("api down", job.delivery_error)
        self.assertIsNotNone(job.delivery_finished_at)
        self.assertTrue(transport.sessions[0].closed)


class AckIntegrationTests(TestCase):
    """Verify reaction serialization and error handling."""

    @classmethod
    def setUpTestData(cls):
        cls.bot = Bot.objects.create(
            name="ack-bot",
            telegram_api_token=_TOKEN,
        )

    def _job(self):
        return Job.objects.create(
            bot=self.bot,
            reply_target="123",
            reply_to_message_id=456,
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
            ["getWebhookInfo", "setWebhook"],
        )
        register = transport.requests[1]
        self.assertEqual(register.token, _TOKEN)
        self.assertEqual(register.field("url"), "https://example.com/webhook/")
        self.assertEqual(register.field("secret_token"), self.bot.webhook_secret)
        self.assertEqual(register.field("drop_pending_updates"), "false")
        self.assertEqual(
            json.loads(register.field("allowed_updates")),
            ["message"],
        )

        self.bot.refresh_from_db()
        self.assertIsNotNone(self.bot.webhook_enabled_at)
        self.assertIsNone(self.bot.webhook_disabled_at)
        self.assertEqual(len(transport.sessions), 2)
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
            ["getWebhookInfo", "deleteWebhook"],
        )
        delete = transport.requests[1]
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
        )
        second = Bot.objects.create(
            name="second-bot",
            telegram_api_token=_OTHER_TOKEN,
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
