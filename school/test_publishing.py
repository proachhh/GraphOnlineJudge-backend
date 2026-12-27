from datetime import timedelta
from unittest.mock import patch

from django.test import RequestFactory, TestCase, override_settings
from django.urls import resolve
from django.utils.timezone import now

from account.models import AdminType, User
from judge.dispatcher import JudgeDispatcher
from problem.models import Problem, ProblemTag
from submission.models import Submission
from .access import ai_restricted
from .models import Class, ClassMember, Exam, ExamPlan
from .serializers import CN_TZ


class ExamFixtures:
    @classmethod
    def setUpTestData(cls):
        cls.teacher = User.objects.create(username="teacher", admin_type=AdminType.TEACHER)
        cls.other = User.objects.create(username="other", admin_type=AdminType.TEACHER)
        cls.a = Class.objects.create(name="A", created_by=cls.teacher)
        cls.b = Class.objects.create(name="B", created_by=cls.teacher)
        cls.alice, cls.bob, cls.late, cls.assistant = [
            User.objects.create(username=u) for u in ("alice", "bob", "late", "assistant")]
        for group, user in [(cls.a, cls.alice), (cls.a, cls.bob), (cls.b, cls.alice)]:
            ClassMember.objects.create(class_field=group, user=user)
        ClassMember.objects.create(class_field=cls.b, user=cls.assistant, role="assistant")
        ClassMember.objects.create(class_field=cls.a, user=cls.late, status="pending")
        cls.problem = Problem.objects.create(
            _id="1024", title="求和", created_by=cls.teacher, description="原题", samples=[],
            languages=["C++"], template={}, test_case_id="original", test_case_score=[{}, {}],
            time_limit=1000, memory_limit=128, difficulty="Low", rule_type="ACM")
        cls.problem.tags.add(ProblemTag.objects.create(name="入门"))

    def call(self, path="plan", user=None, method="post", fail=False, **data):
        url = "/api/school/exam/" + (path + "/" if path else "")
        factory = RequestFactory()
        req = (factory.get(url, data) if method in ("get", "delete") else
               getattr(factory, method)(url, data, content_type="application/json"))
        req.method = method.upper()
        req.user, req.session = user or self.teacher, {"ip": "127.0.0.1"}
        response = resolve(url).func(req).data
        self.assertEqual(response["error"], "error" if fail else None, response)
        return response["data"]

    def draft(self, **options):
        form = dict(title="第一次考试", start_time=(now() + timedelta(hours=1)).isoformat(),
                    end_time=(now() + timedelta(hours=3)).isoformat(),
                    class_ids=[self.a.pk, self.b.pk], problems=[dict(problem_id=self.problem.pk, score=60)])
        return self.call(action="save", **{**form, **options})

    def publish(self, draft, **kwargs):
        return self.call(plan_id=draft["id"], revision=draft["revision"], action="publish",
                         roster_version=draft["roster_version"], **kwargs)

    def start_exam(self, **kwargs):
        d = self.draft(start_time=(now() - timedelta(minutes=1)).isoformat(), **kwargs)
        return Exam.objects.get(pk=self.publish(d)["exam_id"])


