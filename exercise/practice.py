from datetime import timedelta

from django.db.models import Max, Q
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie

from problem.models import Problem
from submission.models import JudgeStatus, Submission

from .models import PracticeMark
from .views import _parse_json_body, login_required


def public_problems():
    return Problem.objects.filter(visible=True, contest_id=None)


@never_cache
@ensure_csrf_cookie
def practice(request):
    """Small index for on-device filtering. Never load statements, code or private tasks."""
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)
    user = request.user
    records, marks = {}, {}
    uid = None
    if user.is_authenticated and not user.is_disabled:
        uid = user.pk
        real_errors = [JudgeStatus.COMPILE_ERROR, JudgeStatus.WRONG_ANSWER, JudgeStatus.CPU_TIME_LIMIT_EXCEEDED,
                       JudgeStatus.REAL_TIME_LIMIT_EXCEEDED, JudgeStatus.MEMORY_LIMIT_EXCEEDED,
                       JudgeStatus.RUNTIME_ERROR, JudgeStatus.PARTIALLY_ACCEPTED]
        rows = Submission.objects.filter(user_id=uid, exam=None, contest=None).order_by().values('problem_id').annotate(
            latest=Max('create_time'), passed=Max('create_time', filter=Q(result=JudgeStatus.ACCEPTED)),
            failed=Max('create_time', filter=Q(result__in=real_errors)))
        records = {row['problem_id']: row for row in rows}
        marks = {m.problem_id: m for m in PracticeMark.objects.filter(user_id=uid)}
    items = []
    qs = public_problems().only('id', '_id', 'title', 'difficulty').prefetch_related('tags').order_by('id')
    for problem in qs:
        row, mark = records.get(problem.pk, {}), marks.get(problem.pk)
        items.append({
            'id': problem.id, '_id': problem._id, 'title': problem.title, 'difficulty': problem.difficulty,
            'tags': [tag.name for tag in problem.tags.all()],
            'my_status': 0 if row.get('passed') else -1 if row.get('failed') else None,
            'wrong': bool(row.get('failed')), 'recent': row.get('latest'),
            'favorite': bool(mark and mark.favorite), 'mastered': bool(mark and mark.mastered)
        })
    today = (timezone.now() + timedelta(hours=8)).date()
    daily = items[today.toordinal() % len(items)]['id'] if items else None
    return JsonResponse({'data': {'owner': uid, 'items': items, 'daily': daily, 'date': today}})


@login_required
def mark(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    body, err = _parse_json_body(request)
    if err:
        return err
    if (not isinstance(body, dict) or type(body.get('problem_id')) is not int or
            body.get('field') not in ('favorite', 'mastered') or type(body.get('value')) is not bool):
        return JsonResponse({'error': '无效的练习标记'}, status=400)
    if not public_problems().filter(id=body['problem_id']).exists():
        return JsonResponse({'error': '题目不存在'}, status=404)
    item, _ = PracticeMark.objects.update_or_create(
        user=request.user, problem_id=body['problem_id'], defaults={body['field']: body['value']})
    return JsonResponse({'data': {'favorite': item.favorite, 'mastered': item.mastered}})
