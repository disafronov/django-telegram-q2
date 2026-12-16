"""Bind each Bot row to the native Telegram bot id reported by getMe.

Nothing is backfilled: a Telegram bot id may only come from Telegram itself, and
deriving one from a token without asking the API would be a guess. Existing
rows keep ``NULL`` until the first successful identity fetch, which the next
``telegram_setup`` cycle performs; from then on the row is bound to that bot and
only its token may be rotated.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("telegram", "0011_bot_telegram_usernames"),
    ]

    operations = [
        migrations.AddField(
            model_name="bot",
            name="telegram_bot_id",
            field=models.PositiveBigIntegerField(blank=True, null=True),
        ),
    ]