@override_settings(SCHOOL_ENABLED=True)
class PublishingTests(ExamFixtures, TestCase):
    def test_draft_privacy_and_conflicts(self):
        d = self.draft(start_time=None, problems=[])
        self.assertEqual(self.call("", method="get", class_id=self.a.id)[0]["phase"], "draft")
        self.assertEqual(self.call("", user=self.alice, method="get", class_id=self.a.id), [])
        self.call(method="get", id=d["id"], user=self.other, fail=True)
        self.publish(d, fail=True)
        self.draft(class_ids=[self.a.id, 9999], fail=True)
        self.draft(problems=[dict(problem_id=self.problem.id)] * 2, fail=True)
        d2 = self.draft(plan_id=d["id"], revision=1, start_time="2030-01-01T11:00",
                        end_time="2030-01-01T13:00")
        self.call(action="discard", plan_id=d["id"], revision=1, fail=True)
        self.assertEqual(d2["revision"], 2)
        self.assertFalse(Exam.objects.exists())
        self.call(action="discard", plan_id=d["id"], revision=2)
        self.assertFalse(ExamPlan.objects.exists())

    def test_bank_and_revalidate(self):
        self.call("bank", user=self.alice, method="get", fail=True)
        bank = self.call("bank", method="get", keyword="024", tag="入门", difficulty="Low")
        self.assertEqual(bank["total"], 1)
        self.assertNotIn("test_case_id", bank["results"][0])
        d = self.draft()
        Problem.objects.update(description="修改后")
        self.publish(d, fail=True)
        self.assertTrue(self.call(method="get", id=d["id"])["form"]["problems"][0]["changed"])
        Problem.objects.update(visible=False)
        self.publish(d, fail=True)
        self.assertIsNone(self.call(method="get", id=d["id"])["form"]["problems"][0]["question"])
        self.assertFalse(Exam.objects.exists())

    def test_publish_and_manage_roster(self):
        d = self.draft()
        self.assertEqual(len(d["roster"]), 2)
        ClassMember.objects.filter(user=self.late).update(status="active")
        self.publish(d, fail=True)
        d = self.call(method="get", id=d["id"])
        published = self.publish(d)
        self.publish(d, fail=True)
        eid = published["exam_id"]
        self.call("", method="put", id=eid, title="改名", fail=True)
        self.call("", method="delete", id=eid, fail=True)
        self.call("enter", method="get", user=self.alice, exam_id=eid, fail=True)
        self.call("score", method="get", user=self.other, exam_id=eid, fail=True)
        self.call("", user=self.bob, method="get", class_id=self.b.pk, fail=True)
        after = self.call(action="remove", user_id=self.late.id, plan_id=d["id"], revision=2)
        self.assertEqual(len(after["roster"]), 2)
        self.assertFalse(self.call("", method="get", user=self.late, class_id=self.a.id))
        self.call(action="add", user_id=self.late.id, plan_id=d["id"], revision=3)
        ClassMember.objects.filter(user=self.bob).update(status="removed")
        self.assertEqual(len(self.call("score", method="get", exam_id=eid)["rows"]), 3)
        self.assertEqual(Exam.objects.count(), 1)

    def test_snapshot_and_hidden_verdict(self):
        plan = self.publish(self.draft(start_time=(now()-timedelta(minutes=2)).isoformat(), disable_ai=True,
                                        show_verdict=False, allow_early_submit=True, max_submissions=1))
        eid = plan["exam_id"]
        Problem.objects.update(title="变更", visible=False, languages=["C"], test_case_id="changed")
        ClassMember.objects.filter(user=self.late).update(status="active")
        self.call("enter", method="get", user=self.late, exam_id=eid, fail=True)
        self.call(action="remove", plan_id=plan["id"], revision=2, user_id=self.alice.id, fail=True)
        info = self.call("enter", method="get", user=self.alice, exam_id=eid)
        self.assertTrue(ai_restricted(self.alice))
        self.assertEqual(info["problems"][0]["title"], "求和")
        q = self.call("problem", method="get", user=self.alice, exam_id=eid, problem_id=self.problem.id)
        self.assertEqual(q["exam_score"], 60)
        self.assertNotIn("test_case_id", q)
        args = dict(user=self.alice, exam_id=eid, problem_id=self.problem.id, code="  main()  ", language="C++")
        with patch("school.views.judge_task.send") as send, self.captureOnCommitCallbacks(execute=True):
            result = self.call("submit", **args)
        send.assert_called_once_with(result["submission_id"], self.problem.id)
        self.call("submit", fail=True, **args)
        Submission.objects.update(result=0, statistic_info={"score": 100})
        with patch("judge.dispatcher.DispatcherBase.__init__", return_value=None):
            task = JudgeDispatcher(result["submission_id"], self.problem.id)
        self.assertEqual(task.problem.test_case_id, "original")
        sub = self.call("submit", method="get", user=self.alice, exam_id=eid)[0]
        self.assertIsNone(sub["result"])
        self.assertEqual(sub["statistic_info"], {})
        self.call("finish", user=self.alice, exam_id=eid)
        self.assertFalse(ai_restricted(self.alice))
        self.call("enter", method="get", user=self.alice, exam_id=eid, fail=True)
        self.call("submit", fail=True, **args)

    def test_time_and_grading(self):
        start = (now()-timedelta(hours=2)).astimezone(CN_TZ).strftime("%Y-%m-%dT%H:%M")
        d = self.draft(start_time=start, end_time=(now()-timedelta(hours=1)).isoformat())
        self.publish(d, fail=True)
        d = self.draft(start_time=start, rule_type="OI", score_public_time=(now()+timedelta(hours=4)).isoformat())
        exam = Exam.objects.get(pk=self.publish(d)["exam_id"])
        self.assertEqual(exam.start_time.astimezone(CN_TZ).strftime("%Y-%m-%dT%H:%M"), start)
        self.call("enter", method="get", user=self.alice, exam_id=exam.pk)
        self.call("finish", user=self.alice, exam_id=exam.pk, fail=True)
        Submission.objects.create(exam=exam, user_id=self.alice.id, problem=self.problem, code="hello")
        exam.end_time = now()-timedelta(minutes=1)
        exam.save()
        self.assertEqual(exam.phase, "grading")
        Submission.objects.update(result=8, statistic_info={"score": 1})
        self.assertEqual(exam.phase, "ended")
        self.call(action="archive", plan_id=d["id"], revision=2, fail=True)
        exam.score_public_time = None
        exam.save()
        score = self.call("score", method="get", user=self.alice, exam_id=exam.pk)
        self.assertEqual(score["total_score"], 30)
        self.assertEqual(self.call(action="archive", plan_id=d["id"], revision=2)["phase"], "archived")

    def test_homework_and_multi_paper(self):
        d = self.draft(exam_type="homework", late_deadline=(now()+timedelta(hours=4)).isoformat(),
                       paper_count=2, problems=[dict(problem_id=self.problem.id, paper_index=i) for i in (1, 2)])
        exam = Exam.objects.get(pk=self.publish(d)["exam_id"])
        self.assertEqual(exam.can_submit_now(), (False, False))
        exam.start_time, exam.end_time = now()-timedelta(hours=2), now()-timedelta(hours=1)
        exam.save()
        self.assertEqual(exam.can_submit_now(), (True, True))
        self.assertFalse(exam.score_public())
        result = self.call("enter", method="get", user=self.alice, exam_id=exam.pk)
        self.assertEqual(len(result["problems"]), 1)
        self.assertTrue(result["is_late"])

    def test_legacy_random_and_rollback(self):
        data = dict(title="旧接口", start_time=now().isoformat(), end_time=(now()+timedelta(hours=1)).isoformat(),
                    class_ids=[self.a.id], random_rule={"paper_count": 2, "count": 1})
        self.call("", **{**data, "random_rule": {"count": 2}}, fail=True)
        self.assertFalse(Exam.objects.exists())
        self.assertFalse(ExamPlan.objects.exists())
        exam = Exam.objects.get(pk=self.call("", **data)["id"])
        self.assertEqual(exam.paper_count, 2)
        self.assertEqual(exam.exam_problems.count(), 2)

    def test_different_papers_and_rank(self):
        other = Problem.objects.get(pk=self.problem.id)
        other.pk, other._id = None, "2048"
        other.save()
        items = [{"problem_id": pid, "paper_index": n} for n, pid in enumerate((self.problem.id, other.id), 1)]
        d = self.draft(start_time=(now()-timedelta(minutes=2)).isoformat(), paper_count=2,
                       real_time_rank=True, problems=items)
        exam = Exam.objects.get(pk=self.publish(d)["exam_id"])
        exam.participations.create(user=self.alice, paper_index=2)
        exam.participations.create(user=self.bob, paper_index=1)
        Submission.objects.create(exam=exam, user_id=self.alice.id, problem=other, result=0)
        self.call("problem", method="get", user=self.alice, exam_id=exam.pk, problem_id=self.problem.id, fail=True)
        live = self.call("score", method="get", user=self.alice, exam_id=exam.id)
        self.assertEqual(live["rank"], 1)
        self.assertFalse(live["problems"])
        exam.end_time = now() - timedelta(seconds=1)
        exam.save()
        result = self.call("score", method="get", user=self.alice, exam_id=exam.id)
        self.assertEqual(result["total_score"], 100)
        self.assertEqual([q["_id"] for q in result["problems"]], ["2048"])
        url = "/api/school/exam/score/export/"
        req = RequestFactory().get(url, {"exam_id": exam.id})
        req.user = self.teacher
        csv = resolve(url).func(req).content.decode("utf-8-sig")
        self.assertIn("卷2 2048", csv)
        self.assertIn("2,100,,100,1", csv)

    def test_atomic_publish_and_stale_revision(self):
        d = self.draft()
        with patch("school.publishing.ExamQuestionSnapshot.objects.bulk_create",
                   side_effect=RuntimeError("rollback")):
            with patch("utils.api.api.logger.exception"):
                url = "/api/school/exam/plan/"
                req = RequestFactory().post(url, dict(action="publish", plan_id=d["id"], revision=1,
                                                      roster_version=d["roster_version"]), content_type="application/json")
                req.user = self.teacher
                self.assertEqual(resolve(url).func(req).data["error"], "server-error")
        self.assertFalse(Exam.objects.exists())
        self.assertIsNone(ExamPlan.objects.get(id=d["id"]).exam_id)
        self.publish(d)
        self.assertEqual(Exam.objects.count(), 1)

    def test_invalid_time_and_configuration(self):
        self.publish(self.draft(duration_minutes=500), fail=True)
        self.publish(self.draft(show_verdict=False, real_time_rank=True), fail=True)
        self.publish(self.draft(score_public_time=now().isoformat()), fail=True)
        self.publish(self.draft(late_deadline=(now()+timedelta(days=1)).isoformat()), fail=True)
        self.assertFalse(Exam.objects.exists())

    def test_daily_and_exam_dispatch_are_separate(self):
        plan = self.publish(self.draft(start_time=(now()-timedelta(minutes=1)).isoformat()))
        eid = plan["exam_id"]
        self.call("enter", method="get", user=self.alice, exam_id=eid)
        with patch("submission.signals.sync_submission_to_neo4j.send") as sync:
            sub = Submission.objects.create(exam_id=eid, user_id=self.alice.id, problem=self.problem,
                                            language="C++", code="int main(){}")
        sync.assert_not_called()
        with patch("judge.dispatcher.DispatcherBase.__init__", return_value=None), \
                patch("judge.dispatcher.SysOptions") as opts, patch("judge.dispatcher.ChooseJudgeServer") as chooser, \
                patch("judge.dispatcher.process_pending_task"):
            opts.languages = [{"name": "C++", "config": {}}]
            chooser.return_value.__enter__.return_value.service_url = "http://judge.invalid/"
            task = JudgeDispatcher(sub.id, self.problem.id)
            task._request = lambda *args, **kwargs: {"err": None, "data": [
                {"test_case": "1", "cpu_time": 4, "memory": 100, "result": 0}]}
            with patch.object(task, "update_problem_status") as update:
                task.judge()
                update.assert_not_called()
        sub.refresh_from_db()
        self.assertEqual(sub.result, 0)
        self.problem.refresh_from_db()
        self.assertEqual(self.problem.accepted_number, 0)
        req = RequestFactory().get("/api/submission/", {"id": sub.id})
        req.user = self.alice
        self.assertIsNotNone(resolve(req.path).func(req).data["error"])

    def test_exit_policy_and_legacy_fullscreen(self):
        for mode in ("allow", "block", "submit"):
            exam = self.start_exam(exit_policy=mode, allow_early_submit=False)
            args = dict(user=self.alice, exam_id=exam.pk)
            self.assertEqual(self.call("enter", **args)["exit_policy"], mode)
            self.call("finish", fail=True, **args)
            self.call("finish", exit=True, fail=mode != "submit", **args)
            state = self.call("session", method="get", **args)["state"]
            self.assertEqual(state, "submitted" if mode == "submit" else "active")
        from .publishing import options
        self.assertTrue(options(Exam(exam_type="exam"))["require_fullscreen"])
        self.assertFalse(options(Exam(exam_type="homework"))["require_fullscreen"])

    def test_fullscreen_before_entry_and_deadline(self):
        exam = self.start_exam(require_fullscreen=True, duration_minutes=20)
        args = dict(user=self.alice, exam_id=exam.pk)
        session = self.call("session", method="get", **args)
        self.assertEqual(session["state"], "ready")
        self.assertTrue(session["require_fullscreen"])
        self.call("enter", method="get", fail=True, **args)
        self.call("enter", fullscreen=False, fail=True, **args)
        self.assertFalse(exam.participations.exists())
        self.call("enter", fullscreen=True, **args)
        self.call("enter", fullscreen=True, **args)
        self.assertEqual(exam.participations.count(), 1)
        self.call("monitor", event_type="fullscreen_exit", **args)
        self.call("monitor", event_type="fullscreen_return", duration=8, **args)
        self.call("monitor", event_type="switch_screen", fail=True, **args)
        self.assertEqual(exam.monitor_logs.count(), 2)
        exam.end_time = now() + timedelta(minutes=3)
        exam.save()
        session = self.call("session", method="get", **args)
        self.assertTrue(0 < session["remain_seconds"] <= 180)
        exam.participations.update(first_enter_time=now()-timedelta(minutes=30))
        self.assertEqual(self.call("session", method="get", **args)["state"], "expired")
        self.call("problem", method="get", problem_id=self.problem.id, fail=True, **args)
        self.call("monitor", event_type="fullscreen_exit", fail=True, **args)
        self.call("draft", problem_id=self.problem.id, revision=0, language="C++", code="x", fail=True, **args)
        self.call("submit", problem_id=self.problem.id, language="C++", code="x", fail=True, **args)
        self.assertFalse(exam.submission_set.exists())

    def test_draft_isolation_conflicts_and_idempotent_submission(self):
        self.problem.languages = ["C++", "C"]
        self.problem.save()
        exam = self.start_exam(allow_early_submit=True, max_submissions=1)
        student = dict(user=self.alice, exam_id=exam.id)
        q = dict(problem_id=self.problem.id, **student)
        data = dict(language="C++", code="  draft\n", **q)
        self.call("draft", revision=0, fail=True, **data)
        self.call("enter", method="get", **student)
        self.call("draft", revision=0, language="Python", code="x", fail=True, **q)
        self.call("draft", revision=0, fail=True, **{**data, "problem_id": 123456})
        r = self.call("draft", revision=0, **data)
        self.assertEqual((r["code"], r["revision"]), ("  draft\n", 1))
        self.assertEqual(self.call("draft", revision=0, **data), r)
        self.call("draft", revision=0, language="C", code="other", **q)
        self.call("draft", revision=1, language="C", code="", **q)
        conflict = self.call("draft", revision=0, **{**data, "code": "outdated"})
        self.assertEqual(conflict["current"], r)
        self.assertEqual(len(self.call("problem", method="get", **q)["drafts"]), 2)
        self.call("enter", method="get", user=self.bob, exam_id=exam.id)
        self.assertFalse(self.call("problem", method="get", **{**q, "user": self.bob})["drafts"])
        with patch("school.views.judge_task.send") as send, self.captureOnCommitCallbacks(execute=True):
            first = self.call("submit", request_id="one-request", **data)
            self.assertEqual(first, self.call("submit", request_id="one-request", **data))
            self.call("submit", request_id="one-request", fail=True, **{**data, "code": "other"})
            self.call("submit", request_id="two-request", fail=True, **data)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(exam.submission_set.count(), 1)
        self.assertFalse(self.call("enter", method="get", **student)["pending_drafts"])
        self.call("finish", **student)
        self.call("finish", **student)
        self.assertEqual(self.call("session", method="get", **student)["state"], "submitted")
        self.call("draft", revision=1, fail=True, **data)
        self.call("submit", request_id="new-request", fail=True, **data)

    def test_delegated_publishing_and_joint_class_isolation(self):
        from .models import ClassGrant
        grant = ClassGrant.objects.create(teacher=self.other, classroom=self.b, status="approved",
                                          expires_at=now()+timedelta(days=1), reason="代课")
        exam = self.start_exam(anti_switch_screen=True)
        for u in (self.alice, self.bob):
            self.call("enter", method="get", user=u, exam_id=exam.id)
            self.call("monitor", user=u, exam_id=exam.id, event_type="switch_screen")
        args = dict(user=self.other, method="get", exam_id=exam.id)
        self.call("plan", method="get", user=self.other, id=exam.plan.pk, fail=True)
        rows = self.call("score", **args)["rows"]
        self.assertEqual([r["username"] for r in rows], [self.alice.username])
        self.call("score", class_id=self.a.id, fail=True, **args)
        self.assertEqual(len(self.call("monitor", **args)), 1)
        row, = self.call("", user=self.other, method="get", class_id=self.b.id)
        self.assertEqual((row["candidate_count"], row["participant_count"], row["class_ids"]), (1, 1, [self.b.id]))
        url = "/api/school/exam/score/export/"
        req = RequestFactory().get(url, {"exam_id": exam.id})
        req.user = self.other
        csv = resolve(url).func(req).content.decode()
        self.assertIn("alice", csv)
        self.assertNotIn("bob", csv)
        self.draft(user=self.other, fail=True)
        d = self.draft(user=self.other, class_ids=[self.b.id])
        published = self.publish(d, user=self.other)
        grant.expires_at = now() - timedelta(seconds=1)
        grant.save()
        self.call("plan", method="get", user=self.other, id=d["id"], fail=True)
        self.call("score", method="get", user=self.other, exam_id=published["exam_id"], fail=True)
        self.call("score", fail=True, **args)
        self.call("monitor", fail=True, **args)
        self.assertTrue(resolve(url).func(req).data["error"])
        self.draft(user=self.other, class_ids=[self.b.id], fail=True)
