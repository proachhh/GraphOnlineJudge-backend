import ipaddress
import random
from django.db import transaction
from django.db.models import Q, Count, F
from django.utils.timezone import now

from account.decorators import login_required
from account.models import User, UserProfile
from problem.serializers import ProblemSerializer
from submission.models import Submission
from judge.tasks import judge_task
from utils.api import validate_serializer
from utils.shortcuts import check_is_id
from .access import SchoolAPIView
from .grading import ExamResults
from .grade_views import GradeAPIView, visible_students, _can_edit_exam
from .workspace import draft_data, remaining, writable, submission_code
from .bank_items import answer_data
from .arrangement import display_choices, ordered_items
from .grants import can_manage as _is_class_manager, is_owner, managed_classes
from .publishing import (PlanError, draft_rows, legacy_create, may_enter, options,
                         question_map, get_classes, load_questions)

from .models import (Class, ClassMember, Exam, ExamClass, ExamProblem,
                     ExamParticipation, ExamReceipt, ExamMonitorLog, make_invite_code)
from .serializers import (CreateClassSerializer, EditClassSerializer, JoinClassSerializer,
                          MemberActionSerializer, EditExamSerializer,
                          ExamSubmitSerializer, MonitorReportSerializer)

import pytz

CN_TZ = pytz.timezone("Asia/Shanghai")


def _is_teacher(user):
    return user.is_authenticated and user.is_teacher_or_admin()


def _get_class(id, *, lock=False, include_archived=False):
    if not check_is_id(id):
        return None
    classes = Class.objects.all()
    if lock:
        classes = classes.select_for_update()
    if not include_archived:
        classes = classes.filter(status="active")
    return classes.filter(pk=id).first()


def _is_class_assistant(user, cls):
    """创建者、管理员及正式助教可查看名单、审核申请。"""
    if _is_class_manager(user, cls):
        return True
    return not _is_teacher(user) and ClassMember.objects.filter(class_field=cls, user=user,
                                      role="assistant", status="active").exclude(user_id=cls.created_by_id).exists()


def _class_summary(cls, user, membership=None, *, manager=False):
    status = "active" if manager else membership.status
    role = "teacher" if manager else membership.role
    data = {"id": cls.id, "name": cls.name, "semester": cls.semester,
            "teacher": cls.created_by.username, "create_time": _fmt_dt(cls.create_time),
            "status": cls.status, "membership_status": status, "role": role,
            "is_manager": manager, "is_owner": is_owner(user, cls), "can_review": manager or (role == "assistant" and status == "active")}
    if manager:
        # is_owner historically expresses edit rights, including administrator overrides.
        data["management"] = ("created" if cls.created_by_id == user.pk else
                              "admin" if user.is_admin_role() else "authorized")
    if status == "active":
        data.update(description=cls.description, join_method=cls.join_method,
                    member_count=cls.member_count, assistant_count=cls.assistant_count)
        if data["can_review"]:
            data["pending_count"] = cls.pending_count
        if manager and cls.status == "active":
            data["invite_code"] = cls.invite_code
    return data


def _classes_with_counts():
    # 旧版把创建人也写成了助教。保留旧记录，统计时统一排除。
    others = ~Q(members__user_id=F("created_by_id"))
    active = others & Q(members__status="active")
    return Class.objects.select_related("created_by").annotate(
        member_count=Count("members", filter=active & Q(members__role="student")),
        assistant_count=Count("members", filter=active & Q(members__role="assistant")),
        pending_count=Count("members", filter=others & Q(members__status="pending")),
    )


def _exam_problem_queryset(exam, paper_index):
    """学生在自己套卷中能看到的题目（公共卷 + 自己卷）"""
    if exam.paper_count > 1:
        return exam.exam_problems.filter(Q(paper_index=0) | Q(paper_index=paper_index))
    return exam.exam_problems.all()


def _fmt_dt(dt):
    """datetime 转字符串（APIView 的 success() 用原生 json.dumps，datetime 不可序列化）。
    存储为 UTC 的 aware datetime 统一转成北京时间显示，与教师输入一致。"""
    if not dt:
        return None
    if getattr(dt, "tzinfo", None) is not None:
        dt = dt.astimezone(CN_TZ)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


# ==================== 班级 ====================

