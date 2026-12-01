"""Extraction of supported prompt messages from aiogram updates."""

from aiogram.types import Message, Update


def extract_prompt(update: Update) -> tuple[Message, str] | None:
    """Return the message and normalized text for a supported prompt update.

    Only plain text messages are accepted. Blank text and bot commands are
    ignored. Every other update type returns ``None``.
    """
    message = update.message
    if message is None:
        return None

    text = message.text
    if text is None:
        return None

    text = text.strip()
    if not text or text.startswith("/"):
        return None

    return message, text
