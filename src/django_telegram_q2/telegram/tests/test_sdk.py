"""Tests for the synchronous aiogram bridge used by Q2 tasks."""

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.methods import GetUpdates
from django.test import SimpleTestCase

from ..sdk import run_bot

_TOKEN = "123456:ABC-DEF1234abcdef"


class RunBotTests(SimpleTestCase):
    def test_passes_bot_bound_to_token_and_returns_result(self):
        seen: list[tuple[bool, str]] = []

        async def action(bot: Bot) -> str:
            seen.append((isinstance(bot, Bot), bot.token))
            return "result"

        self.assertEqual(run_bot(_TOKEN, action), "result")
        self.assertEqual(seen, [(True, _TOKEN)])

    def test_propagates_action_exception(self):
        error = TelegramAPIError(GetUpdates(), "boom")

        async def action(_bot: Bot) -> None:
            raise error

        with self.assertRaises(TelegramAPIError) as raised:
            run_bot(_TOKEN, action)

        self.assertIs(raised.exception, error)
