"""按考生复核监考记录。复核是追加的教师记录，不参与评分或纪律判定。"""
import csv

from django.db import transaction
from django.db.models import Count, Max, Sum
from django.http import HttpResponse
from django.utils.timezone import now
from rest_framework import serializers

from .grade_views import GradeAPIView, find_exam, visible_students
from .grants import local_date
from .invigilation import monitor_snapshot
from .models import Exam

REVIEWS = {"review_clear": "已核实无异常", "review_follow": "需跟进", "review_done": "已处理"}
STATES = {"pending": "待复核", "none": "无待核事项", **REVIEWS}
EVENTS = {
    "switch_screen": "切屏", "screen_return": "返回页面", "fullscreen_exit": "退出全屏",
    "fullscreen_return": "恢复全屏", "connection_lost": "连接中断", "connection_restored": "连接恢复",
    "extend": "个人延时", "reopen": "恢复已交答卷", "note": "处理备注", "pause": "暂停作答",
    "resume": "恢复作答", "force_submit": "强制交卷", "warn": "个人警告", "broadcast": "考场广播",
    **REVIEWS,
}
DURATIONS = ("screen_return", "fullscreen_return", "connection_restored")


class ReviewInput(serializers.Serializer):
    exam_id = serializers.IntegerField(min_value=1)
    user_id = serializers.IntegerField(min_value=1)
    previous = serializers.CharField(max_length=128, allow_blank=True)
    result = serializers.ChoiceField(choices=list(REVIEWS))
    reason = serializers.CharField(max_length=500)


def latest_reviews(logs):
    return logs.filter(event_type__in=REVIEWS).order_by("-create_time", "-id")


def enrich(data, logs):
    rows = {row["user_id"]: row for row in data["rows"]}
    for row in rows.values():
        flags = row["attention_count"] or any(row["events"].get(k) for k in ("warn", "pause", "force_submit"))
        row.update(review_state="pending" if flags else "none", review=None, durations={})
    # 返回时才知道时长。缺少返回事件不补零，不把切屏与退出全屏时长相加。
    spans = logs.filter(event_type__in=DURATIONS, duration__isnull=False).order_by().values(
        "user_id", "event_type").annotate(total=Sum("duration"), longest=Max("duration"), count=Count("pk"))
    for span in spans:
        uid, kind = span.pop("user_id"), span.pop("event_type")
        rows[uid]["durations"][kind] = span
    for entry in latest_reviews(logs):
        row = rows[entry.user_id]
        if row["review"] is None:
            row["review_state"] = entry.event_type
            row["review"] = {"id": entry.pk, "detail": entry.detail, "time": local_date(entry.create_time)}
    data["can_review"] = data["can_manage"] and data["phase"] in ("grading", "ended", "scored")


def csv_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def export_csv(exam, data, logs, kind):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="exam_{exam.pk}_monitor_{kind}.csv"'
    response.write("\ufeff")
    writer = csv.writer(response)
    classes = {c["id"]: c["name"] for c in data["classes"]}
    identities = {r["user_id"]: [exam.title, " / ".join(classes[c] for c in r["class_ids"]),
                                r["student_id"], r["real_name"], r["username"]] for r in data["rows"]}
    header = ["考试", "班级", "学号", "姓名", "用户名"]
    if kind == "events":
        writer.writerow(header + ["事件", "发生时间（客户端）", "接收时间", "时长（秒）", "确认时间", "详情"])
        for e in logs.order_by("create_time", "id").iterator():
            writer.writerow(map(csv_cell, identities[e.user_id] + [
                EVENTS.get(e.event_type, e.event_type), local_date(e.occurred_at), local_date(e.create_time),
                e.duration, local_date(e.acknowledged_at), e.detail]))
    else:
        writer.writerow(header + ["入场时间", "个人截止", "交卷时间", "已答", "题数", "切屏次数", "退出全屏次数",
            "断连次数", "切屏累计秒数", "离开全屏累计秒数", "断连累计秒数", "警告次数", "暂停次数", "强制交卷次数",
            "通知待确认", "复核状态", "复核时间", "复核人及说明"])
        for row in data["rows"]:
            events, review = row["events"], row["review"] or {}
            writer.writerow(map(csv_cell, identities[row["user_id"]] + [
                row["entered_at"], row["deadline"], row["submitted_at"], row["answered"], row["total"],
                events.get("switch_screen", 0), events.get("fullscreen_exit", 0), events.get("connection_lost", 0),
                *(row["durations"].get(k, {}).get("total") for k in DURATIONS),
                events.get("warn", 0), events.get("pause", 0), events.get("force_submit", 0), row["pending_notices"],
                STATES[row["review_state"]], review.get("time"), review.get("detail")]))
    return response


class MonitorReportAPI(GradeAPIView):
    def get(self, request):
        exam = find_exam(request)
        data = monitor_snapshot(request, exam) if exam and exam.exam_type == "exam" else None
        if data is None:
            return self.error("无权查看该场考试的监考报告")
        logs = exam.monitor_logs.filter(user_id__in=[r["user_id"] for r in data["rows"]])
        enrich(data, logs)
        kind = request.GET.get("export")
        if kind in ("summary", "events"):
            return export_csv(exam, data, logs, kind)
        return self.success(data)

    @transaction.atomic
    def post(self, request):
        form = ReviewInput(data=request.data)
        if not form.is_valid():
            return self.error("请选择复核结果并填写 1 至 500 字的说明")
        data = form.validated_data
        exam = Exam.objects.select_for_update().filter(pk=data["exam_id"], visible=True, exam_type="exam").first()
        uid = data["user_id"]
        if not exam or not hasattr(exam, "plan") or uid not in (visible_students(request, exam) or set()):
            return self.error("无权复核该考生")
        if now() < exam.deadline or exam.plan.archived_at:
            return self.error("仅可在全场截止后、归档前复核")
        if not exam.participations.filter(user_id=uid).exists():
            return self.error("该考生没有入场记录")
        last = latest_reviews(exam.monitor_logs.filter(user_id=uid)).first()
        if data["previous"] != (last.pk if last else ""):
            return self.error("已有更新的复核记录，请刷新后再处理")
        record = exam.monitor_logs.create(user_id=uid, event_type=data["result"],
                                          detail=f"{request.user.username} · {data['reason']}")
        return self.success({"id": record.pk})
