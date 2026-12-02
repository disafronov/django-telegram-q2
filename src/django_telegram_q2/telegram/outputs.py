"""Serialization, persistence, and restoration of native aiogram methods."""

from __future__ import annotations

import logging
from typing import Any

import aiogram.methods as methods_module
from aiogram.methods.base import TelegramMethod
from aiogram.types import BufferedInputFile
from aiogram.utils.serialization import deserialize_telegram_object
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from ..common.sanitize import sanitize_error
from .attachments import (
    ATTACHMENT_BACKEND_DATABASE,
    ATTACHMENT_BACKEND_STORAGE,
    get_attachment_backend,
    read_attachment_content,
)
from .models import Job, JobAttachment

logger = logging.getLogger(__name__)

MethodRegistry = dict[str, type[TelegramMethod[Any]]]


def build_method_registry() -> MethodRegistry:
    """Map every concrete aiogram API method name to its class."""
    registry: MethodRegistry = {}
    for name in getattr(methods_module, "__all__", ()):
        candidate = getattr(methods_module, name, None)
        if not isinstance(candidate, type):
            continue
        if not issubclass(candidate, TelegramMethod):
            continue
        if candidate is TelegramMethod:
            continue
        api_method = getattr(candidate, "__api_method__", None)
        if isinstance(api_method, str):
            registry[api_method] = candidate
    return registry


METHOD_REGISTRY: MethodRegistry = build_method_registry()


def serialize_methods(
    methods: list[TelegramMethod[Any]],
) -> tuple[list[dict[str, Any]], dict[str, BufferedInputFile]]:
    """Serialize methods and validate that every upload is BufferedInputFile."""
    serialized: list[dict[str, Any]] = []
    files: dict[str, BufferedInputFile] = {}

    for method in methods:
        if not isinstance(method, TelegramMethod):
            raise TypeError(
                "process() must return aiogram.telegram.methods.TelegramMethod "
                f"instances, got {type(method).__name__}"
            )

        dumped = deserialize_telegram_object(method)
        if not isinstance(dumped.data, dict):
            raise TypeError(
                f"aiogram produced non-dict data for {type(method).__name__}"
            )
        if dumped.data.get("method") != method.__api_method__:
            raise ValueError(
                f"Serialized method name mismatch for {type(method).__name__}"
            )

        for attach_id, file_obj in dumped.files.items():
            if type(file_obj) is not BufferedInputFile:
                raise TypeError(
                    "Only aiogram.types.BufferedInputFile is supported for durable "
                    f"attachments; got {type(file_obj).__name__} for "
                    f"attach://{attach_id}"
                )
            if attach_id in files:
                raise ValueError(f"Duplicate attachment identifier: {attach_id}")
            files[attach_id] = file_obj

        serialized.append(dumped.data)

    return serialized, files


def _persist_result(job: Job, serialized: list[dict[str, Any]]) -> None:
    """Persist the method payload list and mark processing finished."""
    job.raw_output = serialized
    job.processing_error = None
    job.delivery_cursor = 0
    job.processing_finished_at = timezone.now()
    job.save(
        update_fields=[
            "raw_output",
            "processing_error",
            "delivery_cursor",
            "processing_finished_at",
            "updated_at",
        ]
    )


def _store_database(
    job: Job,
    serialized: list[dict[str, Any]],
    files: dict[str, BufferedInputFile],
) -> None:
    """Store attachments and output in one database transaction."""
    with transaction.atomic():
        job.attachments.all().delete()
        JobAttachment.objects.bulk_create(
            [
                JobAttachment(
                    job=job,
                    attach_id=attach_id,
                    filename=file_obj.filename or "",
                    content=file_obj.data,
                    file="",
                )
                for attach_id, file_obj in files.items()
            ]
        )
        _persist_result(job, serialized)


