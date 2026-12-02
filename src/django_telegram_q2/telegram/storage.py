"""Django Storage proxy for JobAttachment files.

New attachments are written through the alias configured by
``TELEGRAM_ATTACHMENT_STORAGE``. Existing attachments persist the alias they
were written with on ``JobAttachment.storage_alias`` and must be read and
deleted through that saved alias, so later setting changes cannot make old
files unreachable.
"""

from __future__ import annotations

from datetime import datetime
from os import PathLike
from typing import Any

from django.conf import settings
from django.core.files.storage import Storage, storages


def get_attachment_storage_alias() -> str:
    """Return the storage alias currently configured for new attachments."""
    return getattr(settings, "TELEGRAM_ATTACHMENT_STORAGE", "default")


class ConfiguredStorage(Storage):
    """Proxy that delegates to a Django Storage alias.

    Without an explicit *alias* the proxy resolves the current
    ``TELEGRAM_ATTACHMENT_STORAGE`` setting on every access, which keeps model
    fields and test overrides dynamic. Passing an alias pins the proxy to that
    backend, which is required to read or delete an existing attachment.
    """

    def __init__(self, alias: str | None = None) -> None:
        self._alias = alias

    @property
    def _backend(self) -> Storage:
        alias = self._alias or get_attachment_storage_alias()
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


def get_attachment_storage(alias: str | None = None) -> Storage:
    """Return a proxy for *alias*, or for the configured write alias."""
    return ConfiguredStorage(alias)
