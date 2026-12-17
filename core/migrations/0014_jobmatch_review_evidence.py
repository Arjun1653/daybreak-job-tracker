from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0013_jobmatch_closes_at")]

    operations = [
        migrations.AddField(
            model_name="jobmatch",
            name="review_evidence",
            field=models.JSONField(blank=True, default=dict, editable=False),
        ),
    ]
