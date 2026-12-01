"""Tests for the synchronous aiogram bridge used by Q2 tasks."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from django.test import SimpleTestCase

from ..sdk import run_bot

_VALID_TOKEN = "123456:ABC-DEF1234abcdef"
_OTHER_TOKEN = "654321:ZYX-WVU9876fedcba"


class RunBotTests(SimpleTestCase):
    def test_runs_action_with_bot_and_closes_session(self):
        events = []
        bot = MagicMock()
        bot.__aenter__ = AsyncMock(return_value=bot)
        bot.__aexit__ = AsyncMock(return_value=None)

        def create_bot(*, token: str) -> MagicMock:
            events.append(("create", token))
            return bot

        async def action(received):
            self.assertIs(received, bot)
            events.append("action")
            return "result"

        with patch(
            "django_telegram_q2.telegram.sdk.Bot", side_effect=create_bot
        ) as bot_cls:
            result = run_bot(_VALID_TOKEN, action)

        self.assertEqual(result, "result")
        self.assertEqual(events, [("create", _VALID_TOKEN), "action"])
        bot_cls.assert_called_once_with(token=_VALID_TOKEN)
        bot.__aenter__.assert_awaited_once()
        bot.__aexit__.assert_awaited_once()

    def test_closes_session_when_action_raises(self):
        bot = MagicMock()
        bot.__aenter__ = AsyncMock(return_value=bot)
        bot.__aexit__ = AsyncMock(return_value=None)

        async def action(_bot):
            raise RuntimeError("boom")

        with patch("django_telegram_q2.telegram.sdk.Bot", return_value=bot):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                run_bot(_VALID_TOKEN, action)

        bot.__aexit__.assert_awaited_once()
        exc_type, exc, _traceback = bot.__aexit__.await_args.args
        self.assertIs(exc_type, RuntimeError)
        self.assertEqual(str(exc), "boom")

    def test_closes_real_session_after_action(self):
        async def action(_bot):
            return None

        with patch(
            "aiogram.client.session.aiohttp.AiohttpSession.close",
            new_callable=AsyncMock,
        ) as close:
            run_bot(_VALID_TOKEN, action)

        close.assert_awaited_once()

    def test_creates_separate_session_for_each_bot(self):
        async def action(_bot):
            return None

        with patch(
            "aiogram.client.session.aiohttp.AiohttpSession.close",
            new_callable=AsyncMock,
        ) as close:
            run_bot(_VALID_TOKEN, action)
            run_bot(_OTHER_TOKEN, action)

        self.assertEqual(close.await_count, 2)

    def test_action_can_await_inside_event_loop(self):
        async def action(_bot):
            await asyncio.sleep(0)
            return "done"

        with patch(
            "aiogram.client.session.aiohttp.AiohttpSession.close",
            new_callable=AsyncMock,
        ):
            self.assertEqual(run_bot(_VALID_TOKEN, action), "done")
