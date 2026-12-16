from typing import Any

from django.db import migrations, models

_LEGACY_SUBSCRIBER_ERROR = (
    "django-telegram-q2 2.0 cannot derive the chat_id, user_id, and message_id "
    "of existing Job or IntakeBuffer rows: those identifiers were not stored "
    "before this migration. Stop qcluster, archive or delete rows in "
    "telegram_job and telegram_intakebuffer, then rerun migrate. See README.md, "
    "'Upgrading to 2.0'."
)


def assert_no_legacy_pipeline_rows(apps: Any, schema_editor: Any) -> None:
    """Refuse to invent subscriber identifiers for existing pipeline rows."""
    Job = apps.get_model("telegram", "Job")
    IntakeBuffer = apps.get_model("telegram", "IntakeBuffer")
    if Job.objects.exists() or IntakeBuffer.objects.exists():
        raise RuntimeError(_LEGACY_SUBSCRIBER_ERROR)


class Migration(migrations.Migration):

    dependencies = [
        ("telegram", "0007_job_delivery_retries"),
    ]

    operations = [
        migrations.RunPython(
            assert_no_legacy_pipeline_rows,
            migrations.RunPython.noop,
        ),
        # Job subscriber key: native Telegram identifiers replace the opaque
        # reply target text.
        migrations.RenameField(
            model_name="job",
            old_name="reply_target",
            new_name="chat_id",
        ),
        migrations.AlterField(
            model_name="job",
            name="chat_id",
            field=models.BigIntegerField(),
        ),
        migrations.RenameField(
            model_name="job",
            old_name="reply_to_message_id",
            new_name="message_id",
        ),
        migrations.AddField(
            model_name="job",
            name="user_id",
            field=models.PositiveBigIntegerField(),
        ),
        # Intake buffers group by subscriber, not by chat alone.
        migrations.RenameField(
            model_name="intakebuffer",
            old_name="reply_to_message_id",
            new_name="message_id",
        ),
        migrations.AlterField(
            model_name="intakebuffer",
            name="chat_id",
            field=models.BigIntegerField(),
        ),
        migrations.AddField(
            model_name="intakebuffer",
            name="user_id",
            field=models.PositiveBigIntegerField(),
        ),
        migrations.RemoveConstraint(
            model_name="intakebuffer",
            name="tg_uniq_open_intake_buffer_per_bot_chat",
        ),
        migrations.AddConstraint(
            model_name="intakebuffer",
            constraint=models.UniqueConstraint(
                condition=models.Q(flushed_at__isnull=True),
                fields=("bot", "chat_id", "user_id"),
                name="tg_uniq_open_intake_buffer_per_subscriber",
            ),
        ),
        # Delivery now follows Job creation order, and the FIFO checks need a
        # subscriber-prefixed partial index for earlier unfinished Jobs.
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
                    models.Q(
                        ("raw_output__isnull", False),
                        ("processing_error__isnull", False),
                        _connector="OR",
                    ),
                ),
                fields=["created_at", "id"],
                name="tg_job_ready_delivery_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="job",
            index=models.Index(
                condition=models.Q(
                    ("processing_error__isnull", True),
                    ("processing_finished_at__isnull", True),
                ),
                fields=["bot", "chat_id", "user_id", "created_at", "id"],
                name="tg_job_fifo_processing_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="job",
            index=models.Index(
                condition=models.Q(("delivery_finished_at__isnull", True)),
                fields=["bot", "chat_id", "user_id", "created_at", "id"],
                name="tg_job_fifo_delivery_idx",
            ),
        ),
    ]
