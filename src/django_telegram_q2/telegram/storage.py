"""Django Storage proxy for JobAttachment files.

The storage alias is resolved on every access so that ``TELEGRAM_ATTACHMENT_STORAGE``
and ``override_settings()`` take effect without rebuilding the model field.
"""

from __future__ import annotations

from datetime import datetime
from os import PathLike
from typing import Any

from django.conf import settings
from django.core.files.storage import Storage, storages


class ConfiguredStorage(Storage):
    """Proxy that delegates to the storage backend configured by alias."""

    @property
    def _backend(self) -> Storage:
        alias = getattr(settings, "TELEGRAM_ATTACHMENT_STORAGE", "default")
        return storages[alias]

    def open(self, name: str, mode: str = "rb") -> Any:
        return self._backend.open(name, mode)

    def save(
        self,
        name: str | None,
        content: Any,
        max_length: int | None = None,
    ) -> str:
        return self._backend.save(name, content, max_length)

    def delete(self, name: str) -> None:
        self._backend.delete(name)

    def exists(self, name: str) -> bool:
        return self._backend.exists(name)

    def listdir(self, path: str) -> tuple[list[str], list[str]]:
        return self._backend.listdir(path)

    def size(self, name: str) -> int:
        return self._backend.size(name)

    def url(self, name: str | None) -> str:
        return self._backend.url(name)

    def path(self, name: str) -> str:
        return self._backend.path(name)

    def get_accessed_time(self, name: str) -> datetime:
        return self._backend.get_accessed_time(name)

    def get_created_time(self, name: str) -> datetime:
        return self._backend.get_created_time(name)

    def get_modified_time(self, name: str) -> datetime:
        return self._backend.get_modified_time(name)

    def generate_filename(self, filename: str | PathLike[str]) -> str:
        return self._backend.generate_filename(filename)


def get_attachment_storage() -> Storage:
    """Return the attachment storage proxy used by ``JobAttachment.file``."""
    return ConfiguredStorage()
