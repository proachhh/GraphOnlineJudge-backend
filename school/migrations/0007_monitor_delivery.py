from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("school", "0006_exam_operations")]
    operations = [
        migrations.AddField(model_name="exammonitorlog", name="event_id", field=models.UUIDField(null=True)),
        migrations.AddField(model_name="exammonitorlog", name="occurred_at", field=models.DateTimeField(null=True)),
        migrations.AddField(model_name="exammonitorlog", name="duration", field=models.PositiveIntegerField(null=True)),
        migrations.AddConstraint(
            model_name="exammonitorlog",
            constraint=models.UniqueConstraint(fields=["exam", "user", "event_id"], name="school_monitor_event_once"),
        ),
    ]
