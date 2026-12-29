"""多连接验收。各线程独立连接 PostgreSQL，队列投递只计数，不占用业务 Worker。"""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from math import ceil
from threading import Barrier
from time import perf_counter
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.db import connection, connections
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import resolve
from django.utils.timezone import now

from account.models import AdminType, User
from submission.models import JudgeStatus
from .models import ClassMember, ExamDraft
from .test_publishing import ExamFixtures


@skipUnless(connection.vendor == "postgresql", "并发验收依赖 PostgreSQL 行锁")
@override_settings(SCHOOL_ENABLED=True)
class ConcurrentExamTests(ExamFixtures, TransactionTestCase):
    def setUp(self):
        type(self).setUpTestData()
        dispatch = patch("school.views.judge_task.send")
        self.send = dispatch.start()
        self.addCleanup(dispatch.stop)

    def race(self, count, request):
        ready = Barrier(count, timeout=25)

        def worker(index):
            try:
                with connection.cursor() as cur:
                    cur.execute("SET statement_timeout = '20s'")
                ready.wait()
                return request(index)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=count) as pool:
            return list(pool.map(worker, range(count)))

    @staticmethod
    def post(user, path, **body):
        url = "/api/school/" + path + "/"
        req = RequestFactory().post(url, body, content_type="application/json")
        req.user, req.session = user, {"ip": "127.0.0.1"}
        return resolve(url).func(req).data

    def test_repeated_join_and_publish(self):
        new = User.objects.create(username="new_member")
        results = self.race(6, lambda _: self.post(new, "class/member", invite_code=self.a.invite_code))
        self.assertEqual(sum(r["error"] is None for r in results), 1)
        self.assertEqual(self.a.members.filter(user=new, status="active").count(), 1)
        draft = self.draft()
        results = self.race(4, lambda _: self.post(
            self.teacher, "exam/plan", plan_id=draft["id"], revision=draft["revision"],
            action="publish", roster_version=draft["roster_version"]))
        self.assertEqual(sum(r["error"] is None for r in results), 1)
        self.assertEqual(self.a.class_exams.count(), 1)

    def test_same_student_retry_and_submission_limit(self):
        exam = self.start_exam(max_submissions=2)
        entries = self.race(5, lambda _: self.post(self.alice, "exam/enter", exam_id=exam.pk))
        self.assertTrue(all(r["error"] is None for r in entries), entries)
        self.assertEqual(exam.participations.count(), 1)

        def submit(token):
            return self.post(self.alice, "exam/submit", exam_id=exam.pk, problem_id=self.problem.pk,
                             language="C++", code="int main(){}", request_id=token)

        retries = self.race(8, lambda _: submit("same-request"))
        self.assertTrue(all(r["error"] is None for r in retries), retries)
        self.assertEqual(len({r["data"]["submission_id"] for r in retries}), 1)
        results = self.race(8, lambda i: submit("different-%d" % i))
        self.assertEqual(sum(r["error"] is None for r in results), 1)
        self.assertTrue(all("最大提交次数" in r["data"] for r in results if r["error"]))
        self.assertEqual(exam.submission_set.count(), 2)
        self.assertEqual(self.send.call_count, 2)

    def test_concurrent_drafts_and_finish(self):
        exam = self.start_exam(allow_early_submit=True)
        self.call("enter", user=self.alice, exam_id=exam.pk)
        base = dict(exam_id=exam.pk, language="C++", problem_id=self.problem.pk)
        writes = self.race(6, lambda i: self.post(self.alice, "exam/draft", revision=0, code=str(i), **base))
        self.assertTrue(all(r["error"] is None for r in writes))
        self.assertEqual(sum(bool(r["data"].get("conflict")) for r in writes), 5)
        saved = ExamDraft.objects.get(participation__exam=exam)
        self.assertEqual(saved.revision, 1)
        for r in writes:
            self.assertEqual(r["data"].get("current", r["data"])["code"], saved.code)

        def finish_or_submit(i):
            if i % 2:
                return self.post(self.alice, "exam/finish", exam_id=exam.pk)
            return self.post(self.alice, "exam/submit", request_id="finish-race", code="int main(){}", **base)

        results = self.race(6, finish_or_submit)
        self.assertTrue(all(r["error"] is None for r in results[1::2]))
        self.assertIsNotNone(exam.candidates.get(user=self.alice).submitted_at)
        self.assertLessEqual(exam.submission_set.count(), 1)
        self.assertEqual(self.send.call_count, exam.submission_set.count())
        self.call("submit", fail=True, user=self.alice, code="int main(){}", request_id="after-finish", **base)
        self.call("draft", fail=True, user=self.alice, code="new", revision=1, **base)

    def test_instructors_cannot_both_extend_same_revision(self):
        exam = self.start_exam()
        self.call("enter", user=self.alice, exam_id=exam.pk)
        results = self.race(5, lambda i: self.post(
            self.teacher, "exam/live", exam_id=exam.pk, user_id=self.alice.pk,
            action="extend", revision=0, minutes=5, reason="设备更换 %d" % i))
        self.assertEqual(sum(r["error"] is None for r in results), 1)
        self.assertEqual(exam.participations.get(user=self.alice).deadline, exam.end_time + timedelta(minutes=5))
        self.assertEqual(exam.monitor_logs.filter(event_type="extend").count(), 1)

    def test_teacher_pause_and_force_submit_cannot_both_apply(self):
        exam = self.start_exam()
        self.call("enter", user=self.alice, exam_id=exam.pk)
        results = self.race(2, lambda i: self.post(
            self.teacher, "exam/live", exam_id=exam.pk, user_id=self.alice.pk, confirm=True,
            action=("pause", "force_submit")[i], revision=0, reason="现场核实"))
        self.assertEqual(sum(r["error"] is None for r in results), 1)
        self.assertEqual(exam.monitor_logs.count(), 1)
        self.assertEqual(exam.participations.get().action_revision, 1)
        self.assertIn(self.call("session", exam_id=exam.pk, user=self.alice)["state"], ("submitted", "paused"))

    def test_concurrent_exam_lifecycle(self):
        count = int(os.environ.get("OJ_EXAM_TEST_USERS", "16"))
        self.assertIn(count, (16, 50, 100, 200))
        users = [User.objects.create(username="exam_%02d" % i) for i in range(count)]
        ClassMember.objects.bulk_create([ClassMember(user=user, class_field=self.a) for user in users])
        exam = self.start_exam(allow_early_submit=True, anti_switch_screen=True,
                               max_submissions=1, show_verdict=False)
        # 每个阶段都等待全部考生就绪，计时不包含等待其他线程的时间。
        ready = Barrier(count, timeout=30)

        def work(i):
            timings = {}

            def step(path, **data):
                ready.wait()
                start = perf_counter()
                result = self.call(path, user=users[i], exam_id=exam.pk, **data)
                timings[path] = (perf_counter() - start) * 1000
                return result

            try:
                item = dict(problem_id=self.problem.id, language="C++", code="int main(){return %d;}" % i)
                step("enter")
                step("session")
                step("monitor", event_type="switch_screen", event_id=str(uuid4()))
                step("draft", revision=0, **item)
                sid = step("submit", request_id="same-across-accounts", **item)["submission_id"]
                step("finish")
                return sid, timings
            except Exception:
                ready.abort()
                raise

        ids, timings = zip(*self.race(count, work))
        if count > 16:
            for path in timings[0]:
                values = sorted(t[path] for t in timings)
                print(count, path, "p50/p95/max ms:", *[round(values[ceil(count * q) - 1]) for q in (.5, .95, 1)])
        self.assertEqual(exam.participations.count(), count)
        self.assertEqual(exam.monitor_logs.filter(event_type="switch_screen").count(), count)
        self.assertEqual(ExamDraft.objects.filter(participation__exam=exam).count(), count)
        self.assertEqual(len(set(ids)), len(users))
        self.assertEqual(self.send.call_count, len(users))
        self.assertEqual(exam.candidates.filter(submitted_at__isnull=False).count(), len(users))
        self.assertEqual(exam.submission_set.count(), len(users))
        for i, sid in enumerate(ids):
            sub = exam.submission_set.get(id=sid)
            self.assertEqual(sub.user_id, users[i].pk)
            self.assertEqual(sub.code, "int main(){return %d;}" % i)
            self.assertIsNone(self.call("submit", method="get", exam_id=exam.id, user=users[i])[0]["result"])
        exam.end_time = now() - timedelta(seconds=1)
        exam.save()
        self.assertFalse(exam.score_public())
        exam.submission_set.update(result=JudgeStatus.ACCEPTED)
        self.assertTrue(exam.score_public())
        stats = self.call("score", method="get", exam_id=exam.pk, class_id=self.a.pk)["stats"]
        self.assertEqual((stats["attended"], stats["graded"], stats["average"]), (count, count, 60))


