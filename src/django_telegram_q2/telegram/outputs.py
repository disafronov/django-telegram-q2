"""Serialization, persistence, and restoration of native aiogram methods."""

from __future__ import annotations

import logging
from typing import Any, get_args

import aiogram.methods as methods_module
from aiogram.methods import SendMessage, SetMessageReaction
from aiogram.methods.base import TelegramMethod
from aiogram.types import BufferedInputFile, InputFile
from aiogram.utils.serialization import deserialize_telegram_object
from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from pydantic import BaseModel

from ..common.sanitize import sanitize_error
from .attachments import (
    ATTACHMENT_BACKEND_DATABASE,
    ATTACHMENT_BACKEND_STORAGE,
    get_attachment_backend,
    read_attachment_content,
)
from .models import Job, JobAttachment
from .storage import get_attachment_storage, get_attachment_storage_alias

logger = logging.getLogger(__name__)

MethodRegistry = dict[str, type[TelegramMethod[Any]]]

ATTACH_PREFIX = "attach://"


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


def ack_reaction_enabled() -> bool:
    """Return whether the service ACK reaction is configured at all."""
    return bool(getattr(settings, "TELEGRAM_ACK_REACTION", ""))


def targets_source_message(job: Job, method: TelegramMethod[Any]) -> bool:
    """Return whether *method* changes the reaction of the Job's message.

    Only a reaction on the exact ``(chat_id, message_id)`` pair the Job was
    created from belongs to the service reaction lifecycle. Reactions on any
    other message are application output and never count as a replacement.
    """
    return (
        isinstance(method, SetMessageReaction)
        and method.message_id == job.message_id
        and method.chat_id == job.chat_id
    )


def _ack_cleanup_method(job: Job) -> SetMessageReaction | None:
    """Return the operation that removes the service ACK reaction, if any.

    A reaction can only exist when ACK is configured, the attempt finished, and
    the Job has a source message. The returned operation is a normal delivery
    operation: the delivery policy, not this helper, decides what happens when
    Telegram rejects it.
    """
    if (
        not ack_reaction_enabled()
        or job.ack_finished_at is None
        or job.message_id is None
    ):
        return None
    return SetMessageReaction(
        chat_id=job.chat_id,
        message_id=job.message_id,
        reaction=[],
    )


def _with_ack_cleanup(
    job: Job,
    methods: list[TelegramMethod[Any]],
) -> list[TelegramMethod[Any]]:
    """Append the removal of the service ACK reaction when the app keeps none.

    The removal becomes a regular delivery operation, so it is serialized into
    ``raw_output`` together with the application operations. It therefore
    shares their cursor, automatic retry schedule, FIFO position, and terminal
    failure semantics: there is no separate cleanup step that could be lost
    between a finished delivery and the removal itself.

    An application that reacts to the source message owns that reaction: a set
    keeps it as is, and an explicit removal already clears the service
    reaction. Only when the application returns no reaction operation for the
    source message (including an empty operation list) is the cleanup added.
    A disabled ACK never added a service reaction, so there is nothing to
    remove.
    """
    cleanup = _ack_cleanup_method(job)
    if cleanup is None:
        return methods
    if any(targets_source_message(job, method) for method in methods):
        return methods
    return [*methods, cleanup]


def error_delivery_methods(
    job: Job,
    error: str,
) -> list[TelegramMethod[Any]]:
    """Return the native operations that deliver a processing error.

    A failed Job has no application output, but its delivery is a normal
    persistent operation sequence: the optional service reaction removal comes
    first and the error message follows. Both are serialized into
    ``raw_output``, so each one has its own cursor position and retry budget,
    a confirmed removal is never repeated, and the error message cannot be sent
    before the reaction is gone.

    ``processing_error`` keeps the sanitized processing failure as information;
    it is no longer the delivery trigger itself.
    """
    methods: list[TelegramMethod[Any]] = []
    cleanup = _ack_cleanup_method(job)
    if cleanup is not None:
        methods.append(cleanup)
    methods.append(
        SendMessage(
            chat_id=job.chat_id,
            text=error,
            reply_to_message_id=job.message_id,
            allow_sending_without_reply=job.message_id is not None,
        )
    )
    return methods