def _store_storage(
    job: Job,
    serialized: list[dict[str, Any]],
    files: dict[str, BufferedInputFile],
) -> None:
    """Write files to Django Storage, then commit rows and output atomically."""
    created_files: list[tuple[Any, str]] = []
    attachments: list[JobAttachment] = []

    try:
        for attach_id, file_obj in files.items():
            attachment = JobAttachment(
                job=job,
                attach_id=attach_id,
                filename=file_obj.filename or "",
                content=None,
            )
            attachment.file.save(
                file_obj.filename or "",
                ContentFile(file_obj.data),
                save=False,
            )
            name = attachment.file.name
            if name is None:
                raise ValueError("Attachment storage did not assign a file name")
            created_files.append((attachment.file.storage, name))
            attachments.append(attachment)

        with transaction.atomic():
            job.attachments.all().delete()
            JobAttachment.objects.bulk_create(attachments)
            _persist_result(job, serialized)
    except Exception:
        # Storage writes are not part of the DB transaction: remove files that
        # were written before the DB operation failed.
        for storage, name in created_files:
            try:
                storage.delete(name)
            except Exception:
                logger.warning(
                    "Failed to clean up attachment file %s after save failure",
                    name,
                    exc_info=True,
                )
        raise


def store_result(
    job: Job,
    methods: list[TelegramMethod[Any]],
) -> None:
    """Serialize and persist methods plus attachments before delivery."""
    backend = get_attachment_backend()
    serialized, files = serialize_methods(methods)

    if backend == ATTACHMENT_BACKEND_DATABASE:
        _store_database(job, serialized, files)
    elif backend == ATTACHMENT_BACKEND_STORAGE:
        _store_storage(job, serialized, files)
    else:  # pragma: no cover - get_attachment_backend validates this
        raise ValueError(f"Unsupported attachment backend: {backend}")


def store_error(job: Job, error: str) -> None:
    """Clear any previous output and persist a processing error."""
    with transaction.atomic():
        job.attachments.all().delete()
        job.raw_output = None
        job.delivery_cursor = 0
        job.processing_error = sanitize_error(error)
        job.processing_finished_at = timezone.now()
        job.save(
            update_fields=[
                "raw_output",
                "delivery_cursor",
                "processing_error",
                "processing_finished_at",
                "updated_at",
            ]
        )


def _resolve_attachments(
    value: Any,
    attachments: dict[str, JobAttachment],
) -> Any:
    """Recursively replace ``attach://`` references with BufferedInputFile."""
    if isinstance(value, str):
        if not value.startswith("attach://"):
            return value
        attach_id = value[len("attach://") :]
        attachment = attachments.get(attach_id)
        if attachment is None:
            raise ValueError(f"Missing attachment for attach://{attach_id}")
        return BufferedInputFile(
            read_attachment_content(attachment),
            filename=attachment.filename,
        )
    if isinstance(value, dict):
        return {
            key: _resolve_attachments(item, attachments) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_resolve_attachments(item, attachments) for item in value]
    return value


def restore_methods(job: Job) -> list[TelegramMethod[Any]]:
    """Restore native methods and their BufferedInputFile attachments."""
    if job.raw_output is None:
        return []
    if not isinstance(job.raw_output, list):
        raise ValueError(
            "Job.raw_output is not a serialized list of TelegramMethod payloads"
        )

    attachments = {
        attachment.attach_id: attachment for attachment in job.attachments.all()
    }
    methods: list[TelegramMethod[Any]] = []

    for payload in job.raw_output:
        if not isinstance(payload, dict):
            raise ValueError("Serialized TelegramMethod payload must be a dict")
        method_name = payload.get("method")
        if not isinstance(method_name, str):
            raise ValueError("Serialized TelegramMethod is missing its method name")
        method_class = METHOD_REGISTRY.get(method_name)
        if method_class is None:
            raise ValueError(f"Unknown aiogram method: {method_name!r}")

        data = dict(payload)
        data.pop("method", None)
        methods.append(
            method_class.model_validate(_resolve_attachments(data, attachments))
        )

    return methods
