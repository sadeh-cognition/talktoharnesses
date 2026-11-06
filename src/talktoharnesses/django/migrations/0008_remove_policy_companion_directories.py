"""Drop the column 0007 added once companion Git directories became derived.

Until 2026-11-06, 0007 was deleted instead of reversed, which left databases
that had applied it with a NOT NULL column the model no longer writes: every
policy save failed. Restoring 0007 and dropping the column here brings those
databases and new ones to the same schema.
"""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("talktoharnesses", "0007_policy_companion_directories"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="sandboxpolicyrevisionrecord",
            name="companion_directories",
        ),
    ]
