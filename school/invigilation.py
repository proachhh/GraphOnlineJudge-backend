"""监考只统计已同步文字答案和已提交编程题，不读取草稿、代码或判题结果。"""
from collections import Counter, defaultdict
from datetime import timedelta

from django.db import transaction
from django.db.models import Count, Max, Q
from django.utils.timezone import now
from rest_framework import serializers

from .grade_views import GradeAPIView, visible_classes, students_in_classes, visible_students, find_exam
from .grants import local_date, managed_classes
from .models import Exam, ExamAnswer, ExamMonitorLog
from .publishing import exam_members


class Intervention(serializers.Serializer):
    exam_id = serializers.IntegerField(min_value=1)
    user_id = serializers.IntegerField(min_value=1, required=False)
    revision = serializers.IntegerField(min_value=0, required=False)
    audience = serializers.CharField(required=False, max_length=32)
    confirm = serializers.BooleanField(required=False)
    reason = serializers.CharField(max_length=300)
    action = serializers.ChoiceField(choices=("note", "extend", "reopen", "warn", "broadcast", "pause", "resume", "force_submit"))
    minutes = serializers.IntegerField(min_value=1, max_value=180, required=False)


def progress(exam, allowed, class_ids):
    members = exam_members(exam)
    if not hasattr(exam, "plan"):
        members = members.filter(class_field_id__in=class_ids)
    users, groups = {}, defaultdict(set)
    for member in members:
        if member.user_id not in allowed:
            continue
        users[member.user_id] = member
        ids = member.class_ids if hasattr(exam, "plan") else [member.class_field_id]
        groups[member.user_id].update(class_ids.intersection(ids))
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
        elif p.paused_at:
            state = "paused"
        elif p.last_seen and current - p.last_seen <= timedelta(seconds=60):
            state = "online"
        else:
            state = "offline"
        yield {"user_id": uid, "username": m.user.username, "student_id": m.student_id, "real_name": m.real_name,
               "state": state, "paused_at": local_date(p.paused_at) if p else None, "answered": answered[uid], "paper": p.paper_index if p else None,
               "total": totals[0] + totals[p.paper_index] if p else None,
               "class_ids": sorted(groups[uid]), "entered_at": local_date(p.first_enter_time) if p else None,
               "submitted_at": local_date(getattr(m, "submitted_at", None)),
               "last_seen": local_date(p.last_seen) if p else None, "deadline": local_date(end),
               "extended": bool(p and p.extended_until), "revision": p.action_revision if p else None}


def monitor_snapshot(request, exam):
    """实时监考和考后报告共享班级范围、计数及考生去重规则。"""
    scope = visible_classes(request, exam) if exam else None
    classes = list(scope.order_by("name", "id").values("id", "name")) if scope is not None else []
    class_ids = {group["id"] for group in classes}
    allowed = students_in_classes(exam, class_ids)
    if allowed is None:
        return None
    can_expand = ("class_id" in request.GET and managed_classes(request.user)
                  .filter(class_exams__exam=exam).exclude(pk__in=class_ids).exists())
    counts, latest, pending = defaultdict(dict), {}, Counter()
    stats = exam.monitor_logs.filter(user_id__in=allowed).order_by().values(
        "user_id", "event_type").annotate(n=Count("pk"), received=Max("create_time"),
            pending=Count("pk", filter=Q(message__isnull=False, acknowledged_at__isnull=True)))
    for item in stats:
        uid, kind = item["user_id"], item["event_type"]
        counts[uid][kind] = item["n"]
        pending[uid] += item["pending"]
        if kind in ("switch_screen", "fullscreen_exit"):
            latest[uid] = max(item["received"], latest.get(uid, item["received"]))
    rows = list(progress(exam, allowed, class_ids))
    for row in rows:
        events = counts[row["user_id"]]
        row["events"] = events
        row["pending_notices"] = pending[row["user_id"]]
        row["attention_count"] = events.get("switch_screen", 0) + events.get("fullscreen_exit", 0)
        row["last_alert"] = local_date(latest.get(row["user_id"]))
    rows.sort(key=lambda r: (r["student_id"] or "", r["username"]))
    return {"rows": rows, "phase": exam.phase, "updated": local_date(now()),
            "title": exam.title, "classes": classes, "can_expand": can_expand, "deadline": local_date(exam.deadline),
            "can_manage": hasattr(exam, "plan") and exam.visible and exam.exam_type == "exam"}


