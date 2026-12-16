from typing import Any

from django.db import migrations, models


def mark_existing_jobs_acknowledged(apps: Any, schema_editor: Any) -> None:
    """Treat Jobs created before this migration as already acknowledged.

    Those Jobs were never scheduled through an ACK → processing chain, so
    requiring a new ACK attempt would either stall pending Jobs forever or
    add a service reaction to messages that were already processed. Stamping
    ``ack_finished_at`` keeps their historical behaviour: no ACK, and
    therefore no automatic reaction cleanup either.
    """
    Job = apps.get_model("telegram", "Job")
    Job.objects.filter(ack_finished_at__isnull=True).update(
        ack_finished_at=models.F("created_at")
    )


class Migration(migrations.Migration):

    dependencies = [
        ("telegram", "0008_subscriber_fifo"),
    ]

    operations = [
        migrations.AddField(
            model_name="job",
            name="ack_finished_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(
            mark_existing_jobs_acknowledged,
            migrations.RunPython.noop,
        ),
        # Processing readiness now also requires a finished ACK attempt, and
        # the recovery poll looks for the opposite state. Each partial index
        # serves exactly one of the two queries.
        migrations.RemoveIndex(
            model_name="job",
            name="tg_job_ready_processing_idx",
        ),
        migrations.AddIndex(
            model_name="job",
            index=models.Index(
                condition=models.Q(
                    ("ack_finished_at__isnull", False),
                    ("processing_error__isnull", True),
                    ("processing_finished_at__isnull", True),
                    ("processing_started_at__isnull", True),
                ),
                fields=["created_at", "id"],
                name="tg_job_ready_processing_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="job",
            index=models.Index(
                condition=models.Q(
                    ("ack_finished_at__isnull", True),
                    ("processing_error__isnull", True),
                    ("processing_finished_at__isnull", True),
                    ("processing_started_at__isnull", True),
                ),
                fields=["created_at", "id"],
                name="tg_job_awaiting_ack_idx",
            ),
        ),
    ]
