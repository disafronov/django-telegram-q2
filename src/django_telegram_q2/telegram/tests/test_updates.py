"""Tests for classifying supported events from aiogram updates."""

from aiogram.types import CallbackQuery, Message, Update
from django.test import SimpleTestCase

from ..updates import (
    command_entity,
    extract_callback_query,
    extract_event,
    extract_message,
    is_command_for_bot,
    stored_callback_query,
)


def make_update(
    update_id: int = 1,
    *,
    text: str | None = None,
    entities: list[dict] | None = None,
    message_id: int = 7,
    chat_id: int = 42,
    chat_type: str = "private",
    user_id: int | None = 7,
    date: int = 1700000000,
) -> Update:
    """Build an aiogram Update with a single text-capable message."""
    message = {
        "message_id": message_id,
        "date": date,
        "chat": {"id": chat_id, "type": chat_type},
    }
    if user_id is not None:
        message["from"] = {"id": user_id, "is_bot": False, "first_name": "Alice"}
    if text is not None:
        message["text"] = text
    if entities is not None:
        message["entities"] = entities
    return Update.model_validate({"update_id": update_id, "message": message})


def make_callback_update(
    update_id: int = 1,
    *,
    data: str | None = "payload",
    callback_id: str = "callback-1",
    chat_id: int = -100,
    chat_type: str = "supergroup",
    message_id: int = 5,
    user_id: int | None = 9,
    inaccessible: bool = False,
    inline_message_id: str | None = None,
) -> Update:
    """Build an aiogram Update with a single callback query."""
    query: dict = {
        "id": callback_id,
        "chat_instance": "chat-instance",
    }
    if user_id is not None:
        query["from"] = {"id": user_id, "is_bot": False, "first_name": "Bob"}
    if data is not None:
        query["data"] = data
    if inline_message_id is not None:
        query["inline_message_id"] = inline_message_id
    else:
        query["message"] = {
            "chat": {"id": chat_id, "type": chat_type},
            "message_id": message_id,
            # InaccessibleMessage carries the SDK's Literal[0] placeholder.
            "date": 0 if inaccessible else 1700000000,
        }
    return Update.model_validate({"update_id": update_id, "callback_query": query})


def command_entities(text: str) -> list[dict]:
    """Return a leading ``bot_command`` entity for the command part of *text*."""
    token = text.split(" ", 1)[0]
    return [{"type": "bot_command", "offset": 0, "length": len(token)}]


class ExtractMessageTests(SimpleTestCase):
    def test_returns_message_for_plain_text(self):
        update = make_update(text="  hello  ")

        message = extract_message(update)

        self.assertIsNotNone(message)
        assert message is not None
        self.assertEqual(message.message_id, 7)
        self.assertEqual(message.chat.id, 42)
        self.assertEqual(message.text, "  hello  ")

    def test_returns_message_for_a_bot_command(self):
        update = make_update(text="/start", entities=command_entities("/start"))

        message = extract_message(update)

        self.assertIsNotNone(message)

    def test_returns_message_for_slash_text_without_an_entity(self):
        update = make_update(text="/notacommand")

        message = extract_message(update)

        self.assertIsNotNone(message)
        assert message is not None
        self.assertEqual(message.text, "/notacommand")

    def test_ignores_update_without_message(self):
        self.assertIsNone(extract_message(Update(update_id=1)))

    def test_ignores_message_without_text(self):
        self.assertIsNone(extract_message(make_update()))

    def test_ignores_blank_text(self):
        self.assertIsNone(extract_message(make_update(text="   ")))

    def test_ignores_message_without_sender(self):
        self.assertIsNone(extract_message(make_update(text="hello", user_id=None)))

    def test_ignores_non_message_update(self):
        message = make_update(text="hello").message
        update = Update(update_id=1, edited_message=message)

        self.assertIsNone(extract_message(update))


class ExtractCallbackQueryTests(SimpleTestCase):
    def test_returns_callback_query_of_a_group_message(self):
        update = make_callback_update(data="confirm:1", user_id=11)

        query = extract_callback_query(update)

        self.assertIsNotNone(query)
        assert query is not None
        self.assertEqual(query.id, "callback-1")
        self.assertEqual(query.data, "confirm:1")
        self.assertEqual(query.from_user.id, 11)
        assert query.message is not None
        self.assertEqual(query.message.chat.id, -100)
        self.assertEqual(query.message.message_id, 5)

    def test_returns_callback_query_with_inaccessible_message(self):
        update = make_callback_update(inaccessible=True)

        query = extract_callback_query(update)

        self.assertIsNotNone(query)
        assert query is not None
        assert query.message is not None
        self.assertEqual(query.message.chat.id, -100)
        self.assertEqual(query.message.message_id, 5)

    def test_ignores_inline_only_callback_query(self):
        update = make_callback_update(inline_message_id="inline-1")

        self.assertIsNone(extract_callback_query(update))

    def test_ignores_update_without_callback_query(self):
        self.assertIsNone(extract_callback_query(Update(update_id=1)))


