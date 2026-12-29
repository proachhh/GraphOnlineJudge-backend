import csv

from django.db import transaction
from django.http import HttpResponse
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache

from utils.shortcuts import check_is_id
from .access import SchoolAPIView
from .arrangement import display_choices, ordered_items
from .grading import ExamResults, STATES, statistics
from .grants import covers_classes, local_date, managed_classes
from .models import Exam
from .publishing import exam_members, options
from .serializers import GradeActionSerializer


def _can_edit_exam(user, exam):
    if not exam or not user.is_teacher_or_admin():
        return False
    if user.is_admin_role():
        return True
    return exam.created_by_id == user.id and covers_classes(user, list(
        exam.exam_classes.values_list("class_field_id", flat=True)))


def visible_classes(request, exam):
    """成绩、导出和监考共用同一权限边界。新卷依发布时的班级名单，旧卷依当前成员。"""
    classes = managed_classes(request.user).filter(class_exams__exam=exam)
    cid = request.GET.get("class_id")
    if cid is not None:
        if not check_is_id(cid):
            return None
        classes = classes.filter(pk=cid)
    return classes


def visible_students(request, exam):
    classes = visible_classes(request, exam)
    ids = set(classes.values_list("pk", flat=True)) if classes is not None else set()
    return students_in_classes(exam, ids)


def students_in_classes(exam, ids):
    if not ids:
        return None
    if hasattr(exam, "plan"):
        return {uid for uid, groups in exam.candidates.values_list("user_id", "class_ids") if ids.intersection(groups)}
    return set(exam_members(exam).filter(class_field_id__in=ids).values_list("user_id", flat=True))


def find_exam(request):
    eid = request.GET.get("exam_id")
    if check_is_id(eid):
        return Exam.objects.select_related("plan").filter(pk=eid).first()


def event_data(event):
    return {"action": event.action, "actor": event.actor_name, "reason": event.reason,
            "created_at": local_date(event.created_at), "auto_score": event.auto_score,
            "old_score": event.old_score, "new_score": event.new_score}


def student_scope(exam, cid):
    if hasattr(exam, "plan"):
        return {u for u, groups in exam.candidates.values_list("user_id", "class_ids") if cid in groups}
    return set(exam_members(exam).filter(class_field_id=cid).values_list("user_id", flat=True))


@method_decorator(never_cache, name="dispatch")
class GradeAPIView(SchoolAPIView):
    """成绩、答卷代码及下载内容禁止浏览器和代理缓存。"""


class ExamScoreAPI(GradeAPIView):
    def get(self, request):
        exam = find_exam(request)
        if not exam:
            return self.error("考试不存在")
        allowed = visible_students(request, exam)
        teacher = allowed is not None
        uid = request.user.id
        if not teacher:
            if request.user.is_teacher_or_admin() or not exam.visible:
                return self.error("无权查看成绩")
            cid = request.GET.get("class_id")
            if cid is None:
                enrolled = exam_members(exam).filter(user_id=uid).exists()
            else:
                allowed = student_scope(exam, int(cid)) if check_is_id(cid) else set()
                enrolled = uid in allowed
            if not enrolled:
                return self.error("无权查看成绩")
        phase = exam.phase
        public = phase in ("scored", "archived")
        response = {"is_teacher": teacher, "score_public": public, "title": exam.title, "phase": phase,
                    "exam_type": exam.exam_type, "rule_type": exam.rule_type, "paper_count": exam.paper_count,
                    "score_state": exam.score_state, "score_public_time": local_date(exam.score_public_time),
                    "problems": [], "rows": []}
        if teacher:
            results = ExamResults(exam)
            items = results.metadata()
            rows = results.ranked(allowed)
            response.update(problems=items, rows=rows, stats=statistics(rows, items),
                            revision=exam.grade_revision, can_release=_can_edit_exam(request.user, exam),
                            class_count=exam.exam_classes.count(),
                            can_makeup=public and hasattr(exam, "plan") and exam.exam_type == "exam"
                            and _can_edit_exam(request.user, exam),
                            release_events=[event_data(e) for e in exam.grade_events.filter(
                                action__in=("publish", "withdraw")).order_by("-revision")])
        elif public or (exam.real_time_rank and exam.can_submit_now()[0]):
            results = ExamResults(exam, uid if exam.exam_type == "homework" else None)
            if exam.exam_type == "homework":
                candidate = exam_members(exam).filter(user_id=uid).first()
                score = results.score(uid, getattr(candidate, "submitted_at", None))
            else:
                score = next(r for r in results.ranked(allowed) if r["user_id"] == uid)
                response["rank"] = score["rank"]
            if public:
                items = ordered_items(results.participants[uid], results.metadata(score["paper_index"])) if score["has_participation"] else []
                response.update(problems=items,
                                total_score=score["total_score"] if score["has_participation"] else None,
                                max_score=score["max_score"], state=score["state"], is_late=score["is_late"],
                                paper_index=score["paper_index"], problems_detail=score["problems"],
                                rank_time=score["rank_time"], submission_count=score["submission_count"])
                if score["has_participation"] and options(exam).get("show_solutions"):
                    paper = (0, score["paper_index"])
                    own = {a.item_id: a.value for a in results.participants[uid].answers.filter(answered=True)}
                    solutions = {}
                    for q in exam.bank_items.filter(paper_index__in=paper):
                        display_choices(results.participants[uid], q)
                        solutions[q.problem_id] = {"question": q.content, "solution": q.solution, "value": own.get(q.id)}
                    for item in options(exam)["problems"]:
                        pid = item["problem_id"]
                        if pid > 0 and item["paper_index"] in paper and item.get("explanation"):
                            solutions[pid] = {"question": results.snapshots[pid].content,
                                              "solution": {"explanation": item["explanation"]}}
                    response["solutions"] = solutions
        return self.success(response)


