"""组卷与发布。正式考试只在发布事务内创建，考试期间不再从班级重新计算资格。"""
import hashlib
import json
import random
from datetime import timedelta

from django.db import transaction
from django.db.models import F, Q
from django.utils.timezone import now

from exercise.models import QuestionBank
from problem.utils import count_code_blanks, MAX_BLANK_COUNT, parse_problem_template
from problem.models import Problem, ProblemTag, ProblemType
from problem.serializers import ProblemSerializer
from utils.shortcuts import check_is_id
from .access import SchoolAPIView
from .bank_items import KINDS, check_key, serialize_bank
from .grants import covers_classes
from .models import (Class, ClassMember, Exam, ExamCandidate, ExamClass, ExamPlan,
                     ExamProblem, ExamQuestionSnapshot, ExamBankItem)
from .serializers import CreateExamSerializer


class PlanError(Exception):
    pass


def bank():
    return Problem.objects.filter(visible=True, contest_id=None, problem_type__in=(ProblemType.TRADITIONAL, ProblemType.FUNCTION, ProblemType.FILL_BLANK))


def serialize_problem(problem):
    fields = ("id", "_id", "title", "description", "input_description", "output_description",
              "hint", "samples", "template", "template_parts", "languages", "difficulty", "rule_type", "tags",
              "time_limit", "memory_limit", "io_mode", "problem_type", "spj")
    data = ProblemSerializer(problem).data
    content = {name: data[name] for name in fields}
    content["tags"] = sorted(content["tags"])
    judge = {name: getattr(problem, name) for name in (
        "problem_type", "rule_type", "languages", "template", "test_case_id", "test_case_score",
        "time_limit", "memory_limit", "spj_code", "spj_version", "spj_language", "io_mode", "total_score")}
    content["version"] = fingerprint([content, judge])
    return content, judge


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def bank_pair(q):
    content, solution = serialize_bank(q)
    content["version"] = fingerprint([content, solution])
    return content, solution


def written_bank(params, page, count):
    qs = QuestionBank.objects.filter(question_type__in=KINDS)
    topics = list(qs.exclude(topic__isnull=True).exclude(topic="").order_by("topic").values_list("topic", flat=True).distinct())
    for param, field in (("kind", "question_type"), ("difficulty", "difficulty"), ("tag", "topic")):
        if params.get(param):
            qs = qs.filter(**{field: params[param]})
    keyword = params.get("keyword", "").strip()
    if keyword:
        match = Q(content__icontains=keyword)
        number = keyword.lstrip("Qq")
        if number.isdecimal() and len(number) <= 10:
            match |= Q(id=int(number))
        qs = qs.filter(match)
    total = qs.count()
    if count:
        exclude = [-int(v) for v in params.get("exclude", "").split(",") if v.startswith("-") and v[1:].isdigit() and len(v) <= 11]
        ids = list(qs.exclude(id__in=exclude).values_list("id", flat=True))
        if len(ids) < count:
            raise PlanError(f"符合条件的未选试题只有 {len(ids)} 道")
        chosen = random.sample(ids, count)
        pool = qs.in_bulk(chosen)
        rows = [pool[n] for n in chosen]
    else:
        rows = qs.order_by("-pk")[(page-1)*10:page*10]
    results = []
    for q in rows:
        content, solution = bank_pair(q)
        results.append({**content, "solution": solution, "invalid": check_key(content, solution)})
    return {"total": total, "results": results, "tags": topics}


