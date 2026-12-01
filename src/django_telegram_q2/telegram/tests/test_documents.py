"""Tests for response document format selection."""

from django.test import SimpleTestCase

from ..documents import (
    TELEGRAM_DOCUMENT_FORMAT_HTML,
    TELEGRAM_DOCUMENT_FORMAT_MARKDOWN,
    TELEGRAM_DOCUMENT_FORMAT_TEXT,
    detect_document_format,
    document_format_filename,
)


class DocumentFormatTests(SimpleTestCase):
    def test_detects_document_formats(self):
        self.assertEqual(
            detect_document_format("<b>Hello</b>"),
            TELEGRAM_DOCUMENT_FORMAT_HTML,
        )
        self.assertEqual(
            detect_document_format("<div>Hello</div>"),
            TELEGRAM_DOCUMENT_FORMAT_HTML,
        )
        self.assertEqual(
            detect_document_format("**Hello**"),
            TELEGRAM_DOCUMENT_FORMAT_MARKDOWN,
        )
        self.assertEqual(
            detect_document_format("Hello"),
            TELEGRAM_DOCUMENT_FORMAT_TEXT,
        )

    def test_document_format_filename(self):
        self.assertEqual(
            document_format_filename(123, TELEGRAM_DOCUMENT_FORMAT_HTML),
            "response-123.html",
        )
        self.assertEqual(
            document_format_filename(123, TELEGRAM_DOCUMENT_FORMAT_MARKDOWN),
            "response-123.md",
        )
        self.assertEqual(
            document_format_filename(123, TELEGRAM_DOCUMENT_FORMAT_TEXT),
            "response-123.txt",
        )
