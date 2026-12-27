"""统一计算考试、作业成绩。只读取本场编程提交与文字作答，不读代码草稿和日常做题记录。"""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP

from django.utils.timezone import now
from submission.models import JudgeStatus as Judge

from .grants import local_date
from .publishing import exam_members
from .models import ExamAnswer

PENDING = (Judge.PENDING, Judge.JUDGING)
STATES = {"absent": "缺考", "not_entered": "未入场", "working": "作答中",
          "submitted": "已交卷", "closed": "已封卷", "pending": "待判"}


class ExamResults:
    """按场次批量取数。成绩列表不读取源码，代码在阅卷时单独加载。"""
    def __init__(self, exam, user_id=None):
        self.exam = exam
        self.at = now()
        self.questions = list(exam.exam_problems.select_related("problem").only(
            "exam_id", "problem__title", "problem___id", "problem__total_score", "problem__problem_type", "paper_index", "score", "order"
        ).order_by("paper_index", "order", "pk"))
        self.snapshots = {s.problem_id: s for s in exam.snapshots.all()} if hasattr(exam, "plan") else {}
        participants = exam.participations.all()
        submissions = exam.submission_set.only("exam_id", "user_id", "problem_id", "result", "create_time", "statistic_info")
        changes = exam.grade_events.filter(student__isnull=False)
        if user_id is not None:
            participants = participants.filter(user_id=user_id)
            submissions = submissions.filter(user_id=user_id)
            changes = changes.filter(student_id=user_id)
        self.participants = {p.user_id: p for p in participants}
        self.written = {}
        if exam.has_written:
            self.questions.extend(exam.bank_items.defer("solution"))
            self.questions.sort(key=lambda q: (q.paper_index, q.order))
            answers = ExamAnswer.objects.filter(item__exam=exam, answered=True).select_related("item")
            if user_id is not None:
                answers = answers.filter(participation__user_id=user_id)
            for answer in answers.only("participation_id", "item__bank_id", "score", "correct", "updated_at"):
                self.written[answer.participation_id, -answer.item.bank_id] = answer
        self.answers = defaultdict(list)
        for sub in submissions.order_by("create_time", "pk"):
            self.answers[sub.user_id, sub.problem_id].append(sub)
        self.overrides = {}
        for uid, pid, bid, action, points in changes.exclude(action="mark").order_by("revision").values_list(
                "student_id", "problem_id", "bank_id", "action", "new_score"):
            pid = -bid if bid else pid
            if action == "restore":
                self.overrides.pop((uid, pid), None)
            else:
                self.overrides[uid, pid] = points

    def metadata(self, paper=None):
        items = []
        for ep in self.questions:
            if paper is not None and ep.paper_index not in (0, paper):
                continue
            if ep.problem_id < 0:
                items.append({"problem_id": ep.problem_id, "paper_index": ep.paper_index, "score": ep.score,
                              **{k: ep.content[k] for k in ("_id", "title", "problem_type", "bank_question")}})
                continue
            frozen = self.snapshots.get(ep.problem_id)
            items.append({"problem_id": ep.problem_id, "paper_index": ep.paper_index, "score": ep.score,
                          "problem_type": frozen.content["problem_type"] if frozen else ep.problem.problem_type,
                          "_id": frozen.content["_id"] if frozen else ep.problem._id,
                          "title": frozen.content["title"] if frozen else ep.problem.title})
        return items

    def points(self, ep, sub):
        if sub.result == Judge.ACCEPTED:
            return ep.score
        if self.exam.rule_type == "ACM" or sub.result in (*PENDING, Judge.SYSTEM_ERROR):
            return 0
        frozen = self.snapshots.get(ep.problem_id)
        full = (frozen.judge_config.get("total_score") if frozen else ep.problem.total_score) or 100
        raw = Decimal(str((sub.statistic_info or {}).get("score") or 0))
        scaled = ep.score * min(full, max(0, raw)) / Decimal(full)
        return int(scaled.quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    def is_late(self, sub):
        return self.exam.exam_type == "homework" and sub.create_time >= self.exam.end_time

    def written_score(self, uid, ep):
        key = uid, ep.problem_id
        answer = self.written.get((self.participants[uid].pk, ep.problem_id))
        # 不通过实时排名暴露正确答案。文字题在整场截止后统一纳入计分。
        sealed = self.at >= self.exam.deadline
        manual = ep.content["problem_type"] == "short_answer"
        base = answer.score if answer and sealed else 0
        points = self.overrides.get(key, base or 0)
        return {"score": points, "auto_score": base, "manual": manual, "pending": base is None,
                "adjusted": key in self.overrides, "submission_count": int(bool(answer)),
                "is_late": bool(answer and self.exam.exam_type == "homework" and answer.updated_at >= self.exam.end_time),
                "ac": bool(sealed and answer and (points == ep.score if manual else answer.correct)),
                "rank_offset": 0, "status": None}

    def question_score(self, uid, ep):
        if ep.problem_id < 0:
            return self.written_score(uid, ep)
        key = uid, ep.problem_id
        submissions = self.answers[key]
        info = {"status": None, "ac": False, "submission_count": len(submissions),
                "is_late": any(self.is_late(s) for s in submissions),
                "pending": any(s.result in PENDING for s in submissions),
                "first_ac_time": None, "error_count": 0, "rank_offset": 0,
                "auto_score": 0, "adjusted": key in self.overrides}
        if submissions:
            info["status"] = submissions[-1].result
            if self.exam.rule_type == "ACM":
                for sub in submissions:
                    if sub.result == Judge.ACCEPTED:
                        elapsed = max(0, int((sub.create_time - self.exam.start_time).total_seconds()))
                        info.update(ac=True, status=0, auto_score=ep.score, first_ac_time=local_date(sub.create_time),
                                    rank_offset=elapsed + info["error_count"] * 1200)
                        break
                    if sub.result not in (*PENDING, Judge.SYSTEM_ERROR):
                        info["error_count"] += 1
            else:
                best = max(submissions, key=lambda s: (self.points(ep, s), s.result == Judge.ACCEPTED))
                info.update(ac=best.result == Judge.ACCEPTED, status=best.result, auto_score=self.points(ep, best))
        info["score"] = self.overrides.get(key, info["auto_score"])
        return info

    def score(self, uid, submitted_at=None):
        participation = self.participants.get(uid)
        row = {"total_score": 0, "max_score": 0, "rank_time": 0, "rank": None, "problems": {},
               "submission_count": 0, "paper_index": participation.paper_index if participation else None,
               "has_participation": bool(participation), "is_late": False, "pending": False, "adjusted": False}
        if not participation:
            row["state"] = "absent" if self.at >= self.exam.base_deadline else "not_entered"
            return row
        participation.exam = self.exam
        row["state"] = "submitted" if submitted_at else ("closed" if self.at >= participation.deadline else "working")
        for ep in self.questions:
            if ep.paper_index not in (0, participation.paper_index):
                continue
            info = self.question_score(uid, ep)
            row["max_score"] += ep.score
            row["total_score"] += info["score"]
            row["rank_time"] += info["rank_offset"]
            if ep.problem_id > 0:
                row["submission_count"] += info["submission_count"]
            for key in ("is_late", "pending", "adjusted"):
                row[key] |= info[key]
            row["problems"][ep.problem_id] = info
        if row["pending"]:
            row["state"] = "pending"
        return row

    def ranked(self, allowed=None):
        members = {m.user_id: m for m in exam_members(self.exam) if allowed is None or m.user_id in allowed}
        rows = []
        for uid, member in members.items():
            rows.append({**self.score(uid, getattr(member, "submitted_at", None)), "user_id": uid,
                         "username": member.user.username, "student_id": member.student_id, "real_name": member.real_name})
        rows.sort(key=lambda r: (not r["has_participation"], r["pending"], -r["total_score"], r["rank_time"], r["user_id"]))
        if self.exam.exam_type != "homework":
            previous = None
            for position, row in enumerate(rows, 1):
                if not row["has_participation"] or row["pending"]:
                    break
                key = row["total_score"], row["rank_time"]
                if key != previous:
                    previous, rank = key, position
                row["rank"] = rank
        return rows


def percentage(numerator, denominator):
    return round(numerator * 100 / denominator, 1) if denominator else None


def statistics(rows, questions):
    """缺考、未入场、待判不纳入成绩统计。每道题按实际分卷人数分别计算。"""
    attended = [r for r in rows if r["has_participation"]]
    graded = [r for r in attended if not r["pending"] and r["max_score"]]
    scores = [r["total_score"] for r in graded]
    bands = [0] * 5
    for r in graded:
        rate = r["total_score"] * 100 // r["max_score"]
        bands[sum(rate >= x for x in (60, 70, 80, 90))] += 1
    details = []
    for item in questions:
        pid = item["problem_id"]
        entries = [r["problems"][pid] for r in graded if item["paper_index"] in (0, r["paper_index"])]
        passed = sum(d["ac"] for d in entries)
        details.append({**item, "count": len(entries), "passed": passed,
                        "attempted": sum(d["submission_count"] > 0 for d in entries),
                        "pass_rate": percentage(passed, len(entries)),
                        "score_rate": percentage(sum(d["score"] for d in entries), item["score"] * len(entries))})
    return {"count": len(rows), "attended": len(attended), "graded": len(graded),
            "absent": sum(r["state"] == "absent" for r in rows), "late": sum(r["is_late"] for r in rows),
            "pending": sum(r["pending"] for r in rows), "average": round(sum(scores) / len(scores), 1) if scores else None,
            "highest": max(scores, default=None), "pass_rate": percentage(len(scores) - bands[0], len(scores)),
            "bands": bands, "questions": details}