def _persist_result(job: Job, serialized: list[dict[str, Any]]) -> None:
    """Persist the method payload list and mark processing finished.

    A new result starts a new delivery sequence, so the previous cursor, retry
    budget, and delivery error are cleared in the same update.
    """
    job.raw_output = serialized
    job.processing_error = None
    job.delivery_cursor = 0
    job.delivery_attempt_count = 0
    job.delivery_next_retry_at = None
    job.delivery_error = None
    job.processing_finished_at = timezone.now()
    job.save(
        update_fields=[
            "raw_output",
            "processing_error",
            "delivery_cursor",
            "delivery_attempt_count",
            "delivery_next_retry_at",
            "delivery_error",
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
                    storage_alias="",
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
    alias = get_attachment_storage_alias()
    storage = get_attachment_storage(alias)
    created_files: list[tuple[Any, str]] = []
    attachments: list[JobAttachment] = []

    try:
        for attach_id, file_obj in files.items():
            attachment = JobAttachment(
                job=job,
                attach_id=attach_id,
                filename=file_obj.filename or "",
                content=None,
                storage_alias=alias,
            )
            # Write through the alias captured for this attachment so the
            # recorded alias and the physical location cannot diverge.
            attachment.file.storage = storage
            attachment.file.save(
                file_obj.filename or "",
                ContentFile(file_obj.data),
                save=False,
            )
            name = attachment.file.name
            if name is None:
                raise ValueError("Attachment storage did not assign a file name")
            created_files.append((storage, name))
            attachments.append(attachment)

        with transaction.atomic():
            job.attachments.all().delete()
            JobAttachment.objects.bulk_create(attachments)
            _persist_result(job, serialized)
    except Exception:
        # Storage writes are not part of the DB transaction: remove files that
        # were written before the DB operation failed.
        for created_storage, name in created_files:
            try:
                created_storage.delete(name)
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
    """Serialize and persist methods plus attachments before delivery.

    The service ACK reaction cleanup is appended to the persisted operation
    list when the application does not own the source message reaction, so the
    reaction lifecycle is durable and retried like any other operation.
    """
    backend = get_attachment_backend()
    serialized, files = serialize_methods(_with_ack_cleanup(job, methods))

    if backend == ATTACHMENT_BACKEND_DATABASE:
        _store_database(job, serialized, files)
    elif backend == ATTACHMENT_BACKEND_STORAGE:
        _store_storage(job, serialized, files)
    else:  # pragma: no cover - get_attachment_backend validates this
        raise ValueError(f"Unsupported attachment backend: {backend}")


def store_error(job: Job, error: str) -> None:
    """Replace any previous output with a processing-error delivery sequence.

    ``processing_error`` keeps the sanitized failure as information.
    ``raw_output`` now holds the operations that deliver it through the normal
    persistent sequence: the optional service reaction removal followed by the
    error message. Delivery therefore uses the same cursor, per-operation retry
    budget, and terminal-failure rules as a successful result, and a confirmed
    removal is never repeated.
    """
    sanitized = sanitize_error(error)
    serialized, _files = serialize_methods(error_delivery_methods(job, sanitized))
    with transaction.atomic():
        job.attachments.all().delete()
        job.raw_output = serialized
        job.delivery_cursor = 0
        job.delivery_attempt_count = 0
        job.delivery_next_retry_at = None
        job.delivery_error = None
        job.processing_error = sanitized
        job.processing_finished_at = timezone.now()
        job.save(
            update_fields=[
                "raw_output",
                "delivery_cursor",
                "delivery_attempt_count",
                "delivery_next_retry_at",
                "delivery_error",
                "processing_error",
                "processing_finished_at",
                "updated_at",
            ]
        )


def materialize_error_delivery(job: Job) -> None:
    """Persist the error delivery sequence of a Job that has none.

    Rows written by an earlier 2.0 build (or by external code) can carry
    ``processing_error`` with a NULL ``raw_output``. The delivery claim calls
    this before the first operation runs, so the error message is delivered
    through the same persistent sequence instead of being silently skipped.
    """
    serialized, _files = serialize_methods(
        error_delivery_methods(job, job.processing_error or "")
    )
    job.raw_output = serialized
    job.delivery_cursor = 0
    job.delivery_attempt_count = 0
    job.delivery_next_retry_at = None
    job.save(
        update_fields=[
            "raw_output",
            "delivery_cursor",
            "delivery_attempt_count",
            "delivery_next_retry_at",
            "updated_at",
        ]
    )


class _AttachmentLoader:
    """Load attachments on demand and never fetch already-delivered ones."""

    def __init__(self, job: Job) -> None:
        self._job = job
        self._cache: dict[str, JobAttachment] = {}

    def get(self, attach_id: str) -> JobAttachment:
        attachment = self._cache.get(attach_id)
        if attachment is None:
            attachment = self._job.attachments.filter(attach_id=attach_id).first()
            if attachment is None:
                raise ValueError(f"Missing attachment for attach://{attach_id}")
            self._cache[attach_id] = attachment
        return attachment


def _annotation_accepts_input_file(annotation: Any) -> bool:
    """Return whether a pydantic annotation describes a Telegram file field.

    aiogram declares file parameters as ``InputFile`` or a union that includes
    it, so the annotation identifies genuine ``attach://`` references without a
    hand-maintained list of method field names.
    """
    if annotation is None:
        return False
    if annotation is InputFile:
        return True
    if isinstance(annotation, type) and issubclass(annotation, InputFile):
        return True
    return any(
        _annotation_accepts_input_file(argument) for argument in get_args(annotation)
    )


def _item_annotation(annotation: Any) -> Any:
    """Return the element annotation of a list-like annotation, if any."""
    arguments = get_args(annotation)
    return arguments[0] if arguments else None


def _model_classes(annotation: Any) -> list[type[BaseModel]]:
    """Collect aiogram model classes referenced by an annotation."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    classes: list[type[BaseModel]] = []
    for argument in get_args(annotation):
        classes.extend(_model_classes(argument))
    return classes


def _select_model_class(
    annotation: Any,
    value: dict[str, Any],
) -> type[BaseModel] | None:
    """Pick the concrete model class for a nested payload dict."""
    candidates = _model_classes(annotation)
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    discriminator = value.get("type")
    if isinstance(discriminator, str):
        for candidate in candidates:
            field = candidate.model_fields.get("type")
            if field is None:
                continue
            allowed = get_args(field.annotation) or (field.default,)
            if any(
                argument == discriminator
                or getattr(argument, "value", argument) == discriminator
                for argument in allowed
            ):
                return candidate

    # Fall back to a unique field-name match for undiscriminated unions.
    matches = [
        candidate
        for candidate in candidates
        if set(value).issubset(candidate.model_fields.keys())
    ]
    return matches[0] if len(matches) == 1 else None


def _resolve_mapping(
    value: dict[str, Any],
    model_class: type[BaseModel] | None,
    attachments: _AttachmentLoader,
) -> dict[str, Any]:
    """Resolve attachment references in a payload mapping."""
    fields = model_class.model_fields if model_class is not None else {}
    return {
        key: _resolve_raw(
            item,
            fields[key].annotation if key in fields else None,
            attachments,
        )
        for key, item in value.items()
    }


def _resolve_raw(
    value: Any,
    annotation: Any,
    attachments: _AttachmentLoader,
) -> Any:
    """Resolve genuine attachment references in a raw payload value."""
    if isinstance(value, str):
        if not value.startswith(ATTACH_PREFIX):
            return value
        # A plain text field keeps its literal value even when it looks like a
        # reference to an existing attachment.
        if not _annotation_accepts_input_file(annotation):
            return value
        attachment = attachments.get(value[len(ATTACH_PREFIX) :])
        return BufferedInputFile(
            read_attachment_content(attachment),
            filename=attachment.filename,
        )
    if isinstance(value, list):
        item_annotation = _item_annotation(annotation)
        return [_resolve_raw(item, item_annotation, attachments) for item in value]
    if isinstance(value, dict):
        return _resolve_mapping(
            value,
            _select_model_class(annotation, value),
            attachments,
        )
    return value


def restore_methods(
    job: Job,
    cursor: int = 0,
) -> list[TelegramMethod[Any]]:
    """Restore the methods that still need delivery, starting at *cursor*.

    The returned list is a slice of the stored operation list, so an item at
    position ``n`` has the absolute index ``cursor + n``. Attachments are loaded
    lazily only when a remaining operation actually references them; an
    unavailable attachment of an already delivered operation is never read.
    """
    if job.raw_output is None:
        return []
    if not isinstance(job.raw_output, list):
        raise ValueError(
            "Job.raw_output is not a serialized list of TelegramMethod payloads"
        )
    if cursor < 0:
        raise ValueError("Job.delivery_cursor must not be negative")
    if cursor >= len(job.raw_output):
        return []

    attachments = _AttachmentLoader(job)
    methods: list[TelegramMethod[Any]] = []

    for payload in job.raw_output[cursor:]:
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
        resolved = _resolve_raw(data, method_class, attachments)
        methods.append(method_class.model_validate(resolved))

    return methods
