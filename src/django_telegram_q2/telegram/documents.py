"""Helpers for choosing the document format of a Telegram response."""

import re

TELEGRAM_DOCUMENT_FORMAT_HTML = "html"
TELEGRAM_DOCUMENT_FORMAT_MARKDOWN = "markdown"
TELEGRAM_DOCUMENT_FORMAT_TEXT = "text"

_STANDARD_HTML_TAG_RE = re.compile(r"</?[a-z][a-z0-9-]*(?:\s+[^>]*)?>", re.IGNORECASE)
_STANDARD_MARKDOWN_PATTERNS = (
    re.compile(r"```[\s\S]+?```"),
    re.compile(r"`[^`\n]+`"),
    re.compile(r"\*\*[^*\n]+\*\*"),
    re.compile(r"(?<!\*)\*[^*\n]+\*(?!\*)"),
    re.compile(r"__[^_\n]+__"),
    re.compile(r"(?<!_)_[^_\n]+_(?!_)"),
    re.compile(r"^\s{0,3}#{1,6}\s+\S", re.MULTILINE),
    re.compile(r"^\s{0,3}[-*+]\s+\S", re.MULTILINE),
    re.compile(r"^\s{0,3}\d+\.\s+\S", re.MULTILINE),
    re.compile(r"\[[^\]\n]+\]\([^) \n]+\)"),
)


def detect_document_format(text: str) -> str:
    """Detect the best file format for long text responses."""
    if _STANDARD_HTML_TAG_RE.search(text):
        return TELEGRAM_DOCUMENT_FORMAT_HTML
    if any(pattern.search(text) for pattern in _STANDARD_MARKDOWN_PATTERNS):
        return TELEGRAM_DOCUMENT_FORMAT_MARKDOWN
    return TELEGRAM_DOCUMENT_FORMAT_TEXT


def document_format_filename(job_id: int | None, document_format: str) -> str:
    extension = {
        TELEGRAM_DOCUMENT_FORMAT_HTML: "html",
        TELEGRAM_DOCUMENT_FORMAT_MARKDOWN: "md",
        TELEGRAM_DOCUMENT_FORMAT_TEXT: "txt",
    }[document_format]
    return f"response-{job_id}.{extension}"