class ExtractEventTests(SimpleTestCase):
    def test_returns_message(self):
        update = make_update(text="hello")

        self.assertIsInstance(extract_event(update), Message)

    def test_returns_callback_query(self):
        update = make_callback_update()

        self.assertIsInstance(extract_event(update), CallbackQuery)

    def test_returns_none_for_unsupported_update(self):
        self.assertIsNone(extract_event(Update(update_id=1)))
        self.assertIsNone(extract_event(make_callback_update(inline_message_id="x")))


class CommandEntityTests(SimpleTestCase):
    def test_returns_leading_bot_command_entity(self):
        update = make_update(text="/start arg", entities=command_entities("/start"))
        assert update.message is not None

        entity = command_entity(update.message)

        self.assertIsNotNone(entity)
        assert entity is not None
        self.assertEqual(entity.offset, 0)
        self.assertEqual(entity.length, len("/start"))

    def test_ignores_bot_command_at_non_zero_offset(self):
        update = make_update(
            text="please /start",
            entities=[{"type": "bot_command", "offset": 7, "length": 6}],
        )
        assert update.message is not None

        self.assertIsNone(command_entity(update.message))

    def test_ignores_other_entity_types(self):
        update = make_update(
            text="hello",
            entities=[{"type": "bold", "offset": 0, "length": 5}],
        )
        assert update.message is not None

        self.assertIsNone(command_entity(update.message))

    def test_returns_none_without_entities(self):
        update = make_update(text="/start")
        assert update.message is not None

        self.assertIsNone(command_entity(update.message))


class CommandRecognitionTests(SimpleTestCase):
    def is_command(self, text: str, usernames: list[str]) -> bool:
        update = make_update(text=text, entities=command_entities(text))
        assert update.message is not None
        return is_command_for_bot(update.message, usernames)

    def test_accepts_command_without_username(self):
        self.assertTrue(self.is_command("/start", ["MyBot"]))

    def test_accepts_command_with_arguments(self):
        self.assertTrue(self.is_command("/start first second", ["MyBot"]))

    def test_accepts_command_with_own_username(self):
        self.assertTrue(self.is_command("/start@MyBot", ["MyBot"]))

    def test_accepts_command_with_alternative_active_username(self):
        self.assertTrue(self.is_command("/start@AltBot", ["MyBot", "AltBot"]))

    def test_compares_username_case_insensitively(self):
        self.assertTrue(self.is_command("/Start@mybot", ["MyBot"]))

    def test_rejects_command_for_another_bot(self):
        self.assertFalse(self.is_command("/start@OtherBot", ["MyBot"]))

    def test_rejects_command_without_known_identity(self):
        self.assertFalse(self.is_command("/start@MyBot", []))

    def test_rejects_text_without_a_command_entity(self):
        update = make_update(text="/start@MyBot")
        assert update.message is not None

        self.assertFalse(is_command_for_bot(update.message, ["MyBot"]))

    def test_rejects_entity_at_non_zero_offset(self):
        update = make_update(
            text="please /start@MyBot",
            entities=[{"type": "bot_command", "offset": 7, "length": 13}],
        )
        assert update.message is not None

        self.assertFalse(is_command_for_bot(update.message, ["MyBot"]))

    def test_keeps_the_original_text_and_entities(self):
        text = "/start@MyBot keep me"
        update = make_update(text=text, entities=command_entities(text))
        assert update.message is not None

        self.assertTrue(is_command_for_bot(update.message, ["MyBot"]))
        self.assertEqual(update.message.text, text)
        self.assertEqual(
            [entity.type for entity in update.message.entities or ()],
            ["bot_command"],
        )


class StoredCallbackQueryTests(SimpleTestCase):
    def payloads(self, *updates: Update) -> list[dict]:
        from aiogram.utils.serialization import deserialize_telegram_object_to_python

        return [
            deserialize_telegram_object_to_python(
                update,
                include_api_method_name=False,
            )
            for update in updates
        ]

    def test_returns_the_stored_callback_query(self):
        payloads = self.payloads(make_callback_update(callback_id="stored"))

        query = stored_callback_query(payloads)

        self.assertIsNotNone(query)
        assert query is not None
        self.assertEqual(query.id, "stored")

    def test_returns_none_for_message_jobs(self):
        payloads = self.payloads(make_update(text="hello"), make_update(text="world"))

        self.assertIsNone(stored_callback_query(payloads))

    def test_returns_none_without_stored_updates(self):
        self.assertIsNone(stored_callback_query([]))