class ExamScoreExportAPI(GradeAPIView):
    def get(self, request):
        exam = find_exam(request)
        if not exam:
            return self.error("考试不存在")
        allowed = visible_students(request, exam)
        if allowed is None:
            return self.error("无权导出成绩")
        results = ExamResults(exam)
        resp = HttpResponse(content_type="text/csv; charset=utf-8")
        resp.write("\ufeff")
        writer = csv.writer(resp)

        def cell(value):
            text = str(value or "")
            return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text

        header = ["排名", "用户名", "学号", "姓名", "套卷", "总分"]
        for item in results.metadata():
            prefix = f"卷{item['paper_index']} " if item["paper_index"] else ""
            header.append(cell(f"{prefix}{item['_id']}({item['score']}分)"))
        writer.writerow(header + ["提交次数", "状态", "迟交", "已调分", "ACM 用时含罚时（秒）", "卷面满分"])
        for row in results.ranked(allowed):
            entered = row["has_participation"]
            cells = [row["rank"], cell(row["username"]), cell(row["student_id"]), cell(row["real_name"]),
                     row["paper_index"], row["total_score"] if entered else None]
            for ep in results.questions:
                applies = entered and ep.paper_index in (0, row["paper_index"])
                cells.append(row["problems"][ep.problem_id]["score"] if applies else None)
            writer.writerow(cells + [row["submission_count"], STATES[row["state"]], "是" if row["is_late"] else "否",
                                     "是" if row["adjusted"] else "否",
                                     row["rank_time"] if entered and exam.rule_type == "ACM" else None,
                                     row["max_score"] if entered else None])
        resp["Content-Disposition"] = f'attachment; filename="exam_{exam.id}_scores.csv"'
        return resp


