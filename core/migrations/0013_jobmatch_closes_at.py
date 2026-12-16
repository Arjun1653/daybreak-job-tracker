from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0012_discovery_search_stats")]

    operations = [
        migrations.AddField(
            model_name="jobmatch",
            name="closes_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
