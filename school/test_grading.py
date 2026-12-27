import csv
import io
from datetime import timedelta

from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve
from django.utils.timezone import now

from account.models import User
from problem.models import Problem
from submission.models import Submission
from .models import ClassGrant, ClassMember, ExamParticipation
from .test_publishing import ExamFixtures


@override_settings(SCHOOL_ENABLED=True)
class GradingTests(ExamFixtures, TestCase):
    def sheet(self, exam, **params):
        return self.call("score", method="get", exam_id=exam.id, **params)

    def action(self, exam, action, revision, **params):
        return self.call("review", action=action, exam_id=exam.id, revision=revision, **params)

    def close(self, exam):
        exam.end_time = now() - timedelta(seconds=1)
        exam.save(update_fields=["end_time"])

    def answer(self, exam, user, result, **kwargs):
        exam.participations.get_or_create(user=user)
        return Submission.objects.create(exam=exam, problem=self.problem, user_id=user.pk, result=result, **kwargs)

    def export(self, exam):
        path = "/api/school/exam/score/export/"
        request = RequestFactory().get(path, {"exam_id": exam.id})
        request.user = self.teacher
        content = resolve(path).func(request).content.decode("utf-8-sig")
        return list(csv.reader(io.StringIO(content)))

    def test_adjust_restore_and_publication_lifecycle(self):
        exam = self.start_exam(manual_release=True, show_verdict=False)
        sub = self.answer(exam, self.alice, -1, code="a < b", language="C++")
        obj = dict(user_id=self.alice.pk, problem_id=self.problem.pk)
        edit = dict(**obj, score=38, reason="部分步骤正确")
        self.action(exam, "adjust", 0, fail=True, **edit)
        self.action(exam, "publish", 0, fail=True)
        self.close(exam)
        self.assertFalse(exam.score_public())
        for bad in ({"score": 61}, {"score": -1}, {"score": 1.2}, {"reason": "   "},
                    {"user_id": self.bob.id}, {"problem_id": 9999}):
            self.action(exam, "adjust", 0, fail=True, **{**edit, **bad})
        self.action(exam, "adjust", 0, **edit)
        self.action(exam, "publish", 0, fail=True)
        sheet = self.sheet(exam)
        stats = sheet["stats"]
        self.assertEqual(stats["bands"], [0, 1, 0, 0, 0])
        self.assertEqual(stats["pass_rate"], 100)
        self.assertEqual(stats["questions"][0]["pass_rate"], 0)
        self.assertEqual(stats["questions"][0]["score_rate"], 63.3)
        self.assertEqual((stats["absent"], stats["average"]), (1, 38))
        self.assertIsNone(sheet["rows"][1]["rank"])
        self.assertNotIn("total_score", self.sheet(exam, user=self.alice))
        self.action(exam, "publish", 1)
        self.action(exam, "adjust", 2, fail=True, **edit)
        mine = self.sheet(exam, user=self.alice)
        self.assertEqual((mine["total_score"], mine["rank"]), (38, 1))
        self.assertNotIn("部分步骤正确", str(mine))
        self.assertEqual(self.sheet(exam, user=self.bob)["state"], "absent")
        self.assertIsNone(self.sheet(exam, user=self.bob)["total_score"])
        self.assertEqual(self.call("", method="get", user=self.alice, class_id=self.a.pk)[0]["my_score"], 38)
        csv_rows = self.export(exam)
        self.assertEqual(csv_rows[1][5:8], ["38", "38", "1"])
        self.assertEqual((csv_rows[2][0], csv_rows[2][5], csv_rows[2][8]), ("", "", "缺考"))
        path = "/api/school/class/dashboard/"
        req = RequestFactory().get(path, {"class_id": self.a.pk})
        req.user = self.teacher
        self.assertEqual(resolve(path).func(req).data["data"]["exams"][0]["avg_score"], 38)
        self.action(exam, "withdraw", 2)
        self.assertNotIn("total_score", self.sheet(exam, user=self.alice))
        self.assertIsNone(self.call("", method="get", user=self.alice, class_id=self.a.pk)[0]["my_score"])
        self.assertIsNone(self.call("submit", method="get", user=self.alice, exam_id=exam.pk)[0]["result"])
        self.action(exam, "restore", 3, reason="复核原判", **obj)
        review = self.call("review", method="get", exam_id=exam.pk, **obj)
        self.assertEqual([h["new_score"] for h in review["history"]], [0, 38])
        self.assertEqual(review["history"][0]["actor"], self.teacher.username)
        self.assertFalse(review["grade"]["adjusted"])
        sub.refresh_from_db()
        self.assertEqual((sub.result, sub.code), (-1, "a < b"))
        self.action(exam, "publish", 4)
        self.assertEqual(self.sheet(exam, user=self.alice)["total_score"], 0)
        self.call(action="archive", plan_id=exam.plan.id, revision=exam.plan.revision)
        self.action(exam, "withdraw", 5, fail=True)
        self.assertEqual(exam.grade_events.count(), 5)

    def test_acm_penalty_pending_and_ties(self):
        exam = self.start_exam()
        for n, result in enumerate((5, -1, 0, -1, 0)):
            sub = self.answer(exam, self.alice, result)
            Submission.objects.filter(pk=sub.pk).update(create_time=exam.start_time+timedelta(seconds=n+1))
        pending = self.answer(exam, self.bob, 7)
        self.close(exam)
        sheet = self.sheet(exam)
        self.assertEqual(sheet["phase"], "grading")
        self.assertEqual(sheet["rows"][0]["rank_time"], 1203)
        self.assertEqual(sheet["stats"]["graded"], 1)
        self.assertEqual(sheet["stats"]["pending"], 1)
        self.assertIsNone(sheet["rows"][1]["rank"])
        self.action(exam, "publish", 0, fail=True)
        self.action(exam, "adjust", 0, user_id=self.bob.id, problem_id=self.problem.id, score=50, reason="待判", fail=True)
        Submission.objects.filter(pk=pending.pk).update(result=0, create_time=exam.start_time+timedelta(seconds=3))
        self.assertEqual(self.sheet(exam)["rows"][0]["username"], self.bob.username)
        self.assertEqual(self.sheet(exam, class_id=self.a.pk, user=self.alice)["rank"], 2)
        self.assertEqual(self.sheet(exam, class_id=self.b.pk, user=self.alice)["rank"], 1)
        self.sheet(exam, class_id=self.b.pk, user=self.bob, fail=True)
        Submission.objects.filter(exam=exam, result=-1).delete()
        self.assertEqual([r["rank"] for r in self.sheet(exam)["rows"]], [1, 1])
        self.action(exam, "withdraw", 0)
        self.assertFalse(self.sheet(exam, user=self.alice)["score_public"])

    def test_oi_frozen_score_late_submission_and_separate_papers(self):
        exam = self.start_exam(rule_type="OI", exam_type="homework", paper_count=2,
                               late_deadline=(now()+timedelta(hours=5)).isoformat(),
                               problems=[dict(problem_id=self.problem.id, paper_index=i, score=55) for i in (1, 2)])
        exam.start_time, exam.end_time = now()-timedelta(hours=2), now()-timedelta(hours=1)
        exam.save()
        self.problem.total_score = 100
        self.problem.save()
        exam.participations.create(user=self.alice, paper_index=2)
        exam.participations.create(user=self.bob, paper_index=1)
        good = self.answer(exam, self.alice, 8, statistic_info={"score": 1})
        Submission.objects.filter(pk=good.pk).update(create_time=exam.start_time)
        self.answer(exam, self.alice, -1)
        self.action(exam, "publish", 0, fail=True)
        exam.late_deadline = now()-timedelta(seconds=1)
        exam.save()
        sheet = self.sheet(exam)
        self.assertEqual(sheet["stats"]["late"], 1)
        self.assertEqual([r["count"] for r in sheet["stats"]["questions"]], [1, 1])
        self.assertEqual([r["score_rate"] for r in sheet["stats"]["questions"]], [0, 50.9])
        self.assertEqual(self.export(exam)[1][5:8], ["28", "", "28"])
        self.assertEqual(self.sheet(exam, user=self.alice)["total_score"], 28)
        self.assertIsNone(sheet["rows"][0]["rank"])

    def test_review_scope_and_isolated_source(self):
        grant = ClassGrant.objects.create(teacher=self.other, classroom=self.b, status="approved",
                                          expires_at=now()+timedelta(days=1), reason="代课")
        exam = self.start_exam(manual_release=True)
        first = self.answer(exam, self.alice, -1, code="first", info={"secret": "test"})
        self.answer(exam, self.alice, 0, code="second")
        bob = self.answer(exam, self.bob, 0, code="private")
        daily = Submission(user_id=self.alice.pk, problem=self.problem, result=0, code="daily")
        Submission.objects.bulk_create([daily])
        self.close(exam)
        obj = dict(problem_id=self.problem.id, user_id=self.alice.id)
        args = dict(method="get", exam_id=exam.id, **obj)
        self.call("review", user=self.alice, fail=True, **args)
        self.call("review", user=self.assistant, fail=True, **args)
        self.call("review", user=self.other, fail=True, **{**args, "user_id": self.bob.id})
        self.call("review", user=self.teacher, fail=True, **{**args, "user_id": self.bob.id, "class_id": self.b.id})
        for sub in (daily, bob):
            self.call("review", user=self.other, submission_id=sub.pk, fail=True, **args)
        review = self.call("review", user=self.other, submission_id=first.pk, **args)
        self.assertEqual(len(review["attempts"]), 2)
        self.assertEqual(review["answer"]["code"], "first")
        self.assertNotIn("secret", str(review))
        self.assertNotIn("second", str(self.sheet(exam, user=self.other)))
        self.action(exam, "publish", 0, user=self.other, fail=True)
        self.action(exam, "adjust", 0, user=self.other, score=33, reason="复核", **obj)
        grant.status = "revoked"
        grant.save()
        self.call("review", user=self.other, fail=True, **args)
        self.action(exam, "restore", 1, user=self.other, reason="撤权后", fail=True, **obj)

    def test_scheduled_and_manual_modes(self):
        future = now() + timedelta(hours=6)
        self.publish(self.draft(manual_release=True, score_public_time=future.isoformat()), fail=True)
        exam = self.start_exam(score_public_time=future.isoformat())
        self.close(exam)
        self.assertFalse(self.sheet(exam)["score_public"])
        self.assertIsNone(self.sheet(exam)["stats"]["average"])
        self.action(exam, "publish", 0)
        self.assertTrue(self.sheet(exam)["score_public"])
        self.action(exam, "withdraw", 1)
        exam.score_public_time = now()-timedelta(seconds=1)
        exam.save(update_fields=["score_public_time"])
        self.assertFalse(self.sheet(exam)["score_public"])

    def test_batch_queries_for_fifty_students(self):
        users = [self.alice, self.bob] + [User.objects.create(username=f"learner{i}") for i in range(48)]
        ClassMember.objects.bulk_create([ClassMember(class_field=self.a, user=u) for u in users[2:]])
        items = []
        for i in range(4):
            p = Problem.objects.get(pk=self.problem.pk)
            p.pk, p._id = None, str(3000+i)
            p.save()
            items.append({"problem_id": p.id, "score": 25})
        exam = self.start_exam(problems=items)
        ExamParticipation.objects.bulk_create([ExamParticipation(exam=exam, user=u) for u in users])
        Submission.objects.bulk_create([Submission(exam=exam, user_id=u.pk, result=0, problem_id=q["problem_id"])
                                        for u in users for q in items])
        self.close(exam)
        with CaptureQueriesContext(connection) as queries:
            data = self.sheet(exam)
        self.assertLessEqual(len(queries), 16)
        self.assertEqual((len(data["rows"]), data["stats"]["average"]), (50, 100))
        self.assertEqual(len(self.export(exam)), 51)