class ClassAPI(SchoolAPIView):
    @login_required
    def get(self, request):
        user = request.user
        scope = request.GET.get("scope", "mine")
        if scope not in ("mine", "all") or (scope == "all" and not user.is_admin_role()):
            return self.error("仅管理员可以查看全校班级")
        if _is_teacher(user):
            allowed = managed_classes(user)
            if user.is_admin_role() and scope == "mine":
                allowed = allowed.filter(created_by=user)
            classes = _classes_with_counts().filter(pk__in=allowed.values("pk"))
            return self.success([_class_summary(c, user, manager=True) for c in classes.order_by("-create_time")])
        memberships = {m.class_field_id: m for m in ClassMember.objects.filter(user=user).exclude(
            class_field__created_by=user)}
        classes = _classes_with_counts().filter(pk__in=memberships).order_by("-create_time")
        return self.success([_class_summary(c, user, memberships[c.id]) for c in classes
                             if c.status == "active" or memberships[c.id].status == "active"])

    @validate_serializer(CreateClassSerializer)
    @login_required
    def post(self, request):
        if not _is_teacher(request.user):
            return self.error("只有教师可以创建班级")
        data = request.data
        cls = Class.objects.create(name=data["name"], description=data.get("description") or "",
                                    semester=data.get("semester") or "",
                                    join_method=data.get("join_method", "code"),
                                    created_by=request.user)
        # 创建人由 created_by 标识，无需再写入一条助教记录。
        return self.success({"id": cls.id, "invite_code": cls.invite_code})


class ClassDetailAPI(SchoolAPIView):
    @login_required
    def get(self, request):
        cid = request.GET.get("id")
        cls = _classes_with_counts().filter(pk=cid).first() if check_is_id(cid) else None
        if not cls:
            return self.error("班级不存在")
        membership = ClassMember.objects.filter(class_field=cls, user=request.user, status="active").exclude(
            user_id=cls.created_by_id).first()
        manager = _is_class_manager(request.user, cls)
        if not manager and (_is_teacher(request.user) or not membership):
            return self.error("你没有访问该班级的权限")
        return self.success(_class_summary(cls, request.user, membership, manager=manager))

    @validate_serializer(EditClassSerializer)
    @login_required
    @transaction.atomic
    def put(self, request):
        cls = _get_class(request.data["id"], lock=True, include_archived=True)
        if not cls:
            return self.error("班级不存在")
        if not is_owner(request.user, cls):
            return self.error("仅创建者或管理员可更改班级设置")
        data = request.data
        if data.get("restore"):
            if cls.status != "archived":
                return self.error("该班级未归档")
            cls.status = "active"
            cls.save(update_fields=["status"])
            return self.success()
        if cls.status != "active":
            return self.error("请先恢复已归档的班级")
        for field in ("name", "description", "semester", "join_method"):
            if field in data:
                setattr(cls, field, data[field])
        if data.get("reset_invite_code"):
            cls.invite_code = make_invite_code()
        cls.save()
        return self.success({"invite_code": cls.invite_code})

    @login_required
    @transaction.atomic
    def delete(self, request):
        cls = _get_class(request.GET.get("id"), lock=True)
        if not cls:
            return self.error("班级不存在")
        if not is_owner(request.user, cls):
            return self.error("无权归档该班级")
        if cls.class_exams.filter(exam__visible=True).filter(
            Q(exam__end_time__gte=now()) | Q(exam__extended_until__gte=now()) | Q(exam__exam_type="homework", exam__late_deadline__gte=now())
        ).exists():
            return self.error("仍有未结束的考试或作业，暂时不能归档")
        cls.status = "archived"
        cls.save()
        return self.success()


