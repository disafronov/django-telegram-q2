"""Filtering of supported prompt updates from aiogram events."""

from aiogram.types import Message, Update


def extract_message(update: Update) -> Message | None:
    """Return the message for a supported prompt update.

    Only plain text messages are accepted. Blank text and bot commands are
    ignored. A message without ``from_user`` cannot be attributed to a
    subscriber, so it is ignored instead of being stored under a made-up
    identifier. Every other update type returns ``None``.
    """
    message = update.message
    if message is None:
        return None

    if message.from_user is None:
        return None

    text = message.text
    if text is None:
        return None

    text = text.strip()
    if not text or text.startswith("/"):
        return None

    return message
