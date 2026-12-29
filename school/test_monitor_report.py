import csv
from datetime import timedelta
from io import StringIO

from django.test import Client, TestCase, override_settings
from django.utils.timezone import now

from .models import ExamMonitorLog
from .test_publishing import ExamFixtures


@override_settings(SCHOOL_ENABLED=True)
class MonitorReportTests(ExamFixtures, TestCase):
    path = "/api/school/exam/monitor/report/"

    def setUp(self):
        self.exam = self.start_exam(anti_switch_screen=True)
        self.client = Client()
        self.client.force_login(self.teacher)
        for user in (self.alice, self.bob):
            self.call("enter", user=user, exam_id=self.exam.id)
        self.exam.monitor_logs.create(user=self.alice, event_type="switch_screen")
        self.exam.monitor_logs.create(user=self.alice, event_type="screen_return", duration=17)
        self.exam.monitor_logs.create(user=self.alice, event_type="fullscreen_exit")
        self.exam.monitor_logs.create(user=self.bob, event_type="connection_lost")
        self.query = {"exam_id": self.exam.pk, "class_id": self.b.pk}

    def review(self, **kw):
        data = dict(exam_id=self.exam.pk, user_id=self.alice.pk, previous="", result="review_follow", reason="核对情况")
        return self.client.post(self.path + "?class_id=" + str(self.b.pk),
                                {**data, **kw}, content_type="application/json").json()

    def test_report_scope_and_durations(self):
        result = self.call("monitor/report", method="get", exam_id=self.exam.pk)
        self.assertFalse(result["can_review"])
        self.assertEqual(len(result["rows"]), 2)
        alice, bob = sorted(result["rows"], key=lambda r: r["username"])
        self.assertEqual(alice["review_state"], "pending")
        self.assertEqual(alice["durations"], {"screen_return": {"total": 17, "longest": 17, "count": 1}})
        self.assertEqual(bob["review_state"], "none")
        self.assertNotIn("score", alice)
        scoped = self.client.get(self.path, self.query)
        self.assertIn("no-store", scoped["Cache-Control"])
        self.assertEqual([r["class_ids"] for r in scoped.json()["data"]["rows"]], [[self.b.pk]])
        for user in (self.alice, self.other, self.assistant):
            self.client.force_login(user)
            for kind in ("summary", "events", ""):
                self.assertTrue(self.client.get(self.path, dict(self.query, export=kind)).json()["error"])
            self.assertTrue(self.review()["error"])

    def test_history_is_append_only_and_never_changes_grades(self):
        self.assertTrue(self.review()["error"])
        self.exam.end_time = now() - timedelta(minutes=1)
        self.exam.extended_until = now() + timedelta(minutes=1)
        self.exam.save()
        self.assertTrue(self.review()["error"])
        self.exam.extended_until = None
        self.exam.save()
        before = self.call("score", method="get", exam_id=self.exam.pk)["rows"]
        self.assertTrue(self.review(user_id=self.bob.pk)["error"])
        self.assertTrue(self.review(reason="   ")["error"])
        self.assertTrue(self.review(result="force_submit")["error"])
        first = self.review()["data"]["id"]
        self.assertTrue(self.review()["error"])
        self.assertIsNone(self.review(previous=first, result="review_clear", reason="现场已核实")["error"])
        row = self.client.get(self.path, self.query).json()["data"]["rows"][0]
        self.assertEqual(row["review_state"], "review_clear")
        self.assertEqual(row["review"]["detail"], "teacher · 现场已核实")
        self.assertEqual(self.exam.monitor_logs.filter(event_type__startswith="review_").count(), 2)
        self.assertEqual(before, self.call("score", method="get", exam_id=self.exam.pk)["rows"])
        self.exam.plan.archived_at = now()
        self.exam.plan.save()
        self.assertTrue(self.review(previous=row["review"]["id"])["error"])

    def test_paged_events_and_complete_csv(self):
        ExamMonitorLog.objects.bulk_create([ExamMonitorLog(exam=self.exam, user=self.alice, event_type="note",
                                                         detail="=unsafe") for _ in range(505)])
        ids = []
        params = dict(self.query, paged=1, event_type="note")
        while True:
            page = self.call("monitor", method="get", **params)
            ids.extend(e["id"] for e in page["events"])
            if not page["before"]:
                break
            params["before"] = page["before"]
        self.assertEqual(len(set(ids)), 505)
        for kind, count in (("summary", 1), ("events", 508)):
            file = self.client.get(self.path, dict(self.query, export=kind))
            self.assertIn("text/csv", file["Content-Type"])
            rows = list(csv.reader(StringIO(file.content.decode("utf-8-sig"))))
            self.assertEqual(len(rows), count + 1)
            self.assertTrue(all(r[4] == "alice" and r[1] == self.b.name for r in rows[1:]))
            if kind == "events":
                self.assertEqual(rows[-1][-1], "'=unsafe")