class ClassMemberAPI(SchoolAPIView):
    @login_required
    def get(self, request):
        cls = _get_class(request.GET.get("class_id"), include_archived=True)
        if not cls:
            return self.error("班级不存在")
        if not _is_class_assistant(request.user, cls):
            return self.error("无权查看成员列表")
        status = request.GET.get("status") or "active"
        if status not in ("active", "pending", "rejected", "removed"):
            return self.error("成员状态无效")
        members = ClassMember.objects.filter(class_field=cls, status=status).exclude(
            user_id=cls.created_by_id).select_related("user").order_by("-join_time", "-id")
        data = []
        for m in members:
            data.append({"id": m.id, "user_id": m.user_id, "username": m.user.username,
                         "role": m.role, "status": m.status, "student_id": m.student_id,
                         "real_name": m.real_name, "join_time": _fmt_dt(m.join_time)})
        return self.success(data)

    @validate_serializer(JoinClassSerializer)
    @login_required
    @transaction.atomic
    def post(self, request):
        data = request.data
        if _is_teacher(request.user):
            return self.error("教师请通过班级管理申请获取权限")
        code = data.get("invite_code")
        if code:
            cls = Class.objects.select_for_update().filter(invite_code=code, status="active").first()
        else:
            cls = _get_class(data.get("class_id"), lock=True)
        if not cls or (not code and cls.join_method == "code"):
            return self.error("邀请码无效或班级已归档")
        if cls.created_by_id == request.user.id or _is_class_manager(request.user, cls):
            return self.error("无需加入自己管理的班级")
        member = ClassMember.objects.filter(class_field=cls, user=request.user).first()
        if member and member.status in ("active", "pending"):
            return self.error("已加入该班级" if member.status == "active" else "申请已提交，请等待审核")
        # 复用唯一的成员记录。被移出后即使使用直接入班码，也须重新审核。
        review = cls.join_method == "approval" or member is not None
        if member is None:
            member = ClassMember(class_field=cls, user=request.user)
        profile = getattr(request.user, "userprofile", None)
        for field in ("student_id", "real_name"):
            setattr(member, field, data.get(field) or getattr(profile, field, None))
        member.status = "pending" if review else "active"
        member.role = "student"
        member.join_time = now()
        member.save()
        return self.success({"id": member.id, "status": member.status})

    @validate_serializer(MemberActionSerializer)
    @login_required
    @transaction.atomic
    def put(self, request):
        """助教可审批，只有教师和管理员可以修改成员资料、角色及移除成员。"""
        data = request.data
        cls = _get_class(data["class_id"], lock=True)
        if not cls:
            return self.error("班级不存在")
        if not _is_class_assistant(request.user, cls):
            return self.error("无权管理成员")
        member = ClassMember.objects.filter(id=data["member_id"], class_field=cls).first()
        if not member:
            return self.error("成员不存在")
        if member.user_id == cls.created_by_id:
            return self.error("不可修改班级创建者")
        action = data["action"]
        if (action in ("set_assistant", "set_student") or (member.role == "assistant" and action == "remove")) and not is_owner(request.user, cls):
            return self.error("仅创建者或管理员可调整助教身份")
        if action in ("approve", "reject"):
            if member.status != "pending":
                return self.error("该申请已处理，请刷新列表")
            member.role = "student"
        elif not _is_class_manager(request.user, cls):
            return self.error("只有教师可以修改成员资料、角色或移除成员")
        elif member.status != "active":
            return self.error("只能管理正式成员")
        if action == "approve":
            member.status = "active"
        elif action == "reject":
            member.status = "rejected"
        elif action == "remove":
            member.status = "removed"
            member.role = "student"
        elif action == "set_assistant":
            member.role = "assistant"
        elif action == "set_student":
            member.role = "student"
        elif action == "update_info":
            if "student_id" in data:
                member.student_id = data["student_id"]
            if "real_name" in data:
                member.real_name = data["real_name"]
        member.save()
        return self.success()

    @login_required
    @transaction.atomic
    def delete(self, request):
        """学生退出班级（助教/创建者不可退）"""
        cls = _get_class(request.GET.get("class_id"), lock=True)
        if not cls:
            return self.error("班级不存在")
        member = ClassMember.objects.filter(class_field=cls, user=request.user).first()
        if not member or member.status not in ("active", "pending"):
            return self.error("你不在该班级中")
        expected = request.GET.get("expected_status")
        if expected and member.status != expected:
            return self.error("入班状态已变化，请刷新后重试")
        if member.user_id == cls.created_by_id:
            return self.error("班级创建者不能退出")
        if member.role == "assistant":
            return self.error("助教退出请联系教师移除")
        if member.status == "pending" and cls.join_method == "code":
            # 直接入班模式的申请来自移出后重新申请的学生。
            member.status = "removed"
            member.save(update_fields=["status"])
        else:
            member.delete()
        return self.success()


