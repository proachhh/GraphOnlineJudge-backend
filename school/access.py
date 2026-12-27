from django.conf import settings

from utils.api import APIView


def school_enabled(user):
    """导航、教师工作台与所有班级/考试接口共用同一开放范围。"""
    return bool(user.is_authenticated and not user.is_disabled and (
        settings.SCHOOL_ENABLED or str(user.pk) in settings.SCHOOL_PILOT_USERS
    ))


class SchoolAPIView(APIView):
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.error("请先登录", "login-required")
        if not school_enabled(request.user):
            return self.error("班级与考试暂未开放", "permission-denied")
        return super().dispatch(request, *args, **kwargs)


def ai_restricted(user):
    """仅从本人入场起限制站内 AI，到交卷或个人/全场截止自动解除。"""
    from django.db.models import Q
    from django.utils.timezone import now
    from .models import ExamParticipation

    current = now()
    active = ExamParticipation.objects.filter(
        user=user, exam__visible=True, exam__start_time__lte=current, exam__candidates__user=user,
        exam__candidates__submitted_at=None, exam__plan__payload__disable_ai=True
    ).filter(Q(exam__end_time__gt=current) | Q(exam__late_deadline__gt=current) | Q(extended_until__gt=current))
    for p in active.select_related("exam"):
        if current < p.deadline:
            return True
    return False


class ExamAIMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from django.http import JsonResponse
        if (request.path.startswith(("/api/spark/", "/api/agent/")) and
                school_enabled(request.user) and ai_restricted(request.user)):
            return JsonResponse({"error": "permission-denied", "data": "当前考试期间禁止使用站内 AI"}, status=403)
        return self.get_response(request)
