"""考前检查、服务端时间校准与按语言保存的个人草稿。"""
import json
import math
from types import SimpleNamespace

from django.db import transaction
from django.utils.timezone import now

from problem.utils import build_fill_blank_submission
from utils.api import validate_serializer
from utils.shortcuts import check_is_id
from .access import SchoolAPIView
from .arrangement import display_choices
from .bank_items import save_answer
from .models import Exam, ExamDraft, ExamParticipation
from .publishing import may_enter, options
from .serializers import CN_TZ, ExamDraftSerializer


def remaining(exam, participation):
    end = participation.deadline if participation else exam.base_deadline
    return max(0, math.ceil((end - now()).total_seconds()))


def writable(participation):
    exam = participation.exam
    return (exam.visible and exam.start_time <= now() < participation.deadline
            and may_enter(exam, participation.user))


class ExamSessionAPI(SchoolAPIView):
    """GET 只读。POST 仅为已入场且仍可作答的学生更新心跳，两者均不创建参与记录。"""
    def get(self, request):
        return self.session(request, request.GET.get("exam_id"))

    def post(self, request):
        return self.session(request, request.data.get("exam_id"), heartbeat=True)

    def session(self, request, eid, heartbeat=False):
        if not check_is_id(eid):
            return self.error("考试不存在")
        exam = Exam.objects.select_related("plan").filter(pk=eid, visible=True).first()
        if not exam:
            return self.error("考试不存在")
        p = exam.participations.filter(user=request.user).first()
        if p:
            p.exam = exam
        submitted = bool(p and exam.candidates.filter(user=request.user, submitted_at__isnull=False).exists())
        if not submitted and not may_enter(exam, request.user):
            return self.error("不在考生名单中")
        settings = options(exam)
        left = remaining(exam, p)
        state = ("submitted" if submitted else "expired" if not left else
                 "waiting" if now() < exam.start_time else "active" if p else "ready")
        if heartbeat and state == "active":
            ExamParticipation.objects.filter(pk=p.pk).update(last_seen=now())
        return self.success({
            "state": state, "title": exam.title, "description": exam.description, "exam_type": exam.exam_type,
            "start": exam.start_time.astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "end": (p.deadline if p else exam.base_deadline).astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "remain_seconds": left, "duration_minutes": exam.duration_minutes,
            "max_submissions": exam.max_submissions, "anti_switch_screen": exam.anti_switch_screen,
            "exit_policy": settings["exit_policy"], "require_fullscreen": settings["require_fullscreen"],
            "disable_ai": settings.get("disable_ai", False), "is_late": exam.exam_type == "homework" and now() >= exam.end_time,
        })


def draft_data(draft):
    return {"language": draft.language, "code": draft.code, "revision": draft.revision,
            "unsubmitted": draft.unsubmitted, "updated_at": draft.updated_at.isoformat()}


def submission_code(content, language, raw):
    if content.get("problem_type") != "fill_blank":
        return raw
    try:
        blanks = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("请按顺序填写代码空位")
    if not isinstance(blanks, list) or any(not isinstance(v, str) or not v.strip() for v in blanks):
        raise ValueError("请填写所有代码空位")
    code, error = build_fill_blank_submission(SimpleNamespace(template=content["template"]), language, blanks)
    if error:
        raise ValueError(error)
    return code


class ExamDraftAPI(SchoolAPIView):
    @transaction.atomic
    @validate_serializer(ExamDraftSerializer)
    def post(self, request):
        data = request.data
        p = ExamParticipation.objects.select_for_update(of=("self",)).select_related("exam", "exam__plan", "user").filter(
            exam_id=data["exam_id"], user=request.user).first()
        if not p or not writable(p):
            return self.error("不在作答时间内，无法同步草稿")
        exam = p.exam
        pid, lang, code = data["problem_id"], data["language"], data["code"]
        if pid < 0:
            item = exam.bank_items.filter(bank_id=-pid, paper_index__in=[0, p.paper_index]).first()
            if not item or lang != "answer":
                return self.error("该题不在你的试卷中")
            try:
                display_choices(p, item)
                return self.success(save_answer(p, item, data))
            except (ValueError, RecursionError):
                return self.error("答案格式不正确，请检查选项或填空数量")
        ep = exam.exam_problems.filter(problem_id=pid, paper_index__in=[0, p.paper_index]).first()
        if not ep:
            return self.error("该题不在你的试卷中")
        content = exam.snapshots.get(problem_id=pid).content if hasattr(exam, "plan") else {}
        languages = content["languages"] if content else ep.problem.languages
        if lang not in languages:
            return self.error("不支持该语言")
        draft = p.drafts.filter(problem_id=pid, language=lang).first()
        if draft and draft.code == code:
            return self.success(draft_data(draft))
        if data["revision"] != (draft.revision if draft else 0):
            return self.success({"conflict": True, "current": draft_data(draft) if draft else None})
        if not draft:
            draft = ExamDraft(participation=p, problem_id=pid, language=lang, revision=0)
        draft.revision += 1
        draft.code = code
        try:
            submitted = submission_code(content, lang, code)
        except ValueError:
            submitted = None  # 编程填空草稿允许只填部分空位。
        draft.unsubmitted = bool(code.strip()) and (submitted is None or not exam.submission_set.filter(
            user_id=request.user.id, problem_id=pid, language=lang, code=submitted).exists())
        draft.save()
        return self.success(draft_data(draft))