class ClassDashboardAPI(SchoolAPIView):
    @login_required
    def get(self, request):
        cls = _get_class(request.GET.get("class_id"))
        if not cls:
            return self.error("班级不存在")
        if not _is_class_manager(request.user, cls):
            return self.error("无权查看班级看板")
        members = ClassMember.objects.filter(class_field=cls, status="active", role="student").exclude(
            user_id=cls.created_by_id).select_related("user__userprofile")
        member_stats = []
        for m in members:
            try:
                profile = m.user.userprofile
                member_stats.append({
                    "member_id": m.id, "username": m.user.username,
                    "student_id": m.student_id, "real_name": m.real_name,
                    "accepted_number": profile.accepted_number,
                    "submission_number": profile.submission_number,
                    "total_score": profile.total_score})
            except UserProfile.DoesNotExist:
                continue
        member_stats.sort(key=lambda x: -(x["accepted_number"] or 0))
        # 班级考试
        exams = Exam.objects.filter(exam_classes__class_field=cls).order_by("-start_time")
        exam_data = []
        for e in exams:
            scores = []
            cohort = members
            if hasattr(e, "plan"):
                cohort = [m for m in e.candidates.all() if cls.pk in m.class_ids]
            part_count = e.participations.filter(user_id__in=[m.user_id for m in cohort]).count()
            if now() >= e.deadline:
                results = ExamResults(e)
                for m in cohort:
                    s = results.score(m.user_id)
                    if s["has_participation"] and not s["pending"]:
                        scores.append(s["total_score"])
            avg = round(sum(scores) / len(scores), 1) if scores else None
            exam_data.append({"id": e.id, "title": e.title, "exam_type": e.exam_type,
                              "start_time": _fmt_dt(e.start_time), "end_time": _fmt_dt(e.end_time),
                              "status": e.status, "participant_count": part_count,
                              "avg_score": avg})
        data = {
            "member_count": members.count(),
            "exam_count": exams.count(),
            "avg_accepted": round(sum(x["accepted_number"] or 0 for x in member_stats) / len(member_stats), 1) if member_stats else 0,
            "avg_submission": round(sum(x["submission_number"] or 0 for x in member_stats) / len(member_stats), 1) if member_stats else 0,
            "members": member_stats,
            "exams": exam_data,
        }
        return self.success(data)


# ==================== 考试 ====================

