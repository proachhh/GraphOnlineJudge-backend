from datetime import timedelta
from uuid import uuid4

from django.db import models
from django.utils.timezone import now
from utils.models import JSONField, RichTextField
from utils.shortcuts import rand_str

from account.models import User
from problem.models import Problem


def make_invite_code():
    return rand_str(8)


class Class(models.Model):
    """班级：教师创建的教学组织单元"""
    name = models.TextField()
    description = RichTextField(null=True)
    semester = models.TextField(null=True, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name="created_classes")
    # 邀请码 / 教师审批
    JOIN_METHOD = {"code": "code", "approval": "approval"}
    join_method = models.TextField(default="code")
    invite_code = models.TextField(default=make_invite_code, unique=True)
    # active 正常 / archived 归档
    status = models.TextField(default="active")
    create_time = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "school_class"
        ordering = ("-create_time",)


class ClassMember(models.Model):
    """班级成员：学生 / 助教"""
    class_field = models.ForeignKey(Class, on_delete=models.CASCADE, related_name="members")
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    ROLE = {"student": "student", "assistant": "assistant"}
    role = models.TextField(default="student")
    # pending(待审批) / active(正常) / rejected(被拒) / removed(被移出)
    status = models.TextField(default="active")
    # 冗余学号/真实姓名（以 UserProfile 为准，入班时留空则取个人资料）
    student_id = models.TextField(null=True, blank=True)
    real_name = models.TextField(null=True, blank=True)
    join_time = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        # 未填写学号/姓名时自动取个人资料
        if self._state.adding and self.user_id and (not self.student_id or not self.real_name):
            profile = getattr(self.user, "userprofile", None)
            if profile:
                if not self.student_id:
                    self.student_id = profile.student_id
                if not self.real_name:
                    self.real_name = profile.real_name
        super().save(*args, **kwargs)

    class Meta:
        db_table = "school_class_member"
        unique_together = (("class_field", "user"),)


class Exam(models.Model):
    """考试 / 作业（homework 为作业模式：允许迟交、多次提交不排名）"""
    title = models.TextField()
    description = RichTextField(null=True)
    # ACM: 通过计满分+罚时; OI: 按测试点得分
    rule_type = models.TextField(default="ACM")
    exam_type = models.TextField(default="exam")  # exam / homework
    start_time = models.DateTimeField()
    end_time = models.DateTimeField()
    # 作业模式：迟交截止时间（end_time 之后仍可提交到此时间，标记迟交）
    late_deadline = models.DateTimeField(null=True, blank=True)
    # 只用于整场封卷和公布控制，不延长其他考生的答题窗口。
    extended_until = models.DateTimeField(null=True)
    # >0 时每人限时分钟数（从首次进入考试起算）
    duration_minutes = models.IntegerField(default=0)
    # 0 = 不限提交次数
    max_submissions = models.IntegerField(default=0)
    # 成绩公布时间（null = 考试结束后即公布）
    score_public_time = models.DateTimeField(null=True, blank=True)
    # auto 沿用原有定时规则，撤回后仅显式公布才能再次开放。
    score_state = models.CharField(max_length=12, default="auto")
    grade_revision = models.PositiveIntegerField(default=0)
    # 考试期间是否显示实时排名
    real_time_rank = models.BooleanField(default=False)
    # 监考：切屏检测
    anti_switch_screen = models.BooleanField(default=False)
    # 监考：IP 白名单（CIDR 列表）
    allowed_ip_ranges = JSONField(default=list)
    # 多套卷：paper_count > 1 时学生首次进入随机分配套卷
    paper_count = models.IntegerField(default=1)
    # 随机组卷配置：{"difficulty": "Low", "tags": ["贪心"], "count": 5}
    # 非空时按规则从题库抽题组卷（每套卷独立随机）
    random_rule = JSONField(default=dict)
    created_by = models.ForeignKey(User, on_delete=models.CASCADE)
    visible = models.BooleanField(default=True)
    create_time = models.DateTimeField(auto_now_add=True)

    EXAM_NOT_START = "1"
    EXAM_UNDERWAY = "0"
    EXAM_ENDED = "-1"

    @property
    def status(self):
        if self.start_time > now():
            return self.EXAM_NOT_START
        elif self.deadline <= now():
            return self.EXAM_ENDED
        return self.EXAM_UNDERWAY

    @property
    def base_deadline(self):
        if self.exam_type == "homework" and self.late_deadline:
            return max(self.late_deadline, self.end_time)
        return self.end_time

    @property
    def deadline(self):
        return max(self.base_deadline, self.extended_until or self.base_deadline)

    @property
    def has_written(self):
        plan = getattr(self, "plan", None)
        return bool(plan and any(q["problem_id"] < 0 for q in plan.payload.get("problems", [])))

    @property
    def phase(self):
        plan = getattr(self, "plan", None)
        if plan and plan.archived_at:
            return "archived"
        if now() < self.start_time:
            return "published"
        if now() < self.deadline:
            return "running"
        if (self.submission_set.filter(result__in=(6, 7)).exists() or
                (self.has_written and ExamAnswer.objects.filter(item__exam=self, score__isnull=True).exists())):
            return "grading"
        if self.score_state in ("manual", "withdrawn"):
            return "ended"
        if self.score_state == "auto" and self.score_public_time and now() < self.score_public_time:
            return "ended"
        return "scored"

    def score_public(self):
        return self.phase in ("scored", "archived")

    def can_submit_now(self):
        current = now()
        allowed = self.start_time <= current < self.base_deadline
        return allowed, allowed and current >= self.end_time

    class Meta:
        db_table = "school_exam"
        ordering = ("-start_time",)