class ExamBankAPI(SchoolAPIView):
    def get(self, request):
        if not request.user.is_teacher_or_admin():
            return self.error("只有教师可以组卷")
        params = request.GET
        try:
            page = int(params.get("page", 1))
            count = int(params.get("sample", 0))
            if not 1 <= page <= 100000 or not 0 <= count <= 100:
                raise ValueError
        except ValueError:
            return self.error("分页或抽题数量无效")
        if params.get("source") == "bank":
            try:
                return self.success(written_bank(params, page, count))
            except PlanError as exc:
                return self.error(str(exc))
        qs = bank()
        if params.get("kind"):
            qs = qs.filter(problem_type=params["kind"])
        keyword = params.get("keyword", "").strip()
        if keyword:
            qs = qs.filter(Q(title__icontains=keyword) | Q(_id__icontains=keyword))
        if params.get("tag"):
            qs = qs.filter(tags__name=params["tag"]).distinct()
        if params.get("difficulty"):
            qs = qs.filter(difficulty=params["difficulty"])
        total = qs.count()
        if count:
            excluded = [int(k) for k in params.get("exclude", "").split(",") if k.isdecimal() and len(k) <= 10]
            ids = list(qs.exclude(id__in=excluded).values_list("id", flat=True))
            if len(ids) < count:
                return self.error(f"符合条件的未选题目只有 {len(ids)} 道")
            ids = random.sample(ids, count)
            pool = qs.filter(id__in=ids).select_related("created_by").prefetch_related("tags").in_bulk()
            problems = [pool[i] for i in ids if i in pool]
        else:
            problems = qs.select_related("created_by").prefetch_related("tags").order_by("id")[(page-1)*10:page*10]
        return self.success({
            "total": total, "results": [serialize_problem(p)[0] for p in problems],
            "tags": list(ProblemTag.objects.filter(problem__in=bank()).order_by("name")
                         .values_list("name", flat=True).distinct())
        })


def plan_for(user, pk, *, lock=False, revision=None):
    if not check_is_id(pk) or not user.is_teacher_or_admin():
        raise PlanError("没有管理此试卷的权限")
    qs = ExamPlan.objects.select_for_update() if lock else ExamPlan.objects.all()
    plan = qs.filter(pk=pk).first()
    if not plan or (not user.is_admin_role() and (
            plan.owner_id != user.id or not covers_classes(user, list(plan.classes.values_list("id", flat=True))))):
        raise PlanError("试卷不存在或无权管理")
    if lock and plan.revision != revision:
        raise PlanError("试卷或考生名单已更新，请重新打开后再操作")
    return plan


def get_classes(user, ids):
    classes = list(Class.objects.select_for_update().filter(pk__in=ids, status="active").order_by("id"))
    if not ids or len(classes) != len(ids) or not covers_classes(user, ids):
        raise PlanError("请选择自己管理的有效班级，不能重复选择或选择已归档班级")
    return classes


def eligible(classes, lock=False):
    members = ClassMember.objects.filter(class_field__in=classes, status="active", role="student",
                                         user__is_disabled=False).exclude(user_id=F("class_field__created_by_id"))
    if lock:
        members = members.select_for_update(of=("self",))
    rows = {}
    for m in members.select_related("user").order_by("class_field_id", "user_id"):
        item = rows.setdefault(m.user_id, {
            "user_id": m.user_id, "class_ids": [], "username": m.user.username,
            "student_id": m.student_id or "", "real_name": m.real_name or ""
        })
        item["class_ids"].append(m.class_field_id)
    return rows


def make_candidate(exam, row):
    return ExamCandidate(exam=exam, **{key: row[key] for key in ("user_id", "class_ids", "student_id", "real_name")})


def exam_members(exam):
    if hasattr(exam, "plan"):
        return exam.candidates.select_related("user")
    return ClassMember.objects.filter(class_field__class_exams__exam=exam, status="active",
                                      role="student").select_related("user").distinct()


def question_map(exam):
    return {s.problem_id: s.content for s in exam.snapshots.all()} if hasattr(exam, "plan") else {}


def options(exam):
    defaults = {"require_fullscreen": exam.exam_type == "exam", "exit_policy": "allow"}
    if hasattr(exam, "plan"):
        defaults.update(exam.plan.payload)
    return defaults


def may_enter(exam, user):
    if hasattr(exam, "plan"):
        return exam.candidates.filter(user=user, submitted_at=None).exists()
    return exam.exam_classes.filter(Q(class_field__members__user=user, class_field__members__status="active")
                                    | Q(class_field__created_by=user)).exists()