class ExamAPI(SchoolAPIView):
    @login_required
    def get(self, request):
        cid = request.GET.get("class_id")
        cls = _get_class(cid) if cid is not None else None
        if cid is not None and not cls:
            return self.error("班级不存在或已归档")
        manager = _is_class_manager(request.user, cls) if cls else _is_teacher(request.user)
        if _is_teacher(request.user) and not manager:
            return self.error("无权查看该班级的考试")
        if manager:
            classes = managed_classes(request.user).filter(status="active")
            if not cls and request.user.is_admin_role() and request.GET.get("scope") != "all":
                classes = classes.filter(created_by=request.user)
            all_ids = set(classes.values_list("pk", flat=True))
            if cls:
                classes = classes.filter(pk=cls.pk)
            scope = {cls.pk} if cls else all_ids
            students = ClassMember.objects.filter(class_field__in=classes, role="student", status="active")
            exams = Exam.objects.filter(exam_classes__class_field__in=classes).annotate(
                participant_count=Count("participations", distinct=True, filter=Q(
                    participations__user_id__in=students.values("user_id")))
            ).order_by("-start_time")
            data = list(draft_rows(request.user, classes))
            for e in exams.select_related("plan"):
                plan = getattr(e, "plan", None)
                exam_ids = set(e.exam_classes.values_list("class_field_id", flat=True))
                editable = exam_ids.issubset(all_ids) and (request.user.is_admin_role() or e.created_by_id == request.user.pk)
                count = e.participant_count
                size = None
                if plan:
                    ids = [c.user_id for c in e.candidates.all() if scope.intersection(c.class_ids)]
                    count = e.participations.filter(user_id__in=ids).count()
                    size = len(ids)
                data.append({"id": e.id, "title": e.title, "exam_type": e.exam_type,
                             "plan_id": plan.pk if plan and editable else None, "phase": e.phase, "score_state": e.score_state,
                             "can_delete": editable and not plan,
                             "candidate_count": size, "late_deadline": _fmt_dt(e.late_deadline),
                             "rule_type": e.rule_type, "start_time": _fmt_dt(e.start_time),
                             "end_time": _fmt_dt(e.end_time), "status": e.status, "visible": e.visible,
                             "problem_count": len(plan.payload["problems"]) if plan else e.exam_problems.count(), "participant_count": count,
                             "class_ids": sorted(exam_ids & all_ids)})
            return self.success(data)
        else:
            # 学生：所在班级的考试
            class_ids = ClassMember.objects.filter(user=request.user, status="active",
                                                   class_field__status="active")
            if cls:
                class_ids = class_ids.filter(class_field=cls)
                if not class_ids.exists():
                    return self.error("无权查看该班级的考试")
            class_ids = class_ids.values_list("class_field_id", flat=True)
            exams = Exam.objects.filter(exam_classes__class_field_id__in=class_ids, visible=True).distinct().order_by("-start_time")
            data = []
            for e in exams.select_related("plan"):
                finished = False
                if hasattr(e, "plan"):
                    candidate = e.candidates.filter(user=request.user).first()
                    if not candidate or (cls and cls.pk not in candidate.class_ids):
                        continue
                    finished = bool(candidate.submitted_at)
                p = ExamParticipation.objects.filter(exam=e, user=request.user).first()
                if p:
                    p.exam = e
                if p and now() >= p.deadline:
                    finished = True
                phase = e.phase
                public = phase in ("scored", "archived")
                data.append({"id": e.id, "title": e.title, "exam_type": e.exam_type,
                             "rule_type": e.rule_type, "start_time": _fmt_dt(e.start_time),
                             "end_time": _fmt_dt(e.end_time), "status": e.status,
                             "duration_minutes": e.duration_minutes,
                             "score_public": public, "score_state": e.score_state,
                             "paper_count": e.paper_count,
                             "anti_switch_screen": e.anti_switch_screen,
                             "entered": bool(p), "finished": finished, "phase": phase,
                             "late_deadline": _fmt_dt(e.late_deadline),
                             "can_enter": not finished and (e.can_submit_now()[0] or bool(p and now() < p.deadline)),
                             "personal_end": _fmt_dt(p.deadline) if p and p.extended_until else None,
                             "my_score": None})
                if public and p:
                    s = ExamResults(e, request.user.id).score(request.user.id)
                    data[-1]["my_score"] = s["total_score"] if s["has_participation"] else None
            return self.success(data)

    def post(self, request):
        try:
            exam = legacy_create(request.user, request.data)
            return self.success({"id": exam.id})
        except PlanError as exc:
            return self.error(str(exc))

    def put(self, request):
        # 保留旧版未开考考试的配置编辑。新版必须通过带版本号的草稿接口修改。
        serializer = EditExamSerializer(data=request.data)
        if not serializer.is_valid():
            return self.error("请检查考试配置")
        data = serializer.validated_data
        try:
            with transaction.atomic():
                exam = Exam.objects.select_for_update().filter(id=data.pop("id")).first()
                if not _can_edit_exam(request.user, exam):
                    return self.error("无权编辑该考试")
                if hasattr(exam, "plan") or now() >= exam.start_time or exam.participations.exists():
                    return self.error("已发布或已开考的试卷不可修改")
                classes = get_classes(request.user, data.pop("class_ids")) if "class_ids" in data else None
                items = data.pop("problems", None)
                if items is not None:
                    if not items or exam.paper_count > 1 or any(i["paper_index"] or i["problem_id"] <= 0 for i in items):
                        return self.error("无法替换该试卷")
                    load_questions(items, lock=True)
                for key, value in data.items():
                    setattr(exam, key, value)
                if exam.start_time >= exam.end_time:
                    return self.error("结束时间必须晚于开始时间")
                exam.save()
                if classes:
                    exam.exam_classes.all().delete()
                    ExamClass.objects.bulk_create([ExamClass(exam=exam, class_field=c) for c in classes])
                if items:
                    exam.exam_problems.all().delete()
                    ExamProblem.objects.bulk_create([ExamProblem(exam=exam, problem_id=i["problem_id"],
                                                                order=n, score=i["score"])
                                                     for n, i in enumerate(items, 1)])
                return self.success()
        except PlanError as exc:
            return self.error(str(exc))

    @transaction.atomic
    def delete(self, request):
        eid = request.GET.get("id")
        exam = Exam.objects.select_for_update().filter(pk=eid).first() if check_is_id(eid) else None
        if not _can_edit_exam(request.user, exam):
            return self.error("无权删除该考试")
        if hasattr(exam, "plan") or exam.participations.exists() or now() >= exam.start_time:
            return self.error("已发布或已开考的试卷不能删除")
        exam.delete()
        return self.success()


class ExamFinishAPI(SchoolAPIView):
    @transaction.atomic
    def post(self, request):
        eid = request.data.get("exam_id")
        if not check_is_id(eid):
            return self.error("考试不存在")
        p = ExamParticipation.objects.select_for_update().filter(exam_id=eid, user=request.user).first()
        if not p or not p.exam.visible:
            return self.error("没有有效的答卷")
        policy = options(p.exam)
        if request.data.get("exit") is True:
            if policy["exit_policy"] != "submit":
                return self.error("本场未开启退出交卷")
        elif not policy.get("allow_early_submit"):
            return self.error("不允许提前交卷")
        if p.exam.candidates.filter(user=request.user, submitted_at__isnull=False).exists():
            return self.success()
        if not writable(p):
            return self.error("考试已结束或已交卷")
        p.exam.candidates.filter(user=request.user).update(submitted_at=now())
        return self.success()


