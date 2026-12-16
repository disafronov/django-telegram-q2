"""Classification of supported Telegram events from aiogram updates.

Three categories of inbound events reach the pipeline: plain text messages,
messages carrying a Telegram bot command, and callback queries from inline
keyboards. All of them stay native aiogram objects; the package only decides
whether an event can be attributed to a subscriber and whether a command
targets the bot that received it.

Command interpretation, argument parsing, and ``callback_data`` handling are
application concerns. This module never modifies the original update.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from aiogram.types import CallbackQuery, Message, MessageEntity, Update

BOT_COMMAND_TYPE = "bot_command"


def extract_message(update: Update) -> Message | None:
    """Return the supported text message of an update, commands included.

    A message is supported when it has non-blank text and a sender. A message
    without ``from_user`` cannot be attributed to a subscriber, so it is
    ignored instead of being stored under a made-up identifier.

    Command recognition is entity-based and happens separately in
    ``command_entity()``: a text that merely starts with ``/`` is a plain
    message, not a command.
    """
    message = update.message
    if message is None:
        return None

    if message.from_user is None:
        return None

    text = message.text
    if text is None:
        return None

    if not text.strip():
        return None

    return message


def extract_callback_query(update: Update) -> CallbackQuery | None:
    """Return the supported callback query of an update, if any.

    Only callback queries that identify both the user who pressed the button
    and the message carrying the keyboard are supported. A callback query with
    just ``inline_message_id`` does not identify a chat and is ignored rather
    than being attributed to a made-up subscriber.

    The message itself may be inaccessible: as long as its chat and message
    identifiers are present, the callback query is accepted.
    """
    query = update.callback_query
    if query is None:
        return None

    if query.message is None:
        return None

    return query


def extract_event(update: Update) -> Message | CallbackQuery | None:
    """Return the supported event of an update without bot-specific checks.

    This is the transport-level shape check. Whether a command is addressed to
    the bot that received it depends on the bot identity and is decided during
    intake, so both transports share one implementation.
    """
    message = extract_message(update)
    if message is not None:
        return message
    return extract_callback_query(update)


def command_entity(message: Message) -> MessageEntity | None:
    """Return the leading ``bot_command`` entity of a message, if any.

    A ``bot_command`` entity at a non-zero offset does not make the message a
    command; Telegram recognises commands only at the start of the text, so
    such a message stays plain text.
    """
    for entity in message.entities or ():
        if entity.type == BOT_COMMAND_TYPE and entity.offset == 0:
            return entity
    return None


def is_command_for_bot(message: Message, usernames: Sequence[str]) -> bool:
    """Return whether *message* is a bot command addressed to this bot.

    A command without a username is addressed to the bot that received it. A
    command that names a bot is accepted only when the name is one of the
    bot's active usernames, compared case-insensitively; a command addressed
    to another bot is ignored.

    Only the command token is inspected, and the original text keeps the
    username and the arguments unchanged.
    """
    entity = command_entity(message)
    if entity is None:
        return False

    text = message.text or ""
    token = text[entity.offset : entity.offset + entity.length]
    name = token.partition("@")[2]
    if not name:
        return True
    known = {username.casefold() for username in usernames}
    return name.casefold() in known


def stored_callback_query(
    raw_input: Sequence[dict[str, Any]],
) -> CallbackQuery | None:
    """Return the callback query a Job was created from, if any.

    Command and callback query Jobs always contain exactly one update, while a
    debounced Job contains messages only, so the first stored payload decides.
    The check is a function of the persisted input, which keeps the ACK
    behaviour reproducible from the database alone.
    """
    if not raw_input:
        return None
    return Update.model_validate(raw_input[0]).callback_query
