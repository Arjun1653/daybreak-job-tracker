from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0008_dashboard")]
    operations = [
        migrations.AddField("webapproval", "gmail_message_id", models.CharField(blank=True, default="", max_length=200), preserve_default=False),
        migrations.AddField("webapproval", "gmail_thread_id", models.CharField(blank=True, db_index=True, default="", max_length=200), preserve_default=False),
    ]