class ExamEnterAPI(SchoolAPIView):
    """学生进入考试：创建参与记录（抽卷）并返回考试信息"""

    def get(self, request):
        # 兼容旧版未要求全屏的试卷。
        return self.enter(request, request.GET.get("exam_id"), False)

    def post(self, request):
        return self.enter(request, request.data.get("exam_id"), request.data.get("fullscreen") is True)

    def enter(self, request, eid, fullscreen):
        if not check_is_id(eid):
            return self.error("考试不存在")
        exam = Exam.objects.select_related("plan").filter(pk=eid, visible=True).first()
        if not exam:
            return self.error("考试不存在")
        # 浏览器全屏只能由客户端检查，此标记用于防止旧客户端误启动计时。
        if options(exam).get("require_fullscreen") and not fullscreen:
            return self.error("请先进入全屏再开始考试")
        if not may_enter(exam, request.user):
            return self.error("不在考生名单中或已交卷")
        if not exam.can_submit_now()[0]:
            p = exam.participations.filter(user=request.user, extended_until__gt=now()).first()
            if not p or now() < exam.start_time:
                return self.error("考试尚未开始" if exam.status == Exam.EXAM_NOT_START else "考试已结束")
        else:
            p, _ = ExamParticipation.objects.get_or_create(exam=exam, user=request.user,
                                                          defaults={"paper_index": random.randint(1, exam.paper_count)})
        p.exam = exam
        if p.paused_at:
            return self.error("监考教师已暂停作答，请等待恢复")
        remain_seconds = remaining(exam, p)
        if remain_seconds <= 0:
            return self.error("考试时间已用完")
        ExamParticipation.objects.filter(pk=p.pk).update(last_seen=now())
        settings = options(exam)
        show = settings.get("show_verdict", True)
        results = ExamResults(exam, request.user.id)
        scores = results.score(request.user.id)
        problems = ordered_items(p, results.metadata(p.paper_index))
        for order, item in enumerate(problems, 1):
            info = scores["problems"][item["problem_id"]]
            visible = show and item["problem_id"] > 0
            item.update(order=order, my_submission_count=info["submission_count"],
                        my_best_score=info["score"] if visible else None, ac=visible and info["ac"])
        data = {"id": exam.id, "title": exam.title, "exam_type": exam.exam_type,
                "rule_type": exam.rule_type, "start_time": _fmt_dt(exam.start_time),
                "end_time": _fmt_dt(exam.end_time), "late_deadline": _fmt_dt(exam.late_deadline),
                "status": Exam.EXAM_UNDERWAY, "paper_index": p.paper_index,
                "description": exam.description, "show_verdict": show, "is_late": exam.exam_type == "homework" and now() >= exam.end_time,
                "allow_early_submit": settings.get("allow_early_submit", False),
                "disable_ai": settings.get("disable_ai", False),
                "exit_policy": settings["exit_policy"], "require_fullscreen": settings["require_fullscreen"],
                "participation_id": p.pk, "server_time_ms": int(now().timestamp() * 1000),
                "monitor_counts": {r["event_type"]: r["total"] for r in
                                   exam.monitor_logs.filter(user=request.user).order_by().values("event_type").annotate(total=Count("pk"))},
                "pending_drafts": list(p.drafts.filter(unsubmitted=True).values("problem_id", "language")),
                "remain_seconds": remain_seconds,
                "duration_minutes": exam.duration_minutes,
                "max_submissions": exam.max_submissions,
                "anti_switch_screen": exam.anti_switch_screen,
                "real_time_rank": exam.real_time_rank,
                "my_submissions_used": scores["submission_count"],
                "problems": problems}
        return self.success(data)


class ExamProblemAPI(SchoolAPIView):
    """考试题目详情（学生做题用）"""

    @login_required
    def get(self, request):
        if not check_is_id(request.GET.get("exam_id")):
            return self.error("考试不存在")
        try:
            exam = Exam.objects.get(id=request.GET.get("exam_id"), visible=True)
        except (Exam.DoesNotExist, ValueError, TypeError):
            return self.error("考试不存在")
        p = exam.participations.filter(user=request.user).first()
        if not p or not writable(p):
            return self.error("尚未入场、已交卷或考试时间已用完")
        pid = request.GET.get("problem_id")
        if pid and pid.startswith("-") and check_is_id(pid[1:]):
            item = exam.bank_items.filter(bank_id=-int(pid), paper_index__in=[0, p.paper_index]).first()
            if not item:
                return self.error("该题不在你的试卷中")
            display_choices(p, item)
            answer = p.answers.filter(item=item).first()
            content = dict(item.content)
            # 不向考生下发包含答案指纹的组卷版本。
            content.pop("version", None)
            return self.success({**content, "exam_score": item.score,
                                 "drafts": [answer_data(answer)] if answer else []})
        if not check_is_id(pid):
            return self.error("题目不存在")
        ep = _exam_problem_queryset(exam, p.paper_index).select_related("problem").filter(problem_id=pid).first()
        if not ep:
            return self.error("该题不在你的试卷中")
        problem = ep.problem
        data = (exam.snapshots.get(problem=problem).content if hasattr(exam, "plan")
                else ProblemSerializer(problem).data)
        data["exam_score"] = ep.score
        data["drafts"] = [draft_data(d) for d in p.drafts.filter(problem=problem).order_by("-updated_at")]
        return self.success(data)


