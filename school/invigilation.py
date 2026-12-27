"""监考只统计已同步文字答案和已提交编程题，不读取草稿、代码或判题结果。"""
from collections import Counter, defaultdict
from datetime import timedelta

from django.db import transaction
from django.db.models import Count
from django.utils.timezone import now
from rest_framework import serializers

from .grade_views import GradeAPIView, visible_students, find_exam
from .grants import local_date
from .models import Exam, ExamAnswer
from .publishing import exam_members


class Intervention(serializers.Serializer):
    exam_id = serializers.IntegerField(min_value=1)
    user_id = serializers.IntegerField(min_value=1)
    revision = serializers.IntegerField(min_value=0)
    reason = serializers.CharField(max_length=300)
    action = serializers.ChoiceField(choices=("note", "extend", "reopen"))
    minutes = serializers.IntegerField(min_value=1, max_value=180, required=False)


def progress(exam, allowed):
    users = {m.user_id: m for m in exam_members(exam) if m.user_id in allowed}
    parts = {p.user_id: p for p in exam.participations.filter(user_id__in=allowed)}
    totals = Counter(exam.exam_problems.values_list("paper_index", flat=True))
    totals.update(exam.bank_items.values_list("paper_index", flat=True))
    answered = Counter(dict(exam.submission_set.filter(user_id__in=allowed).order_by().values(
        "user_id").annotate(n=Count("problem_id", distinct=True)).values_list("user_id", "n")))
    written = ExamAnswer.objects.filter(item__exam=exam, participation__user_id__in=allowed, answered=True)
    answered.update(dict(written.values("participation__user_id").annotate(n=Count("pk")).values_list(
        "participation__user_id", "n")))
    current = now()
    for uid, m in users.items():
        p = parts.get(uid)
        if p:
            p.exam = exam
        end = p.deadline if p else exam.base_deadline
        if getattr(m, "submitted_at", None):
            state = "submitted"
        elif current >= end:
            state = "closed" if p else "absent"
        elif not p:
            state = "waiting"
        elif p.last_seen and current - p.last_seen <= timedelta(seconds=60):
            state = "online"
        else:
            state = "offline"
        yield {"user_id": uid, "username": m.user.username, "student_id": m.student_id, "real_name": m.real_name,
               "state": state, "answered": answered[uid], "paper": p.paper_index if p else None,
               "total": totals[0] + totals[p.paper_index] if p else None,
               "last_seen": local_date(p.last_seen) if p else None, "deadline": local_date(end),
               "extended": bool(p and p.extended_until), "revision": p.action_revision if p else None}


class LiveAPI(GradeAPIView):
    def get(self, request):
        exam = find_exam(request)
        allowed = visible_students(request, exam) if exam else None
        if allowed is None:
            return self.error("无权查看监考数据")
        counts = defaultdict(dict)
        for uid, kind, n in exam.monitor_logs.filter(user_id__in=allowed).order_by().values(
                "user_id", "event_type").annotate(n=Count("pk")).values_list("user_id", "event_type", "n"):
            counts[uid][kind] = n
        rows = list(progress(exam, allowed))
        for row in rows:
            row["events"] = counts[row["user_id"]]
        rows.sort(key=lambda r: (r["student_id"] or "", r["username"]))
        return self.success({"rows": rows, "phase": exam.phase, "updated": local_date(now()),
                             "can_manage": hasattr(exam, "plan") and exam.visible and exam.exam_type == "exam"})

    @transaction.atomic
    def post(self, request):
        form = Intervention(data=request.data)
        if not form.is_valid():
            return self.error("请填写处理原因，延时须为 1 到 180 分钟")
        data = form.validated_data
        uid, action = data["user_id"], data["action"]
        exam = Exam.objects.select_for_update().filter(pk=data["exam_id"], visible=True, exam_type="exam").first()
        if not exam or uid not in (visible_students(request, exam) or set()) or not hasattr(exam, "plan"):
            return self.error("无权处理该考生")
        p = exam.participations.select_for_update().filter(user_id=uid).first()
        if not p or exam.phase != "running":
            return self.error("仅能处理进行中考试的已入场考生")
        if p.action_revision != data["revision"]:
            return self.error("其他教师已处理该考生，请刷新后重试")
        candidate = exam.candidates.select_for_update().get(user_id=uid)
        detail = f"{request.user.username} · {data['reason']}"
        current = now()
        if current >= exam.deadline:
            return self.error("考试已截止")
        if action == "extend":
            if candidate.submitted_at or not data.get("minutes"):
                return self.error("请选择未交卷考生并填写延时分钟数")
            before = p.deadline
            p.extended_until = max(current, before) + timedelta(minutes=data["minutes"])
            if p.extended_until > exam.deadline:
                exam.extended_until = p.extended_until
                exam.save(update_fields=["extended_until"])
            detail += f" · 延时 {data['minutes']} 分钟 · {local_date(before)} → {local_date(p.deadline)}"
        elif action == "reopen":
            if not candidate.submitted_at or current >= p.deadline:
                return self.error("仅能恢复个人截止前误交的答卷")
            candidate.submitted_at = None
            candidate.save(update_fields=["submitted_at"])
            p.last_seen = None
        p.action_revision += 1
        p.save(update_fields=["action_revision", "extended_until", "last_seen"])
        exam.monitor_logs.create(user_id=uid, event_type=action, detail=detail)
        return self.success({"revision": p.action_revision, "deadline": local_date(p.deadline)})
