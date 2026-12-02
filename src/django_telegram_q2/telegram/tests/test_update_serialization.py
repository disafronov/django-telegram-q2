"""Round-trip tests for aiogram update serialization.

The package stores aiogram updates as JSONField payloads. These tests exercise
the SDK's own serializer and verifies that deserialization restores native
``Update`` objects, including aliases, nested objects, attachments, Unicode,
and Telegram timestamps.
"""

import json

from aiogram.types import Update
from aiogram.utils.serialization import deserialize_telegram_object_to_python
from django.test import SimpleTestCase


def serialize(update: Update) -> dict:
    """Serialize an update with aiogram's JSON-compatible dumper."""
    return deserialize_telegram_object_to_python(
        update,
        include_api_method_name=False,
    )


def roundtrip(update: Update) -> Update:
    """Serialize, JSON-encode, decode, and restore an update."""
    payload = serialize(update)
    encoded = json.dumps(payload, ensure_ascii=False)
    return Update.model_validate(json.loads(encoded))


class UpdateSerializationRoundTripTests(SimpleTestCase):
    def test_text_message_with_unicode_nested_objects_and_alias(self):
        update = Update.model_validate(
            {
                "update_id": 10,
                "message": {
                    "message_id": 5,
                    "date": 1700000000,
                    "chat": {"id": 123, "type": "private", "first_name": "Alice"},
                    "from": {
                        "id": 7,
                        "is_bot": False,
                        "first_name": "Alice",
                        "username": "alice",
                    },
                    "text": "Привет ✅ 😀",
                    "entities": [
                        {"type": "bold", "offset": 0, "length": 6},
                        {
                            "type": "text_mention",
                            "offset": 7,
                            "length": 2,
                            "user": {"id": 9, "is_bot": False, "first_name": "Bob"},
                        },
                    ],
                    "reply_to_message": {
                        "message_id": 4,
                        "date": 1699999999,
                        "chat": {"id": 123, "type": "private"},
                        "text": "previous",
                    },
                    "link_preview_options": {
                        "is_disabled": True,
                        "url": "https://example.com",
                    },
                },
            }
        )

        payload = serialize(update)
        restored = roundtrip(update)

        self.assertEqual(restored, update)
        self.assertEqual(restored.message.text, "Привет ✅ 😀")
        self.assertEqual(restored.message.from_user.username, "alice")
        self.assertEqual(restored.message.entities[0].type, "bold")
        self.assertEqual(restored.message.entities[1].user.first_name, "Bob")
        self.assertEqual(restored.message.reply_to_message.message_id, 4)
        self.assertEqual(int(restored.message.date.timestamp()), 1700000000)
        # aiogram dumps canonical field names; ``populate_by_name`` restores them.
        self.assertIn("from_user", payload["message"])
        self.assertNotIn("from", payload["message"])

    def test_command_entities_roundtrip(self):
        update = Update.model_validate(
            {
                "update_id": 11,
                "message": {
                    "message_id": 6,
                    "date": 1700000001,
                    "chat": {"id": 123, "type": "private"},
                    "text": "/start@example_bot payload",
                    "entities": [{"type": "bot_command", "offset": 0, "length": 18}],
                },
            }
        )

        restored = roundtrip(update)

        self.assertEqual(restored, update)
        self.assertEqual(restored.message.text, "/start@example_bot payload")
        self.assertEqual(restored.message.entities[0].type, "bot_command")

    def test_callback_query_roundtrip(self):
        update = Update.model_validate(
            {
                "update_id": 12,
                "callback_query": {
                    "id": "callback-id",
                    "from": {"id": 7, "is_bot": False, "first_name": "Alice"},
                    "chat_instance": "chat-instance",
                    "data": "menu:open",
                    "message": {
                        "message_id": 8,
                        "date": 1700000002,
                        "chat": {"id": 123, "type": "private"},
                        "text": "Menu",
                        "reply_markup": {
                            "inline_keyboard": [
                                [
                                    {
                                        "text": "Open",
                                        "callback_data": "menu:open",
                                    }
                                ]
                            ]
                        },
                    },
                },
            }
        )

        restored = roundtrip(update)

        self.assertEqual(restored, update)
        self.assertEqual(restored.callback_query.data, "menu:open")
        self.assertEqual(
            restored.callback_query.message.reply_markup.inline_keyboard[0][0].text,
            "Open",
        )

    def test_attachment_message_roundtrip(self):
        update = Update.model_validate(
            {
                "update_id": 13,
                "message": {
                    "message_id": 9,
                    "date": 1700000003,
                    "chat": {"id": 123, "type": "supergroup", "title": "Group"},
                    "document": {
                        "file_id": "file-id",
                        "file_unique_id": "unique-id",
                        "file_name": "report.txt",
                        "mime_type": "text/plain",
                        "file_size": 12,
                        "thumbnail": {
                            "file_id": "thumb-id",
                            "file_unique_id": "thumb-unique",
                            "width": 1,
                            "height": 2,
                            "file_size": 3,
                        },
                    },
                    "caption": "Отчёт ✅",
                },
            }
        )

        restored = roundtrip(update)

        self.assertEqual(restored, update)
        self.assertEqual(restored.message.document.file_name, "report.txt")
        self.assertEqual(restored.message.document.thumbnail.width, 1)
        self.assertEqual(restored.message.caption, "Отчёт ✅")

    def test_photo_size_list_roundtrip(self):
        update = Update.model_validate(
            {
                "update_id": 14,
                "message": {
                    "message_id": 10,
                    "date": 1700000004,
                    "chat": {"id": 123, "type": "private"},
                    "photo": [
                        {
                            "file_id": "small",
                            "file_unique_id": "u1",
                            "width": 90,
                            "height": 90,
                        },
                        {
                            "file_id": "large",
                            "file_unique_id": "u2",
                            "width": 900,
                            "height": 900,
                        },
                    ],
                },
            }
        )

        restored = roundtrip(update)

        self.assertEqual(restored, update)
        self.assertEqual(
            [photo.file_id for photo in restored.message.photo],
            ["small", "large"],
        )

    def test_edited_message_keeps_both_timestamps(self):
        update = Update.model_validate(
            {
                "update_id": 15,
                "edited_message": {
                    "message_id": 11,
                    "date": 1700000005,
                    "edit_date": 1700000006,
                    "chat": {"id": 123, "type": "private"},
                    "text": "edited",
                },
            }
        )

        restored = roundtrip(update)

        self.assertEqual(restored, update)
        self.assertEqual(int(restored.edited_message.date.timestamp()), 1700000005)
        self.assertEqual(restored.edited_message.edit_date, 1700000006)

    def test_sdk_defaults_are_not_persisted(self):
        update = Update.model_validate(
            {
                "update_id": 16,
                "message": {
                    "message_id": 12,
                    "date": 1700000007,
                    "chat": {"id": 123, "type": "private"},
                    "text": "https://example.com",
                    "link_preview_options": {"url": "https://example.com"},
                },
            }
        )

        payload = serialize(update)

        self.assertNotIn(
            "prefer_small_media", payload["message"]["link_preview_options"]
        )
        self.assertNotIn(
            "prefer_large_media", payload["message"]["link_preview_options"]
        )
        self.assertNotIn("show_above_text", payload["message"]["link_preview_options"])
        self.assertEqual(roundtrip(update), update)