def checked_data(data, publish=False):
    serializer = CreateExamSerializer(data=data)
    if not serializer.is_valid():
        field = next(iter(serializer.errors))
        labels = {"class_ids": "请至少选择一个班级", "problems": "请检查题目和分值，每题 1 至 10000 分，最多 200 道",
                  "title": "请输入 1 至 128 个字符的名称", "start_time": "开始时间无效", "end_time": "结束时间无效",
                  "duration_minutes": "个人限时无效", "max_submissions": "提交次数无效"}
        raise PlanError(labels.get(field, f"请检查配置项 {field}"))
    value = serializer.validated_data
    if publish:
        start, end = value["start_time"], value["end_time"]
        if not start or not end or end <= start or end <= now():
            raise PlanError("请填写完整时间，结束时间须晚于开始时间和当前时间")
        late = value["late_deadline"]
        if late and (value["exam_type"] != "homework" or late <= end):
            raise PlanError("仅作业可以设置迟交，迟交截止须晚于结束时间")
        if value["manual_release"] and value["score_public_time"]:
            raise PlanError("手动公布时不能同时指定公布时间")
        if value["score_public_time"] and value["score_public_time"] < (late or end):
            raise PlanError("成绩公布时间不能早于最终截止时间")
        if value["duration_minutes"] and timedelta(minutes=value["duration_minutes"]) > (late or end) - start:
            raise PlanError("个人限时不能超过开放时长")
        if value["real_time_rank"] and (not value["show_verdict"] or value["exam_type"] == "homework"):
            raise PlanError("作业或隐藏判题结果时不能开启实时排名")
        if not value["problems"]:
            raise PlanError("试卷至少需要一道试题")
    return value, dict(serializer.data)


def validate_program(problem):
    languages = problem.languages
    if not languages or not problem.test_case_id or not problem.test_case_score:
        raise PlanError(f"题目 {problem._id} 缺少可用语言或测试用例")
    template = problem.template or {}
    if problem.problem_type == ProblemType.FILL_BLANK:
        if len(languages) != 1 or not 1 <= count_code_blanks(template.get(languages[0], "")) <= MAX_BLANK_COUNT:
            raise PlanError("编程填空题必须有唯一语言和有效模板")
    if problem.problem_type == ProblemType.FUNCTION and not all(
            parse_problem_template(template.get(lang, ""))["template"].strip() for lang in languages):
        raise PlanError("函数题缺少可编辑的函数模板")


def load_questions(items, *, lock=False, strict=True):
    ids = {item["problem_id"] for item in items}
    if len({(p["paper_index"], p["problem_id"]) for p in items}) != len(items):
        raise PlanError("同一试卷不能重复添加题目")
    qs = bank().filter(pk__in=[n for n in ids if n > 0]).select_related("created_by").prefetch_related("tags").order_by("id")
    if lock:
        qs = qs.select_for_update(of=("self",))
    programs = {p.pk: p for p in qs}
    questions = {pk: serialize_problem(p) for pk, p in programs.items()}
    written = QuestionBank.objects.filter(pk__in=[-n for n in ids if n < 0], question_type__in=KINDS).order_by("pk")
    if lock:
        written = written.select_for_update()
    questions.update({-q.pk: bank_pair(q) for q in written})
    for item in items:
        pid = item["problem_id"]
        if pid not in questions:
            if strict:
                raise PlanError(f"题目 {pid} 已下架或不可用，请移除后再试")
            continue
        content, judge = questions[pid]
        if strict and item.get("version", content["version"]) != content["version"]:
            raise PlanError(f"题目 {content['_id']} 已修改，请重新打开草稿确认题面")
        if pid < 0:
            error = check_key(content, judge)
            if strict and error:
                raise PlanError(f"试题 Q{-pid} 配置无效，{error}")
            continue
        if lock:
            validate_program(programs[pid])
    return questions