class ExamReviewAPI(GradeAPIView):
    """代码按单题单次提交读取，成绩变更按场次串行并校验前端版本。"""
    def get(self, request):
        exam = find_exam(request)
        uid, pid = request.GET.get("user_id"), request.GET.get("problem_id")
        if not exam or not check_is_id(uid) or not pid or not check_is_id(pid[1:] if pid.startswith("-") else pid):
            return self.error("无效的阅卷请求")
        uid, pid = int(uid), int(pid)
        allowed = visible_students(request, exam)
        if allowed is None or uid not in allowed:
            return self.error("无权查看该答卷")
        results = ExamResults(exam, uid)
        row = results.score(uid)
        if pid not in row["problems"]:
            return self.error("该考生没有此题")
        ep = next(q for q in results.questions if q.problem_id == pid and q.paper_index in (0, row["paper_index"]))
        if pid < 0:
            if results.at < exam.deadline:
                return self.error("文字题在考试最终截止后开放阅卷")
            display_choices(results.participants[uid], ep)
            answer = ep.answers.filter(participation=results.participants[uid], answered=True).first()
            history = exam.grade_events.filter(student_id=uid, bank_id=-pid).order_by("-revision")
            return self.success({"attempts": [], "answer": None, "grade": row["problems"][pid],
                                 "written": {"question": ep.content, "solution": ep.solution,
                                             "value": answer.value if answer else None,
                                             "saved_at": local_date(answer.updated_at) if answer else None},
                                 "history": [event_data(e) for e in history], "revision": exam.grade_revision})
        attempts = [{"id": sub.id, "time": local_date(sub.create_time), "result": sub.result,
                     "score": results.points(ep, sub), "is_late": results.is_late(sub)}
                    for sub in reversed(results.answers[uid, pid])]
        selected = request.GET.get("submission_id")
        answer = None
        if attempts or selected:
            answer = exam.submission_set.filter(
                user_id=uid, problem_id=pid, pk=selected or attempts[0]["id"]
            ).values("id", "code", "language").first()
            if not answer:
                return self.error("未找到该次提交")
        history = exam.grade_events.filter(student_id=uid, problem_id=pid).order_by("-revision")
        return self.success({"attempts": attempts, "answer": answer, "grade": row["problems"][pid],
                             "history": [event_data(e) for e in history], "revision": exam.grade_revision})

    @transaction.atomic
    def post(self, request):
        serializer = GradeActionSerializer(data=request.data)
        if not serializer.is_valid():
            return self.error("请检查考试、操作、分值和修改原因")
        data = serializer.validated_data
        exam = Exam.objects.select_for_update().filter(pk=data["exam_id"]).first()
        if not exam:
            return self.error("考试不存在")
        allowed = visible_students(request, exam)
        if allowed is None:
            return self.error("无权管理成绩")
        if exam.grade_revision != data["revision"]:
            return self.error("成绩已有变动，请刷新成绩单后重试")
        phase = exam.phase
        if phase in ("archived", "published", "running"):
            return self.error("仅最终截止后且未归档的考试可以操作")
        action = data["action"]
        reason = data.get("reason", "")
        fields = {}
        if action in ("publish", "withdraw"):
            if not _can_edit_exam(request.user, exam):
                return self.error("只有具备全部班级权限的出卷人或管理员可以公布或撤回成绩")
            if phase == "grading":
                return self.error("仍有提交等待判题或主观题待阅，暂不能操作")
            if (action == "publish") == (phase == "scored"):
                return self.error("成绩公布状态已变化，请刷新")
            exam.score_state = "released" if action == "publish" else "withdrawn"
        else:
            uid, pid = data.get("user_id"), data.get("problem_id")
            if uid not in allowed or not pid:
                return self.error("无权批阅该答卷")
            if phase == "scored":
                return self.error("请先撤回已公布的成绩")
            if action != "mark" and not reason:
                return self.error("请填写修改原因")
            results = ExamResults(exam, uid)
            row = results.score(uid)
            info = row["problems"].get(pid)
            if action == "mark":
                if not info or not info.get("manual") or not info["pending"]:
                    return self.error("只能给待阅主观题首次评分")
                reason = reason or "首次评分"
            elif not info or not info["submission_count"] or info["pending"]:
                return self.error("只能调整已提交且判题完成的题目")
            full = next(q.score for q in results.questions if q.problem_id == pid and q.paper_index in (0, row["paper_index"]))
            score = info["auto_score"] if action == "restore" else data.get("score")
            if score is None or score > full:
                return self.error(f"请输入 0 至 {full} 的整数分值")
            if action == "restore" and not info["adjusted"]:
                return self.error("该题尚未调分")
            if action == "adjust" and score in (info["score"], info["auto_score"]):
                return self.error("分值未变化，回到原判请使用恢复原分")
            if action == "mark":
                changed = results.participants[uid].answers.filter(
                    item__bank_id=-pid, answered=True, score__isnull=True).update(score=score)
                if changed != 1:
                    raise RuntimeError("主观题答卷状态异常")
            fields = dict(student_id=uid, problem_id=pid if pid > 0 else None, bank_id=-pid if pid < 0 else None,
                          auto_score=info["auto_score"], old_score=None if action == "mark" else info["score"],
                          new_score=score)
        exam.grade_revision += 1
        exam.save(update_fields=["grade_revision", "score_state"])
        exam.grade_events.create(revision=exam.grade_revision, actor=request.user, actor_name=request.user.username,
                                 action=action, reason=reason, **fields)
        return self.success({"revision": exam.grade_revision, "score_state": exam.score_state})
