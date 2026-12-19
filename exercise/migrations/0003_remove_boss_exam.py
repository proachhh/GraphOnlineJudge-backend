from django.db import migrations


class Migration(migrations.Migration):
    """删除 Boss 考试模块。

    注意：本迁移会连同 Boss 试卷的历史作答数据一起删除（4 张表），不可逆。
    """

    dependencies = [
        ('exercise', '0002_auto_20260806_0635'),
    ]

    operations = [
        migrations.AlterUniqueTogether(
            name='bossanswer',
            unique_together=set(),
        ),
        migrations.RemoveField(
            model_name='bossanswer',
            name='question',
        ),
        migrations.RemoveField(
            model_name='bossanswer',
            name='submission',
        ),
        migrations.DeleteModel(
            name='BossAnswer',
        ),
        migrations.RemoveField(
            model_name='bosssubmission',
            name='exam',
        ),
        migrations.RemoveField(
            model_name='bosssubmission',
            name='user',
        ),
        migrations.DeleteModel(
            name='BossSubmission',
        ),
        migrations.RemoveField(
            model_name='bossquestion',
            name='exam',
        ),
        migrations.RemoveField(
            model_name='bossquestion',
            name='problem',
        ),
        migrations.DeleteModel(
            name='BossQuestion',
        ),
        migrations.RemoveField(
            model_name='bossexam',
            name='created_by',
        ),
        migrations.DeleteModel(
            name='BossExam',
        ),
    ]