def draft_rows(user, classes):
    plans = ExamPlan.objects.filter(classes__in=classes, exam=None).distinct().order_by("-updated_at")
    if not user.is_admin_role():
        plans = plans.filter(owner=user)
    for plan in plans:
        data = plan.payload
        if not covers_classes(user, data["class_ids"]):
            continue
        row = {key: data[key] for key in ("title", "exam_type", "rule_type", "class_ids")}
        for key in ("start_time", "end_time"):
            row[key] = (data.get(key) or "")[:16].replace("T", " ")
        yield {**row, "id": None, "plan_id": plan.pk, "revision": plan.revision, "phase": "draft",
               "status": "draft", "problem_count": len(data["problems"]), "participant_count": 0}


def plan_roster(plan, classes, lock=False):
    pool = eligible(classes, lock=lock)
    if plan.makeup_of_id:
        pool = {uid: r for uid, r in pool.items() if uid in plan.makeup_users}
    return pool


def makeup_draft(user, data):
    """补考是独立试卷。仅继承原场次配置和指定考生，重新命题以免复用已公开的答案。"""
    eid, users = data.get("exam_id"), data.get("user_ids")
    if not check_is_id(eid) or not isinstance(users, list) or not users or any(type(i) is not int for i in users):
        raise PlanError("请选择补考学生")
    source = Exam.objects.select_for_update().filter(pk=eid).first()
    if not source or not hasattr(source, "plan") or source.exam_type != "exam":
        raise PlanError("请选择已发布的正式考试")
    groups = list(source.exam_classes.values_list("class_field_id", flat=True))
    if not user.is_admin_role() and (source.created_by_id != user.id or not covers_classes(user, groups)):
        raise PlanError("只有具备整场管理权限的出卷人或管理员可以安排补考")
    if not source.score_public() or source.grade_revision != data.get("revision"):
        raise PlanError("请先公布原考试成绩并刷新成绩单")
    cid = data.get("class_id")
    if cid is not None:
        if not check_is_id(cid) or int(cid) not in groups:
            raise PlanError("班级不属于原考试")
        groups = [int(cid)]
    classes = get_classes(user, groups)
    roster = {uid for uid, ids in source.candidates.values_list("user_id", "class_ids") if set(groups).intersection(ids)}
    selected = sorted(set(users))
    if not set(selected) <= (roster & set(eligible(classes, lock=True))):
        raise PlanError("只能为仍在本班的原考生安排补考")
    form = {**source.plan.payload, "title": source.title[:121] + " · 补考", "class_ids": groups,
            "problems": [], "paper_count": 1, "start_time": None, "end_time": None,
            "score_public_time": None, "manual_release": True, "show_solutions": False, "random_rule": {}}
    plan = save_draft(user, form)
    plan.makeup_of = source
    plan.makeup_users = selected
    plan.save(update_fields=["makeup_of", "makeup_users"])
    return plan


def describe(plan):
    exam = plan.exam
    classes = list(plan.classes.all())
    phase = exam.phase if exam else "draft"
    pool = plan_roster(plan, classes) if phase in ("published", "draft") else {}
    if exam:
        questions = question_map(exam)
        questions.update({q.problem_id: {**q.content, "solution": q.solution} for q in exam.bank_items.all()})
        roster = [{"user_id": m.user_id, "username": m.user.username, "student_id": m.student_id,
                   "class_ids": m.class_ids, "real_name": m.real_name}
                  for m in exam.candidates.select_related("user").order_by("user_id")]
        for row in roster:
            pool.pop(row["user_id"], None)
    else:
        questions = {pid: {**q, "solution": key} if pid < 0 else q
                     for pid, (q, key) in load_questions(plan.payload["problems"], strict=False).items()}
        roster = list(pool.values())
    items = []
    for item in plan.payload["problems"]:
        content = questions.get(item["problem_id"])
        items.append({**item, "question": content, "changed": bool(content and item.get("version") != content["version"])})
    return {
        "id": plan.id, "exam_id": plan.exam_id, "revision": plan.revision, "phase": phase,
        "makeup_of": plan.makeup_of_id, "form": {**plan.payload, "problems": items}, "roster": roster,
        "classes": [{"id": cls.pk, "name": cls.name} for cls in classes],
        "available": list(pool.values()) if exam else [], "roster_version": fingerprint(roster)
    }