class LiveAPI(GradeAPIView):
    def get(self, request):
        exam = find_exam(request)
        data = monitor_snapshot(request, exam)
        if data is None:
            return self.error("无权查看监考数据")
        return self.success(data)

    def broadcast(self, request, exam, allowed, data):
        # 请求必须明确指定接收范围，避免漏传 class_id 时从单班意外扩大到全部班级。
        if data.get("audience") != request.GET.get("class_id", "all") or "user_id" in data:
            return self.error("请确认广播范围")
        parts = list(exam.participations.select_for_update().filter(user_id__in=allowed).order_by("pk"))
        submitted = set(exam.candidates.filter(submitted_at__isnull=False).values_list("user_id", flat=True))
        current = now()
        records = []
        for part in parts:
            part.exam = exam
            if part.user_id not in submitted and current < part.deadline:
                records.append(ExamMonitorLog(exam=exam, user_id=part.user_id, event_type="broadcast",
                    message=data["reason"], detail=f"{request.user.username} · {data['reason']}"))
        if not records:
            return self.error("当前范围内没有已入场且仍在作答时段的考生")
        ExamMonitorLog.objects.bulk_create(records)
        return self.success({"sent": len(records)})

    @transaction.atomic
    def post(self, request):
        form = Intervention(data=request.data)
        if not form.is_valid():
            return self.error("请检查操作类型、内容（1 至 300 字）和延时分钟数")
        data = form.validated_data
        uid, action = data.get("user_id"), data["action"]
        exam = Exam.objects.select_for_update().filter(pk=data["exam_id"], visible=True, exam_type="exam").first()
        allowed = visible_students(request, exam) if exam and hasattr(exam, "plan") else None
        if allowed is None or exam.phase != "running":
            return self.error("无权处理或考试未在进行中")
        if action == "broadcast":
            return self.broadcast(request, exam, allowed, data)
        if uid not in allowed:
            return self.error("无权处理该考生")
        p = exam.participations.select_for_update().filter(user_id=uid).first()
        if not p:
            return self.error("仅能处理进行中考试的已入场考生")
        if p.action_revision != data.get("revision"):
            return self.error("其他教师已处理该考生，请刷新后重试")
        candidate = exam.candidates.select_for_update().get(user_id=uid)
        detail = f"{request.user.username} · {data['reason']}"
        current = now()
        if current >= exam.deadline:
            return self.error("考试已截止")
        if action in ("warn", "pause", "resume", "force_submit"):
            if candidate.submitted_at or current >= p.deadline:
                return self.error("该生已交卷或个人作答时间已到")
            if action == "pause":
                if p.paused_at:
                    return self.error("该生已经暂停作答")
                p.paused_at = current
            elif action == "resume":
                if not p.paused_at:
                    return self.error("该生未暂停作答")
                p.paused_at = None
            elif action == "force_submit":
                if not data.get("confirm"):
                    return self.error("请确认强制交卷")
                candidate.submitted_at = current
                candidate.save(update_fields=["submitted_at"])
                p.paused_at = None
        elif action == "extend":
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
        p.save(update_fields=["action_revision", "extended_until", "last_seen", "paused_at"])
        exam.monitor_logs.create(user_id=uid, event_type=action, detail=detail,
                                 message=data["reason"] if action == "warn" else None)
        return self.success({"revision": p.action_revision, "deadline": local_date(p.deadline)})
