from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("talktoharnesses", "0005_normalize_harness_modes"),
    ]

    operations = [
        migrations.AddField(
            model_name="conversationbindingrecord",
            name="session_model",
            field=models.CharField(blank=True, max_length=255, null=True),
        ),
    ]