def save_draft(user, data, plan=None, *, legacy=False):
    if not user.is_teacher_or_admin() or (plan and plan.exam_id):
        raise PlanError("只有教师能编辑未发布的试卷")
    _, payload = checked_data(data)
    if plan and plan.makeup_of_id and (set(payload["class_ids"]) != set(plan.payload["class_ids"]) or
                                      payload["exam_type"] != "exam"):
        raise PlanError("补考不能更换班级或改为作业")
    classes = get_classes(user, payload["class_ids"])
    if not legacy and payload["random_rule"]:
        raise PlanError("请在题库中抽取题目并确认试卷")
    indices = {item["paper_index"] for item in payload["problems"]}
    allowed = set(range(1, payload["paper_count"] + 1)) if payload["paper_count"] > 1 else {0}
    if not indices.issubset(allowed):
        raise PlanError("套卷编号不正确")
    questions = load_questions(payload["problems"])
    for item in payload["problems"]:
        item["version"] = questions[item["problem_id"]][0]["version"]
    if not plan:
        plan = ExamPlan(owner=user)
    else:
        plan.revision += 1
    plan.payload = payload
    plan.save()
    plan.classes.set(classes)
    return plan


def publish(user, plan, roster_version):
    if plan.exam_id:
        raise PlanError("试卷已发布，不能重复发布")
    data, _ = checked_data(plan.payload, publish=True)
    classes = get_classes(user, data.pop("class_ids"))
    if data["paper_count"] > 1:
        totals = [sum(item["score"] for item in data["problems"] if item["paper_index"] == n)
                  for n in range(1, data["paper_count"] + 1)]
        if not min(totals) or len(set(totals)) != 1:
            raise PlanError("每套试卷均需组题且总分相同")
    questions = load_questions(data["problems"], lock=True)
    roster = list(plan_roster(plan, classes, lock=True).values())
    if plan.makeup_of_id and (not plan.makeup_of.score_public() or len(roster) != len(plan.makeup_users)):
        raise PlanError("原成绩已撤回或指定学生已退班，请重新核对补考")
    if not roster:
        raise PlanError("所选班级没有可参加的正式学生")
    if roster_version != fingerprint(roster):
        raise PlanError("班级名单已变动，请重新确认后再发布")
    fields = ("title", "description", "rule_type", "exam_type", "start_time", "end_time", "late_deadline",
              "duration_minutes", "max_submissions", "score_public_time", "real_time_rank", "anti_switch_screen",
              "random_rule")
    exam = Exam.objects.create(created_by=plan.owner, paper_count=data["paper_count"],
                               score_state="manual" if data["manual_release"] else "auto",
                               **{key: data[key] for key in fields})
    ExamClass.objects.bulk_create([ExamClass(exam=exam, class_field=c) for c in classes])
    ExamCandidate.objects.bulk_create([make_candidate(exam, row) for row in roster])
    entries, written, positions = [], [], {}
    for item in data["problems"]:
        paper = item["paper_index"]
        positions[paper] = positions.get(paper, 0) + 1
        common = dict(exam=exam, order=positions[paper], score=item["score"], paper_index=paper)
        pid = item["problem_id"]
        if pid < 0:
            content, key = questions[pid]
            written.append(ExamBankItem(bank_id=-pid, content=content, solution=key, **common))
        else:
            entries.append(ExamProblem(problem_id=pid, **common))
    ExamBankItem.objects.bulk_create(written)
    ExamProblem.objects.bulk_create(entries)
    snapshots = []
    for pid, (content, config) in questions.items():
        if pid < 0:
            continue
        # ACM 来源用于 OI 卷时各测试点等权。原生 OI 题保留测试点权重。
        if exam.rule_type == "OI":
            if config["rule_type"] != "OI" or not sum(case.get("score", 0) for case in config["test_case_score"]):
                config["test_case_score"] = [dict(case, score=1) for case in config["test_case_score"]]
            config["total_score"] = sum(case["score"] for case in config["test_case_score"])
        config["rule_type"] = exam.rule_type
        snapshots.append(ExamQuestionSnapshot(exam=exam, problem_id=pid, content=content, judge_config=config))
    ExamQuestionSnapshot.objects.bulk_create(snapshots)
    plan.exam = exam
    plan.published_at = now()
    plan.revision += 1
    plan.save()
    return exam


