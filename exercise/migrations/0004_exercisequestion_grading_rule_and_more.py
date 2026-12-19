from django.db import migrations, models

import utils.models


class Migration(migrations.Migration):

    dependencies = [
        ('exercise', '0003_remove_boss_exam'),
    ]

    operations = [
        migrations.AddField(
            model_name='exerciseanswer',
            name='detail',
            field=utils.models.JSONField(default=list),
        ),
        migrations.AddField(
            model_name='exercisequestion',
            name='grading_rule',
            field=utils.models.JSONField(default=dict),
        ),
        migrations.AddField(
            model_name='exerciseset',
            name='fill_blank_rule',
            field=utils.models.JSONField(default=dict),
        ),
    ]
