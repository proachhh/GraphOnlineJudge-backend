"""题集代码题与判题机的对接：创建判题提交、判题结束后回写结果。"""
from django.db.models import Q
from django.utils import timezone

from judge.tasks import judge_task
from problem.models import ProblemRuleType, ProblemType
from problem.utils import build_fill_blank_submission
from submission.models import JudgeStatus, Submission

from .models import ExerciseAnswer


def prepare_code_answer(question, item):
    """校验题集代码题的作答，返回 (language, code, 错误信息)。

    编程填空题只接收空位内容，由服务端拼出完整代码。
    """
    problem = question.problem
    answer = item.get('answer')
    if problem.problem_type == ProblemType.FILL_BLANK:
        language = problem.languages[0]
        code, error = build_fill_blank_submission(problem, language, answer)
        return language, code, error
    language = item.get('language') or problem.languages[0]
    if language not in problem.languages:
        return None, None, f'题目 {problem._id} 不支持语言 {language}'
    code = answer if isinstance(answer, str) else ''
    if not code.strip():
        return None, None, f'题目 {problem._id} 的代码不能为空'
    return language, code, None


def create_judge_submission(user, ip, question, language, code, exercise_answer):
    """为题集代码题的作答创建判题提交并交给判题机。"""
    submission = Submission.objects.create(
        user_id=user.id, username=user.username, language=language, code=code,
        problem=question.problem, ip=ip
    )
    exercise_answer.judge_submission = submission
    exercise_answer.save(update_fields=['judge_submission'])
    judge_task.send(submission.id, question.problem_id)


def has_pending_items(exercise_submission):
    """题集提交是否还有未完成的批改（等待判题机或等待 AI 批改）。"""
    return exercise_submission.answers.filter(
        Q(judge_submission__isnull=False, is_correct__isnull=True) |
        Q(judge_submission__isnull=True, question__question_type__in=['code', 'short_answer'],
          ai_feedback__isnull=True)
    ).exists()


def refresh_submission_status(exercise_submission):
    """重新汇总题集提交的总分与状态。"""
    exercise_submission.total_score = sum(a.score or 0 for a in exercise_submission.answers.all())
    exercise_submission.status = 'submitted' if has_pending_items(exercise_submission) else 'graded'
    exercise_submission.save()


def sync_exercise_answers(submission_id):
    """判题结束后调用：把判题结果回写到题集中对应的作答。"""
    submission = Submission.objects.filter(id=submission_id).first()
    if submission is None:
        return
    answers = ExerciseAnswer.objects.filter(judge_submission_id=submission_id).select_related(
        'question', 'question__problem', 'submission'
    )
    for answer in answers:
        problem = answer.question.problem
        accepted = submission.result == JudgeStatus.ACCEPTED
        if accepted:
            score = answer.question.score
        elif problem.rule_type == ProblemRuleType.OI and problem.total_score:
            # OI 规则的题目按通过的测试点比例给分
            passed = submission.statistic_info.get('score') or 0
            score = int(answer.question.score * passed / problem.total_score + 0.5)
        else:
            score = 0
        answer.is_correct = accepted
        answer.score = score
        answer.detail = {
            'judge_result': submission.result,
            'time_cost': submission.statistic_info.get('time_cost'),
            'memory_cost': submission.statistic_info.get('memory_cost'),
            'err_info': submission.statistic_info.get('err_info'),
        }
        answer.graded_at = timezone.now()
        answer.save()
        refresh_submission_status(answer.submission)