def manage(plan, action, uid):
    if not plan.exam_id:
        raise PlanError("请先发布试卷")
    if action == "archive":
        if Exam.objects.select_for_update().get(pk=plan.exam_id).phase != "scored":
            raise PlanError("成绩公布后才能归档")
        plan.archived_at = now()
    elif action in ("add", "remove") and plan.exam.phase == "published" and check_is_id(uid):
        if action == "add":
            row = plan_roster(plan, plan.classes.all(), lock=True).get(int(uid))
            if not row or plan.exam.candidates.filter(user_id=uid).exists():
                raise PlanError("只能补录所选班级中尚未入册的正式学生")
            make_candidate(plan.exam, row).save()
        else:
            candidates = plan.exam.candidates.all()
            if candidates.count() <= 1 or not candidates.filter(user_id=uid).exists():
                raise PlanError("名单有误或仅剩一位考生")
            candidates.filter(user_id=uid).delete()
    else:
        raise PlanError("只能在开考前调整考生名单")
    plan.revision += 1
    plan.save()


class ExamPlanAPI(SchoolAPIView):
    def get(self, request):
        try:
            return self.success(describe(plan_for(request.user, request.GET.get("id"))))
        except PlanError as exc:
            return self.error(str(exc))

    def post(self, request):
        data = request.data
        if not isinstance(data, dict):
            return self.error("请检查组卷参数")
        action = data.get("action")
        try:
            with transaction.atomic():
                plan = None
                if data.get("plan_id") is not None:
                    plan = plan_for(request.user, data["plan_id"], lock=True, revision=data.get("revision"))
                if action == "makeup" and not plan:
                    plan = makeup_draft(request.user, data)
                elif action == "save":
                    plan = save_draft(request.user, data, plan)
                elif not plan:
                    raise PlanError("请先保存草稿")
                elif action == "publish":
                    publish(request.user, plan, data.get("roster_version"))
                elif action == "discard" and not plan.exam_id:
                    plan.delete()
                    return self.success()
                elif action in ("add", "remove", "archive"):
                    manage(plan, action, data.get("user_id"))
                else:
                    raise PlanError("当前状态不允许此操作")
                return self.success(describe(plan))
        except PlanError as exc:
            return self.error(str(exc))


@transaction.atomic
def legacy_create(user, data):
    """旧创建接口也经过相同的组卷、权限和冻结流程，支持原有随机多卷参数。"""
    if not user.is_teacher_or_admin():
        raise PlanError("只有教师可以创建考试")
    if not isinstance(data, dict):
        raise PlanError("请检查组卷参数")
    data = dict(data)
    rule = data.get("random_rule")
    if rule:
        try:
            count, papers = int(rule["count"]), int(rule.get("paper_count", 1))
            tags = rule.get("tags", [])
            if not 1 <= papers <= 10 or not 1 <= count <= 200 // papers or not isinstance(tags, list):
                raise ValueError
        except (KeyError, ValueError, TypeError):
            raise PlanError("随机组卷配置无效")
        qs = bank().filter(problem_type=ProblemType.TRADITIONAL)
        if rule.get("difficulty"):
            qs = qs.filter(difficulty=rule["difficulty"])
        if tags:
            qs = qs.filter(tags__name__in=tags).distinct()
        ids = list(qs.values_list("id", flat=True))
        if count > len(ids):
            raise PlanError("符合要求的题目不足")
        data["random_rule"] = dict(rule, paper_count=papers)
        data["paper_count"] = papers
        data["problems"] = [{"problem_id": pid, "paper_index": index if papers > 1 else 0}
                            for index in range(1, papers + 1) for pid in random.sample(ids, count)]
    plan = save_draft(user, data, legacy=bool(rule))
    return publish(user, plan, describe(plan)["roster_version"])
