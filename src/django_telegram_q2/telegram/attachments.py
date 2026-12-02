"""Attachment storage backend selection and content access."""

from __future__ import annotations

from django.conf import settings
from django.core.files.storage import Storage

from .models import JobAttachment
from .storage import get_attachment_storage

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


def get_attachment_storage_for(attachment: JobAttachment) -> Storage:
    """Return the storage backend that holds an existing attachment.

    The alias recorded on the attachment wins over the current setting. An
    empty alias (a legacy row or an unsaved instance) falls back to the
    configured alias.
    """
    return get_attachment_storage(attachment.storage_alias or None)


def read_attachment_content(attachment: JobAttachment) -> bytes:
    """Read attachment bytes from whichever storage field is populated."""
    if attachment.content is not None:
        return bytes(attachment.content)

    name = attachment.file.name
    if not name:
        raise ValueError(
            f"Attachment {attachment.attach_id!r} has neither content nor file"
        )

    storage = get_attachment_storage_for(attachment)
    file_obj = storage.open(name, "rb")
    try:
        return bytes(file_obj.read())
    finally:
        file_obj.close()