class ExamClass(models.Model):
    """考试与班级的多对多关联（支持多班联考）"""
    exam = models.ForeignKey(Exam, on_delete=models.CASCADE, related_name="exam_classes")
    class_field = models.ForeignKey(Class, on_delete=models.CASCADE, related_name="class_exams")

    class Meta:
        db_table = "school_exam_class"
        unique_together = (("exam", "class_field"),)


class ExamProblem(models.Model):
    """考试题目：引用公开题库的题目，不复制副本"""
    exam = models.ForeignKey(Exam, on_delete=models.CASCADE, related_name="exam_problems")
    problem = models.ForeignKey(Problem, on_delete=models.CASCADE)
    score = models.IntegerField(default=100)
    order = models.IntegerField(default=1)
    # paper_index=0 表示所有套卷公共；>0 表示仅第 N 套卷包含（多套卷时用于套卷专属题）
    paper_index = models.IntegerField(default=0)

    class Meta:
        db_table = "school_exam_problem"
        ordering = ("order",)


class ExamParticipation(models.Model):
    """学生参加考试的记录：首次进入时间（限时用）、分配的套卷"""
    exam = models.ForeignKey(Exam, on_delete=models.CASCADE, related_name="participations")
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    paper_index = models.IntegerField(default=1)
    first_enter_time = models.DateTimeField(auto_now_add=True)
    shuffle_seed = models.UUIDField(default=uuid4, editable=False)
    last_seen = models.DateTimeField(null=True)
    extended_until = models.DateTimeField(null=True)
    action_revision = models.PositiveIntegerField(default=0)
    paused_at = models.DateTimeField(null=True)

    @property
    def deadline(self):
        limit = self.exam.base_deadline
        if self.exam.duration_minutes:
            limit = min(limit, self.first_enter_time + timedelta(minutes=self.exam.duration_minutes))
        return max(limit, self.extended_until or limit)

    class Meta:
        db_table = "school_exam_participation"
        unique_together = (("exam", "user"),)


class ExamMonitorLog(models.Model):
    """监考日志：切屏等行为上报"""
    id = models.TextField(default=rand_str, primary_key=True, db_index=True)
    exam = models.ForeignKey(Exam, on_delete=models.CASCADE, related_name="monitor_logs")
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    event_type = models.TextField()
    # 旧客户端和教师手动操作没有事件编号。发生时间由客户端上报，入库时间由服务器记录。
    event_id = models.UUIDField(null=True)
    occurred_at = models.DateTimeField(null=True)
    duration = models.PositiveIntegerField(null=True)
    # 仅 message 可下发给学生。detail 包含教师身份和内部处置原因。
    message = models.CharField(max_length=300, null=True)
    acknowledged_at = models.DateTimeField(null=True)
    detail = models.TextField(null=True, blank=True)
    create_time = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "school_exam_monitor_log"
        constraints = [
            models.UniqueConstraint(fields=["exam", "user", "event_id"], name="school_monitor_event_once")
        ]
        ordering = ("-create_time",)


class ExamPlan(models.Model):
    """草稿只保存配置。发布后绑定唯一一场考试，保留发布版本供回看。"""
    owner = models.ForeignKey(User, on_delete=models.CASCADE)
    classes = models.ManyToManyField(Class)
    exam = models.OneToOneField(Exam, null=True, related_name="plan", on_delete=models.CASCADE)
    makeup_of = models.ForeignKey(Exam, related_name="makeup_plans", null=True, on_delete=models.PROTECT)
    makeup_users = JSONField(default=list)
    payload = JSONField(default=dict)
    revision = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)
    published_at = models.DateTimeField(null=True)
    archived_at = models.DateTimeField(null=True)

    class Meta:
        db_table = "school_exam_plan"