class ExamSubmissionAPI(SchoolAPIView):
    @transaction.atomic
    @validate_serializer(ExamSubmitSerializer)
    @login_required
    def post(self, request):
        data = request.data
        try:
            exam = Exam.objects.get(id=data["exam_id"], visible=True)
        except (Exam.DoesNotExist, ValueError, TypeError):
            return self.error("考试不存在")
        # 交卷与提交按个人参与记录串行，避免并发超过次数。
        p = ExamParticipation.objects.select_for_update().filter(exam=exam, user=request.user).first()
        if not p:
            return self.error("尚未进入考试")
        ep = _exam_problem_queryset(exam, p.paper_index).select_related("problem").filter(
            problem_id=data["problem_id"]).first()
        if not ep:
            return self.error("该题不在你的试卷中")
        problem = ep.problem
        content = (exam.snapshots.get(problem=problem).content if hasattr(exam, "plan")
                   else ProblemSerializer(problem).data)
        if data["language"] not in content["languages"]:
            return self.error("该题不支持此语言")
        try:
            code = submission_code(content, data["language"], data["code"])
        except ValueError as exc:
            return self.error(str(exc))
        token = data.get("request_id")
        if token:
            receipt = ExamReceipt.objects.select_related("submission").filter(participation=p, request_id=token).first()
            if receipt:
                sub = receipt.submission
                if (sub.problem_id, sub.language, sub.code) != (data["problem_id"], data["language"], code):
                    return self.error("请勿为不同提交重复使用请求编号")
                return self.success({"submission_id": sub.pk, "is_late": exam.exam_type == "homework" and sub.create_time >= exam.end_time,
                                     "submissions_used": exam.submission_set.filter(user_id=request.user.id).count()})
        if not writable(p):
            return self.error("已交卷、考试已结束或无作答权限")
        is_late = exam.exam_type == "homework" and now() >= exam.end_time
        # 提交次数
        used = Submission.objects.filter(exam=exam, user_id=request.user.id).count()
        if exam.max_submissions and used >= exam.max_submissions:
            return self.error(f"已达到最大提交次数 {exam.max_submissions}")
        # IP 白名单
        if exam.allowed_ip_ranges:
            try:
                user_ip = ipaddress.ip_address(request.session.get("ip"))
                if not any(user_ip in ipaddress.ip_network(cidr, strict=False)
                           for cidr in exam.allowed_ip_ranges):
                    return self.error("当前 IP 不在考试允许范围内")
            except ValueError:
                return self.error("IP 校验失败")
        if not code.strip():
            return self.error("代码不能为空")
        submission = Submission.objects.create(
            user_id=request.user.id, username=request.user.username,
            language=data["language"], code=code,
            problem_id=problem.id, ip=request.session.get("ip"), exam=exam)
        if token:
            ExamReceipt.objects.create(participation=p, request_id=token, submission=submission)
        p.drafts.filter(problem=problem, language=data["language"], code=data["code"]).update(unsubmitted=False)
        transaction.on_commit(lambda: judge_task.send(submission.id, problem.id))
        return self.success({"submission_id": submission.id, "is_late": is_late,
                             "submissions_used": used + 1})

    @login_required
    def get(self, request):
        """学生在某场考试中的提交列表"""
        try:
            exam = Exam.objects.select_related("plan").get(id=request.GET.get("exam_id"))
        except (Exam.DoesNotExist, ValueError, TypeError):
            return self.error("考试不存在")
        if not ExamParticipation.objects.filter(exam=exam, user=request.user).exists():
            return self.error("尚未进入考试")
        subs = Submission.objects.filter(exam=exam, user_id=request.user.id).select_related("problem").order_by("-create_time")
        problem_id = request.GET.get("problem_id")
        if problem_id:
            if not check_is_id(problem_id):
                return self.error("题目不存在")
            subs = subs.filter(problem_id=problem_id)
        show = options(exam).get("show_verdict", True) or exam.score_public()
        content = question_map(exam)
        data = [{"id": s.id, "problem_id": s.problem_id, "problem__id": content.get(s.problem_id, {}).get("_id", s.problem._id),
                 "result": s.result if show else None, "language": s.language, "create_time": _fmt_dt(s.create_time),
                 "statistic_info": s.statistic_info if show else {}} for s in subs[:200]]
        return self.success(data)