@override_settings(SCHOOL_ENABLED=True, SCHOOL_PILOT_USERS=set())
class SessionAcceptanceTests(ExamFixtures, TestCase):
    """通过 Django 会话和中间件验证班级范围、成绩撤权与考中 AI 限制。"""

    def signed_in(self, user):
        client = Client()
        client.force_login(user)
        return client

    def test_proctor_broadcast_requires_explicit_scope(self):
        exam = self.start_exam()
        for student in (self.alice, self.bob):
            self.call("enter", user=student, exam_id=exam.pk)
        url = f"/api/school/exam/live/?class_id={self.b.pk}"
        teacher = self.signed_in(self.teacher)
        def send(**data):
            return teacher.post(url, dict(exam_id=exam.pk, reason="注意时间", **data),
                                content_type="application/json").json()
        self.assertTrue(send(action="broadcast", audience="all")["error"])
        self.assertTrue(send(action="warn", user_id=self.bob.pk, revision=0)["error"])
        self.assertEqual(send(action="broadcast", audience=str(self.b.pk))["data"]["sent"], 1)
        self.assertEqual(exam.monitor_logs.get().user_id, self.alice.pk)

    def test_grant_scope_survives_neither_revocation_nor_cross_class_export(self):
        exam = self.start_exam()
        delegated = self.signed_in(self.other)
        admin = self.signed_in(User.objects.create(username="admin", admin_type=AdminType.ADMIN))
        manager = self.signed_in(User.objects.create(username="root", admin_type=AdminType.SUPER_ADMIN))
        grant = "/api/school/class/grant/"
        url = "/api/school/exam/score/export/"
        scope = {"exam_id": exam.pk, "class_id": self.b.pk}
        apply = delegated.post(grant, {"class_id": self.b.pk, "reason": "课程代管",
            "until": (now() + timedelta(days=3)).date().isoformat()}, content_type="application/json").json()
        self.assertIsNone(apply["error"], apply)
        grant_id = apply["data"]["id"]
        self.assertTrue(delegated.get(url, scope).json()["error"])
        approve = admin.put(grant, {"id": grant_id, "action": "approve"}, content_type="application/json").json()
        self.assertIsNone(approve["error"], approve)
        export = delegated.get(url, scope)
        self.assertTrue(export["Content-Type"].startswith("text/csv"))
        self.assertIn("alice", export.content.decode())
        self.assertNotIn("bob", export.content.decode())
        self.assertTrue(delegated.get(url, dict(scope, class_id=self.a.pk)).json()["error"])
        self.assertEqual(len(delegated.get("/api/school/exam/live/", scope).json()["data"]["rows"]), 1)
        revoked = manager.put(grant, {"id": grant_id, "action": "revoke", "note": "课程结束"},
                              content_type="application/json").json()
        self.assertIsNone(revoked["error"], revoked)
        for path in ("score", "score/export", "live", "monitor"):
            self.assertTrue(delegated.get("/api/school/exam/" + path + "/", scope).json()["error"])

    def test_anonymous_and_pilot_boundary(self):
        path = "/api/school/class/"
        self.assertEqual(self.client.get(path).json()["error"], "login-required")
        alice = self.signed_in(self.alice)
        bob = self.signed_in(self.bob)
        with self.settings(SCHOOL_ENABLED=False, SCHOOL_PILOT_USERS={str(self.alice.id)}):
            self.assertEqual(bob.get(path).json()["error"], "permission-denied")
            self.assertEqual(len(alice.get(path).json()["data"]), 2)
            self.assertEqual(bob.get("/api/school/exam/session/", {"exam_id": 1}).json()["error"],
                             "permission-denied")

    def test_active_exam_ai_policy_and_early_finish(self):
        exam = self.start_exam(disable_ai=True, allow_early_submit=True, require_fullscreen=True)
        student = self.signed_in(self.alice)
        args = {"exam_id": exam.pk}
        entry = "/api/school/exam/enter/"
        self.assertTrue(student.post(entry, args, content_type="application/json").json()["error"])
        self.assertFalse(exam.participations.exists())
        self.assertIsNone(student.post(entry, dict(args, fullscreen=True),
                                       content_type="application/json").json()["error"])
        for path in ("/api/agent/chat/", "/api/spark/chat/"):
            response = student.post(path, {}, content_type="application/json")
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json()["error"], "permission-denied")
        self.assertIsNone(student.post("/api/school/exam/finish/", args,
                                       content_type="application/json").json()["error"])
        self.assertEqual(student.get("/api/school/exam/session/", args).json()["data"]["state"], "submitted")
        self.assertTrue(student.post(entry, dict(args, fullscreen=True),
                                     content_type="application/json").json()["error"])
