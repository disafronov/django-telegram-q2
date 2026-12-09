from typing import Any

from django.db import migrations, models

_UNSAFE_CLEANUP_STATE_ERROR = (
    "telegram_job contains Job(s) that finished processing without a finished "
    "ACK attempt or without a stored delivery sequence. This release runs the "
    "service reaction cleanup as a separate stage between processing and "
    "delivery, so those rows cannot be converted without guessing whether a "
    "reaction removal was already stored or executed. Stop qcluster, then "
    "archive, delete, or reset those Jobs so this release processes them "
    "again, and rerun migrate. The documented upgrade from 1.x already "
    "requires telegram_job to be empty; see README.md, 'Upgrading to 2.0'."
)


def assert_cleanup_state_is_recoverable(apps: Any, schema_editor: Any) -> None:
    """Refuse to backfill when a processed row has an ambiguous ACK state.

    Every Job that finished processing under the released pipeline also
    finished its ACK attempt and stored a delivery sequence. A row outside that
    state can only come from an intermediate build or a manual edit, and the
    migration must not guess whether its old ``raw_output`` already contains
    a service reaction removal.
    """
    Job = apps.get_model("telegram", "Job")
    if Job.objects.filter(
        processing_finished_at__isnull=False,
        ack_finished_at__isnull=True,
    ).exists():
        raise RuntimeError(_UNSAFE_CLEANUP_STATE_ERROR)
    if Job.objects.filter(
        processing_finished_at__isnull=False,
        raw_output__isnull=True,
    ).exists():
        raise RuntimeError(_UNSAFE_CLEANUP_STATE_ERROR)


def mark_existing_cleanup_finished(apps: Any, schema_editor: Any) -> None:
    """Treat the cleanup of every already processed Job as finished.

    Before this release the removal was appended to ``raw_output`` and executed
    by delivery, so the cleanup attempt was already part of the stored
    sequence. Stamping ``ack_cleanup_finished_at`` preserves that behaviour:
    the new cleanup task will not run, and the old operation list, cursor, and
    retry state stay untouched. Existing operations are not inspected,
    rewritten, or deleted, so an application reaction that was already part of
    a stored sequence is neither duplicated nor removed automatically.
    """
    Job = apps.get_model("telegram", "Job")
    Job.objects.filter(
        processing_finished_at__isnull=False,
        ack_cleanup_finished_at__isnull=True,
    ).update(ack_cleanup_finished_at=models.F("processing_finished_at"))


class Migration(migrations.Migration):

    dependencies = [
        ("telegram", "0013_bot_intake_and_ack_settings"),
    ]

    operations = [
        migrations.AddField(
            model_name="job",
            name="ack_cleanup_finished_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(
            assert_cleanup_state_is_recoverable,
            migrations.RunPython.noop,
        ),
        migrations.RunPython(
            mark_existing_cleanup_finished,
            migrations.RunPython.noop,
        ),
        migrations.AddConstraint(
            model_name="job",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("ack_cleanup_finished_at__isnull", True),
                    ("processing_finished_at__isnull", False),
                    _connector="OR",
                ),
                name="tg_job_ack_cleanup_requires_processing_finished",
            ),
        ),
        migrations.AddConstraint(
            model_name="job",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("delivery_started_at__isnull", True),
                    ("ack_cleanup_finished_at__isnull", False),
                    _connector="OR",
                ),
                name="tg_job_delivery_started_requires_ack_cleanup",
            ),
        ),
        migrations.RemoveIndex(
            model_name="job",
            name="tg_job_ready_delivery_idx",
        ),
        migrations.AddIndex(
            model_name="job",
            index=models.Index(
                condition=models.Q(
                    ("ack_cleanup_finished_at__isnull", False),
                    ("delivery_finished_at__isnull", True),
                    ("delivery_started_at__isnull", True),
                    ("processing_finished_at__isnull", False),
                ),
                fields=["created_at", "id"],
                name="tg_job_ready_delivery_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="job",
            index=models.Index(
                condition=models.Q(
                    ("ack_cleanup_finished_at__isnull", True),
                    ("delivery_started_at__isnull", True),
                    ("processing_finished_at__isnull", False),
                ),
                fields=["bot", "chat_id", "user_id", "created_at", "id"],
                name="tg_job_awaiting_cleanup_idx",
            ),
        ),
    ]