class ExamMonitorAPI(GradeAPIView):
    @validate_serializer(MonitorReportSerializer)
    @login_required
    def post(self, request):
        """学生端上报切屏等监考事件"""
        data = request.serializer.validated_data
        exam = Exam.objects.select_related("plan").filter(pk=data["exam_id"], visible=True).first()
        if not exam:
            return self.error("考试不存在")
        p = exam.participations.filter(user=request.user).first()
        if not p or data.get("participation_id", p.pk) != p.pk:
            return self.error("作答会话无效")
        p.exam = exam
        event = data["event_type"]
        if event in ("switch_screen", "screen_return"):
            enabled = exam.anti_switch_screen
        elif event in ("fullscreen_exit", "fullscreen_return"):
            enabled = options(exam).get("require_fullscreen")
        else:
            enabled = exam.exam_type == "exam"
        if not enabled or not writable(p, monitor=True):
            return self.error("未开启此项记录或考试已结束")
        labels = {"screen_return": "页面离开", "fullscreen_return": "离开全屏",
                  "connection_restored": "连接中断"}
        duration = data.get("duration") if event in labels else None
        detail = f"{labels[event]} {duration} 秒" if duration is not None else ""
        when = data.get("occurred_at")
        # 客户端时钟可能偏移，不允许其改变心跳、截止时间或服务端审计顺序。
        if when and not p.first_enter_time <= when <= now():
            when = None
        values = dict(event_type=event, detail=detail, occurred_at=when, duration=duration)
        event_id = data.get("event_id")
        if event_id:
            log, created = ExamMonitorLog.objects.get_or_create(
                exam=exam, user=request.user, event_id=event_id, defaults=values)
            if log.event_type != event:
                return self.error("事件编号已使用")
        else:
            ExamMonitorLog.objects.create(exam=exam, user=request.user, **values)
            created = True
        result = {"created": created}
        if event in ("switch_screen", "fullscreen_exit"):
            result["count"] = exam.monitor_logs.filter(user=request.user, event_type=event).count()
        return self.success(result)

    @login_required
    def get(self, request):
        """教师查看监考统计"""
        try:
            exam = Exam.objects.select_related("plan").get(id=request.GET.get("exam_id"))
        except (Exam.DoesNotExist, ValueError, TypeError):
            return self.error("考试不存在")
        allowed = visible_students(request, exam)
        if allowed is None:
            return self.error("无权查看监考数据")
        uid = request.GET.get("user_id")
        paged = uid is not None or request.GET.get("paged") == "1"
        logs = exam.monitor_logs.filter(user_id__in=allowed).select_related("user").order_by("-create_time", "-id")
        if uid is not None:
            if not check_is_id(uid) or int(uid) not in allowed:
                return self.error("无权查看该考生")
            logs = logs.filter(user_id=int(uid))
        if paged:
            if request.GET.get("event_type"):
                logs = logs.filter(event_type=request.GET["event_type"])
            # 按服务端接收时间分页，补传及并发写入不会让已翻过的记录再次出现。
            before = request.GET.get("before")
            if before is not None:
                cursor = logs.filter(pk=before).first()
                if not cursor:
                    return self.error("记录位置无效，请刷新重试")
                logs = logs.filter(Q(create_time__lt=cursor.create_time) |
                                   Q(create_time=cursor.create_time, id__lt=cursor.id))
        page = list(logs[:51 if paged else 500])
        more = paged and len(page) > 50
        data = [{"id": log.pk, "user_id": log.user_id, "username": log.user.username, "event_type": log.event_type,
                 "detail": log.detail, "create_time": _fmt_dt(log.create_time),
                 "occurred_at": _fmt_dt(log.occurred_at), "duration": log.duration,
                 "acknowledged_at": _fmt_dt(log.acknowledged_at)}
                for log in (page[:50] if more else page)]
        if paged:
            return self.success({"events": data, "before": data[-1]["id"] if more else None})
        return self.success(data)
