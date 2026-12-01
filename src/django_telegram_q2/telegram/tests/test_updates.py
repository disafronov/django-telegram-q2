"""Tests for extracting supported prompt messages from aiogram updates."""

from aiogram.types import Update
from django.test import SimpleTestCase

from ..updates import extract_prompt


def make_update(
    update_id: int = 1,
    *,
    text: str | None = None,
    message_id: int = 7,
    chat_id: int = 42,
    date: int = 1700000000,
) -> Update:
    """Build an aiogram Update with a single text-capable message."""
    message = {
        "message_id": message_id,
        "date": date,
        "chat": {"id": chat_id, "type": "private"},
    }
    if text is not None:
        message["text"] = text
    return Update.model_validate({"update_id": update_id, "message": message})


class ExtractPromptTests(SimpleTestCase):
    def test_returns_message_and_stripped_text(self):
        update = make_update(text="  hello  ")

        result = extract_prompt(update)

        self.assertIsNotNone(result)
        assert result is not None
        message, text = result
        self.assertEqual(message.message_id, 7)
        self.assertEqual(message.chat.id, 42)
        self.assertEqual(text, "hello")

    def test_ignores_update_without_message(self):
        update = Update(update_id=1)

        self.assertIsNone(extract_prompt(update))

    def test_ignores_message_without_text(self):
        update = make_update()

        self.assertIsNone(extract_prompt(update))

    def test_ignores_blank_text(self):
        update = make_update(text="   ")

        self.assertIsNone(extract_prompt(update))

    def test_ignores_command_message(self):
        update = make_update(text="/start")

        self.assertIsNone(extract_prompt(update))

    def test_ignores_non_message_update(self):
        edited_message = make_update(text="hello").message
        update = Update(update_id=1, edited_message=edited_message)

        self.assertIsNone(extract_prompt(update))
