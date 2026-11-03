from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("talktoharnesses", "0006_binding_session_model"),
    ]

    operations = [
        migrations.AddField(
            model_name="sandboxpolicyrevisionrecord",
            name="companion_directories",
            field=models.JSONField(default=dict),
        ),
    ]
