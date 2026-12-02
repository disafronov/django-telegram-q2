"""Attachment storage backend selection and content access."""

from __future__ import annotations

from django.conf import settings

from .models import JobAttachment

ATTACHMENT_BACKEND_DATABASE = "database"
ATTACHMENT_BACKEND_STORAGE = "storage"
ATTACHMENT_BACKENDS = {ATTACHMENT_BACKEND_DATABASE, ATTACHMENT_BACKEND_STORAGE}


def get_attachment_backend() -> str:
    """Return the configured write backend for new attachments."""
    backend = getattr(
        settings,
        "TELEGRAM_ATTACHMENT_STORAGE_BACKEND",
        ATTACHMENT_BACKEND_DATABASE,
    )
    if backend not in ATTACHMENT_BACKENDS:
        raise ValueError(
            "TELEGRAM_ATTACHMENT_STORAGE_BACKEND must be one of "
            f"{sorted(ATTACHMENT_BACKENDS)}, got {backend!r}"
        )
    return backend


def read_attachment_content(attachment: JobAttachment) -> bytes:
    """Read attachment bytes from whichever storage field is populated."""
    if attachment.content is not None:
        return bytes(attachment.content)

    if not attachment.file:
        raise ValueError(
            f"Attachment {attachment.attach_id!r} has neither content nor file"
        )

    attachment.file.open("rb")
    try:
        return bytes(attachment.file.read())
    finally:
        attachment.file.close()
