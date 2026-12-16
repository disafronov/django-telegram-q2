from typing import Any

from django.db import migrations, models

_INVALID_OUTPUT_ERROR = (
    "telegram_job contains Job(s) that finished processing with a NULL "
    "raw_output. This release requires every finished Job to store its "
    "delivery sequence: a successful result may be an empty list, and a "
    "processing error stores the reaction removal and the error message. "
    "Such rows were written by an intermediate 2.0 build and cannot be "
    "delivered without re-running processing. Stop qcluster, then archive or "
    "delete those rows, or reset their processing state so this release "
    "processes them again, and rerun migrate. The documented upgrade from 1.x "
    "already requires telegram_job to be empty; see README.md, 'Upgrading to "
    "2.0'."
)


def assert_finished_jobs_have_output(apps: Any, schema_editor: Any) -> None:
    """Refuse to add the invariant while rows violate it.

    Data is never fabricated or deleted automatically. The documented upgrade
    from 1.x starts from an empty Job table; this guard only catches rows left
    by an intermediate 2.0 build, and names them for the operator.
    """
    Job = apps.get_model("telegram", "Job")
    if Job.objects.filter(
        processing_finished_at__isnull=False,
        raw_output__isnull=True,
    ).exists():
        raise RuntimeError(_INVALID_OUTPUT_ERROR)


class Migration(migrations.Migration):

    dependencies = [
        ("telegram", "0009_job_ack_finished_at"),
    ]

    operations = [
        migrations.RunPython(
            assert_finished_jobs_have_output,
            migrations.RunPython.noop,
        ),
        # A finished processing stage always has a delivery sequence; the
        # presence of processing_error no longer makes an output optional.
        migrations.RemoveConstraint(
            model_name="job",
            name="tg_job_processing_finished_requires_result_or_error",
        ),
        migrations.AddConstraint(
            model_name="job",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("processing_finished_at__isnull", True),
                    ("raw_output__isnull", False),
                    _connector="OR",
                ),
                name="tg_job_processing_finished_requires_output",
            ),
        ),
        # Keep the delivery claim rule aligned with the same invariant: a
        # claim requires a finished stage with output, not an error.
        migrations.RemoveConstraint(
            model_name="job",
            name="tg_job_delivery_started_requires_output",
        ),
        migrations.AddConstraint(
            model_name="job",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("delivery_started_at__isnull", True),
                    models.Q(
                        ("processing_finished_at__isnull", False),
                        ("raw_output__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="tg_job_delivery_started_requires_output",
            ),
        ),
        # Readiness no longer checks processing_error, so the partial index
        # describes the actual predicate.
        migrations.RemoveIndex(
            model_name="job",
            name="tg_job_ready_delivery_idx",
        ),
        migrations.AddIndex(
            model_name="job",
            index=models.Index(
                condition=models.Q(
                    ("delivery_finished_at__isnull", True),
                    ("delivery_started_at__isnull", True),
                    ("processing_finished_at__isnull", False),
                ),
                fields=["created_at", "id"],
                name="tg_job_ready_delivery_idx",
            ),
        ),
    ]
