from django.db import models

from account.models import User
from problem.models import Problem
from utils.models import JSONField, RichTextField


class ExerciseSet(models.Model):
    """试题集"""
    title = models.TextField()
    description = models.TextField(null=True)
    # knowledge topic name, e.g. "动态规划"
    topic = models.TextField()
    # Low / Mid / High
    difficulty = models.TextField(default="Mid")
    created_by = models.ForeignKey(User, on_delete=models.CASCADE)
    create_time = models.DateTimeField(auto_now_add=True)
    update_time = models.DateTimeField(auto_now=True)
    is_published = models.BooleanField(default=False)
    # minutes, null = no limit
    time_limit = models.IntegerField(null=True)
    # max attempts per user, null = unlimited
    max_attempts = models.IntegerField(null=True)
    # whether students can see their score after submission
    show_score = models.BooleanField(default=True)
    # whether students can see the ranking
    show_ranking = models.BooleanField(default=True)
    # store extra info like tags
    meta = JSONField(default=dict)
    # 题集内填空题的默认判分规则，单题可通过 grading_rule 覆盖
    # {"per_blank": True, "ignore_case": False, "space_mode": "trim"}
    fill_blank_rule = JSONField(default=dict)

    class Meta:
        db_table = "exercise_set"
        ordering = ("-create_time",)


class QuestionBank(models.Model):
    """题集和考试共用的试题库。多选、判断仅用于考试和班级作业。"""
    # choice / multiple_choice / true_false / fill_blank / short_answer
    question_type = models.TextField(default='choice')
    content = RichTextField()
    # for choice questions: [{"key": "A", "text": "..."}]
    choices = JSONField(default=list)
    # for choice: "A"; for fill_blank: JSON array, one entry per blank, alternatives split by "|"
    correct_answer = models.TextField(null=True)
    explanation = models.TextField(null=True)
    # 填空题的判分规则，为空表示由引用它的题集决定
    grading_rule = JSONField(default=dict)
    # 加入题集时的默认分值，各题集可以各自调整
    default_score = models.IntegerField(default=10)
    topic = models.TextField(null=True)
    # Low / Mid / High
    difficulty = models.TextField(default='Mid')
    created_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    create_time = models.DateTimeField(auto_now_add=True)
    update_time = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "question_bank"
        ordering = ("-create_time",)


class ExerciseQuestion(models.Model):
    """试题集中的题目"""
    exercise_set = models.ForeignKey(ExerciseSet, related_name='questions', on_delete=models.CASCADE)
    # linked OJ problem, null for pure quiz questions
    problem = models.ForeignKey(Problem, null=True, on_delete=models.SET_NULL)
    order = models.IntegerField(default=0)
    # choice / fill_blank / code / short_answer
    question_type = models.TextField(default='choice')
    content = RichTextField()
    # for choice questions: [{"key": "A", "text": "..."}]
    choices = JSONField(default=list)
    # for choice: "A"; for fill_blank: JSON array, one entry per blank, alternatives split by "|";
    # for code: expected output; null for AI-graded
    correct_answer = models.TextField(null=True)
    # 填空题的单题判分规则，为空表示沿用题集的 fill_blank_rule
    grading_rule = JSONField(default=dict)
    # 来自试题库的题目记录来源；在题集里被改动后会脱离试题库成为独立题目
    bank_question = models.ForeignKey(QuestionBank, null=True, on_delete=models.SET_NULL, related_name='exercise_questions')
    score = models.IntegerField(default=10)
    explanation = models.TextField(null=True)

    class Meta:
        db_table = "exercise_question"
        ordering = ("order", "id")


class ExerciseSubmission(models.Model):
    """作答记录"""
    exercise_set = models.ForeignKey(ExerciseSet, related_name='submissions', on_delete=models.CASCADE)
    user = models.ForeignKey(User, related_name='exercise_submissions', on_delete=models.CASCADE)
    create_time = models.DateTimeField(auto_now_add=True)
    update_time = models.DateTimeField(auto_now=True)
    total_score = models.IntegerField(default=0)
    # in_progress / submitted / graded
    status = models.TextField(default='in_progress')

    class Meta:
        db_table = "exercise_submission"
        ordering = ("-create_time",)


class ExerciseAnswer(models.Model):
    """每题作答"""
    submission = models.ForeignKey(ExerciseSubmission, related_name='answers', on_delete=models.CASCADE)
    question = models.ForeignKey(ExerciseQuestion, on_delete=models.CASCADE)
    answer = models.TextField(null=True)
    is_correct = models.BooleanField(null=True)
    score = models.IntegerField(default=0)
    ai_feedback = models.TextField(null=True)
    graded_at = models.DateTimeField(null=True)
    # 填空题每空的判分明细：[{"correct": true, "score": 5}]
    detail = JSONField(default=list)
    # 代码题关联的判题机提交，判题结果由判题结束后回写
    judge_submission = models.ForeignKey('submission.Submission', null=True, on_delete=models.SET_NULL)

    class Meta:
        db_table = "exercise_answer"
        unique_together = (("submission", "question"),)




class PracticeMark(models.Model):
    """Personal notes on public practice problems, independent of judged results."""
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    problem = models.ForeignKey(Problem, on_delete=models.CASCADE)
    favorite = models.BooleanField(default=False)
    mastered = models.BooleanField(default=False)

    class Meta:
        unique_together = (("user", "problem"),)
