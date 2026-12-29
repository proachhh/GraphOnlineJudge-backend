from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("school", "0007_monitor_delivery")]
    operations = [
        migrations.AddField(model_name="examparticipation", name="paused_at", field=models.DateTimeField(null=True)),
        migrations.AddField(model_name="exammonitorlog", name="message", field=models.CharField(max_length=300, null=True)),
        migrations.AddField(model_name="exammonitorlog", name="acknowledged_at", field=models.DateTimeField(null=True)),
    ]