class ExamCandidate(models.Model):
    """同一考生跨班仅保留一份资格，所属班级和班内资料在发布时确定。"""
    exam = models.ForeignKey(Exam, related_name="candidates", on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    class_ids = JSONField(default=list)
    student_id = models.TextField(blank=True, default="")
    real_name = models.TextField(blank=True, default="")
    submitted_at = models.DateTimeField(null=True)

    class Meta:
        db_table = "school_exam_candidate"
        unique_together = (("exam", "user"),)


class ExamQuestionSnapshot(models.Model):
    """一场考试内同一源题只保存一次。试题展示数据和判题私有配置分开存放。"""
    exam = models.ForeignKey(Exam, related_name="snapshots", on_delete=models.CASCADE)
    problem = models.ForeignKey(Problem, on_delete=models.PROTECT)
    content = JSONField()
    judge_config = JSONField()

    class Meta:
        db_table = "school_exam_question_snapshot"
        unique_together = (("exam", "problem"),)


class ClassGrant(models.Model):
    """每次申请单独保留审批及撤销记录。到期直接按时间判断，无需定时任务。"""
    classroom = models.ForeignKey(Class, on_delete=models.CASCADE, related_name="grants")
    teacher = models.ForeignKey(User, on_delete=models.CASCADE, related_name="class_grants")
    reason = models.CharField(max_length=500)
    status = models.CharField(max_length=12, default="pending")
    requested_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    reviewed_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name="+")
    reviewed_at = models.DateTimeField(null=True)
    review_note = models.CharField(max_length=500, blank=True)
    revoked_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name="+")
    revoked_at = models.DateTimeField(null=True)
    revoke_note = models.CharField(max_length=500, blank=True)

    class Meta:
        db_table = "school_class_grant"
        indexes = [models.Index(fields=["teacher", "status", "expires_at"], name="school_grant_access")]


class ExamDraft(models.Model):
    participation = models.ForeignKey(ExamParticipation, on_delete=models.CASCADE, related_name="drafts")
    problem = models.ForeignKey(Problem, on_delete=models.CASCADE)
    language = models.CharField(max_length=64)
    code = models.TextField(blank=True)
    revision = models.PositiveIntegerField()
    updated_at = models.DateTimeField(auto_now=True)
    unsubmitted = models.BooleanField(default=True)

    class Meta:
        db_table = "school_exam_draft"
        unique_together = (("participation", "problem", "language"),)


class ExamReceipt(models.Model):
    """同一考生的同一提交请求只接受一次，网络重试返回原提交。"""
    participation = models.ForeignKey(ExamParticipation, on_delete=models.CASCADE)
    request_id = models.CharField(max_length=64)
    submission = models.OneToOneField("submission.Submission", on_delete=models.CASCADE)

    class Meta:
        db_table = "school_exam_receipt"
        unique_together = (("participation", "request_id"),)


class ExamGradeEvent(models.Model):
    """按场次版本追加变更。调分只覆盖成绩单，原始提交和机判结果保持不变。"""
    exam = models.ForeignKey(Exam, related_name="grade_events", on_delete=models.CASCADE)
    revision = models.PositiveIntegerField()
    action = models.CharField(max_length=12)
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="+")
    actor_name = models.CharField(max_length=150)
    student = models.ForeignKey(User, on_delete=models.CASCADE, null=True, related_name="+")
    problem = models.ForeignKey(Problem, on_delete=models.CASCADE, null=True)
    bank_id = models.PositiveIntegerField(null=True)
    auto_score = models.IntegerField(null=True)
    old_score = models.IntegerField(null=True)
    new_score = models.IntegerField(null=True)
    reason = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "school_exam_grade_event"
        unique_together = (("exam", "revision"),)
        indexes = [models.Index(fields=["exam", "student", "problem"], name="school_grade_lookup")]



class ExamBankItem(models.Model):
    """独立试题库快照。源题可修改或删除，答案与发给学生的题面分开保存。"""
    exam = models.ForeignKey(Exam, related_name="bank_items", on_delete=models.CASCADE)
    bank_id = models.PositiveIntegerField()
    paper_index = models.PositiveIntegerField(default=0)
    order = models.PositiveIntegerField()
    score = models.PositiveIntegerField()
    content = JSONField()
    solution = JSONField()

    @property
    def problem_id(self):
        # 考试接口中 OJ 题号为正，试题库编号取负，两个来源的主键可以相同。
        return -self.bank_id

    class Meta:
        db_table = "school_exam_bank_item"
        unique_together = (("exam", "paper_index", "bank_id"),)


class ExamAnswer(models.Model):
    """非编程题每人每题一份答案，最后同步的版本在交卷/到期时生效。"""
    participation = models.ForeignKey(ExamParticipation, related_name="answers", on_delete=models.CASCADE)
    item = models.ForeignKey(ExamBankItem, related_name="answers", on_delete=models.CASCADE)
    value = JSONField()
    answered = models.BooleanField(default=False)
    revision = models.PositiveIntegerField()
    updated_at = models.DateTimeField(auto_now=True)
    # 空值只用于已作答、尚未人工评分的简答题。人工复核通过事件覆盖原评分。
    score = models.IntegerField(null=True)
    correct = models.BooleanField(null=True)

    class Meta:
        db_table = "school_exam_answer"
        unique_together = (("participation", "item"),)
