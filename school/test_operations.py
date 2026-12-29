import json
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, RequestFactory, override_settings
from django.urls import resolve
from django.utils.timezone import now

from exercise.models import QuestionBank
from .access import ai_restricted
from .test_publishing import ExamFixtures


@override_settings(SCHOOL_ENABLED=True)
class OperationsTests(ExamFixtures, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.choices = []
        for i in range(4):
            q = QuestionBank.objects.create(created_by=cls.teacher, question_type="choice",
                content="测试题 " + str(i), correct_answer="B", topic="图论" if i < 2 else "队列",
                choices=[{"key": key, "text": "内容" + key} for key in "ABCD"])
            cls.choices.append({"problem_id": -q.id, "score": 10})

    def read(self, exam, path, user=None, **kw):
        return self.call(path, method="get", user=user, exam_id=exam.id, **kw)

    def write(self, exam, action, **kw):
        return self.call("live", action=action, exam_id=exam.id, user_id=self.alice.id,
                         reason="网络异常", **kw)

    def respond(self, exam, choice, student=None):
        return self.call("draft", user=student or self.alice, exam_id=exam.id, language="answer",
                         code=json.dumps(choice), revision=0, problem_id=self.choices[0]["problem_id"])

    def test_assembly_quotas_overlap_and_distribution(self):
        rule = dict(kind="choice", count=1, score=5, difficulty="Mid")
        args = dict(class_ids=[self.a.pk], paper_count=2, distinct=True,
                    quotas=[rule, dict(rule, topic="图论", score=15)])
        self.call("assemble", user=self.other, fail=True, **args)
        self.call("assemble", user=self.alice, fail=True, **args)
        items = self.call("assemble", **args)
        self.assertEqual(len({i["problem_id"] for i in items}), 4)
        for n in (1, 2):
            paper = [q for q in items if q["paper_index"] == n]
            self.assertEqual([q["score"] for q in paper], [5, 15])
            self.assertEqual(paper[1]["question"]["tags"], ["图论"])
        self.publish(self.draft(problems=items, paper_count=2))
        args["quotas"][0] = dict(rule, topic="图论")
        self.call("assemble", fail=True, **args)
        args["distinct"] = False
        self.assertEqual(len(self.call("assemble", **args)), 4)
        args["quotas"] = [dict(rule, kind="traditional", difficulty="Low", topic="入门")]
        self.assertNotIn("solution", self.call("assemble", **args)[0]["question"])
        args["quotas"][0]["count"] = 2
        self.call("assemble", fail=True, **args)

    def test_display_order_round_trip(self):
        exam = self.start_exam(problems=self.choices, shuffle_questions=True, shuffle_choices=True, show_solutions=True)
        first = self.read(exam, "enter", self.alice)["problems"]
        again = self.read(exam, "enter", self.alice)["problems"]
        self.assertEqual(first, again)
        pid = self.choices[0]["problem_id"]
        q = self.read(exam, "problem", self.alice, problem_id=pid)
        self.assertNotIn("solution", q)
        chosen = next(c["key"] for c in q["choices"] if c["text"] == "内容B")
        self.respond(exam, chosen)
        again = self.read(exam, "problem", self.alice, problem_id=pid)
        self.assertEqual(again["choices"], q["choices"])
        exam.end_time = now()-timedelta(seconds=1)
        exam.save()
        result = self.read(exam, "score", self.alice)
        self.assertEqual(result["total_score"], 10)
        self.assertEqual(result["solutions"][pid]["solution"]["answer"], chosen)
        self.assertEqual([i["problem_id"] for i in first], [i["problem_id"] for i in result["problems"]])
        review = self.read(exam, "review", user_id=self.alice.id, problem_id=pid)
        self.assertEqual(review["written"]["solution"]["answer"], chosen)
        self.assertEqual(review["written"]["value"], chosen)

    def test_multiple_choice_shuffle_preserves_grading_and_review(self):
        q = QuestionBank.objects.create(created_by=self.teacher, question_type="multiple_choice",
            content="选择两个正确项", correct_answer="A,C", topic="图论",
            choices=[{"key": key, "text": "内容" + key} for key in "ABCD"])
        exam = self.start_exam(problems=[{"problem_id": -q.id, "score": 20}],
                               shuffle_choices=True, show_solutions=True)
        self.read(exam, "enter", self.alice)
        shown = self.read(exam, "problem", self.alice, problem_id=-q.id)["choices"]
        selected = [o["key"] for o in reversed(shown) if o["text"] in ("内容A", "内容C")]
        self.call("draft", user=self.alice, exam_id=exam.id, language="answer",
                  code=json.dumps(selected), revision=0, problem_id=-q.id)
        exam.end_time = now() - timedelta(seconds=1)
        exam.save()
        result = self.read(exam, "score", self.alice)
        self.assertEqual(result["total_score"], 20)
        self.assertEqual(result["solutions"][-q.id]["question"]["choices"], shown)
        self.assertCountEqual(result["solutions"][-q.id]["solution"]["answer"], selected)
        self.assertEqual(exam.bank_items.get().solution["answer"], ["A", "C"])

    @patch("school.insights.neo4j_client.run_query", return_value=[])
    def test_knowledge_denominators_follow_assigned_paper(self, graph):
        exam = self.start_exam(paper_count=2, problems=[
            dict(self.choices[0], paper_index=1, score=20),
            dict(self.choices[2], paper_index=2), dict(self.choices[3], paper_index=2)])
        for user, paper in [(self.alice, 1), (self.bob, 2)]:
            self.read(exam, "enter", user)
            exam.participations.filter(user=user).update(paper_index=paper)
        self.respond(exam, "B")
        exam.end_time = now() - timedelta(seconds=1)
        exam.save()
        result = self.read(exam, "insights", class_id=self.a.id)
        self.assertEqual(result["average"], 50)
        self.assertEqual([(t["topic"], t["possible"], t["count"], t["rate"]) for t in result["topics"]],
                         [("队列", 20, 2, 0), ("图论", 20, 1, 100)])
        self.assertEqual(self.read(exam, "insights", class_id=self.b.id)["covered"], 1)
        self.assertEqual(len(self.read(exam, "insights", self.bob)["wrong"]), 2)

    def test_live_privacy_and_interventions(self):
        exam = self.start_exam(problems=self.choices[:2], allow_early_submit=True, anti_switch_screen=True)
        self.read(exam, "enter", self.alice)
        self.respond(exam, "B")
        self.call("monitor", user=self.alice, exam_id=exam.pk, event_type="switch_screen")
        self.read(exam, "live", self.other, fail=True)
        self.read(exam, "live", self.alice, fail=True)
        rows = self.read(exam, "live", class_id=self.b.id)["rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "online")
        self.assertEqual(rows[0]["answered"], 1)
        self.assertEqual(rows[0]["events"]["switch_screen"], 1)
        self.assertNotIn("score", rows[0])
        exam.participations.update(last_seen=now()-timedelta(seconds=70))
        self.assertEqual(self.read(exam, "live", class_id=self.b.id)["rows"][0]["state"], "offline")
        self.call("session", user=self.alice, exam_id=exam.id)
        self.assertEqual(self.read(exam, "live", class_id=self.b.id)["rows"][0]["state"], "online")
        self.call("finish", user=self.alice, exam_id=exam.id)
        self.write(exam, "extend", minutes=10, revision=0, fail=True)
        self.write(exam, "reopen", revision=0)
        self.write(exam, "note", revision=0, fail=True)
        self.write(exam, "note", revision=1)
        self.assertEqual(self.read(exam, "enter", self.alice)["problems"][0]["my_submission_count"], 1)
        self.assertEqual(exam.monitor_logs.count(), 3)

    def test_personal_duration_and_reopening_limits(self):
        exam = self.start_exam(duration_minutes=10, allow_early_submit=True)
        self.read(exam, "enter", self.alice)
        self.read(exam, "enter", self.bob)
        original = exam.participations.get(user=self.alice).deadline
        self.write(exam, "extend", revision=0, minutes=12)
        exam.refresh_from_db()
        self.assertIsNone(exam.extended_until)
        self.assertEqual(exam.participations.get(user=self.alice).deadline, original + timedelta(minutes=12))
        self.assertLessEqual(self.read(exam, "session", self.bob)["remain_seconds"], 600)
        self.call("finish", user=self.alice, exam_id=exam.id)
        exam.participations.filter(user=self.alice).update(
            first_enter_time=now() - timedelta(hours=1), extended_until=now() - timedelta(seconds=1))
        self.write(exam, "reopen", revision=1, fail=True)
        self.assertEqual(self.read(exam, "session", self.alice)["state"], "submitted")

    def test_individual_extension_after_normal_deadline(self):
        exam = self.start_exam(disable_ai=True)
        exam.end_time = now()+timedelta(minutes=2)
        exam.save()
        self.read(exam, "enter", self.alice)
        self.write(exam, "extend", revision=0, minutes=10, user=self.other, fail=True)
        self.write(exam, "extend", revision=0, minutes=10)
        self.write(exam, "extend", revision=0, minutes=10, fail=True)
        exam.refresh_from_db()
        self.assertEqual(exam.extended_until, exam.end_time+timedelta(minutes=10))
        exam.end_time = now()-timedelta(seconds=1)
        exam.save()
        self.assertTrue(ai_restricted(self.alice))
        self.assertFalse(exam.score_public())
        self.assertFalse(self.read(exam, "enter", self.alice)["is_late"])
        self.read(exam, "enter", self.bob, fail=True)
        self.assertFalse(exam.participations.filter(user=self.bob).exists())
        self.assertEqual(self.read(exam, "session", self.bob)["state"], "expired")
        self.call("review", action="publish", exam_id=exam.id, revision=0, fail=True)
        exam.extended_until = now()-timedelta(seconds=1)
        exam.save()
        exam.participations.update(extended_until=exam.extended_until)
        self.assertTrue(exam.score_public())
        self.write(exam, "extend", revision=1, minutes=10, fail=True)

    @patch("school.insights.neo4j_client.run_query")
    def test_knowledge_and_review_privacy(self, graph):
        graph.return_value = [{"topic": "图论", "prior": "入门"}]
        exam = self.start_exam(problems=self.choices[:1], manual_release=True)
        self.read(exam, "enter", self.alice)
        self.read(exam, "enter", self.bob)
        self.respond(exam, "A")
        self.respond(exam, "B", self.bob)
        self.read(exam, "insights", fail=True)
        exam.end_time = now()-timedelta(seconds=1)
        exam.save()
        self.read(exam, "insights", self.alice, fail=True)
        self.read(exam, "insights", self.other, fail=True)
        self.assertEqual(self.read(exam, "insights")["average"], 50)
        stats = self.read(exam, "insights", class_id=self.b.pk)
        self.assertEqual(stats["average"], 0)
        self.assertIsNone(stats["topics"][0]["prerequisites"][0]["rate"])
        self.call("review", action="publish", exam_id=exam.id, revision=0)
        result = self.read(exam, "insights", self.alice)
        self.assertEqual(result["suggestions"][0]["id"], self.problem.pk)
        self.assertEqual(len(result["wrong"]), 1)
        self.assertEqual(self.read(exam, "insights", self.bob)["wrong"], [])
        self.read(exam, "insights", self.bob, class_id=self.b.id, fail=True)
        self.call("review", action="withdraw", exam_id=exam.id, revision=1)
        self.read(exam, "insights", self.alice, fail=True)
        graph.side_effect = RuntimeError
        self.assertEqual(self.read(exam, "insights")["graph"], "unavailable")

    @patch("school.insights.neo4j_client.run_query", return_value=[])
    @patch("aiChat.utils.get_deepseek_client")
    def test_report_aggregate_only(self, client, graph):
        exam = self.start_exam(problems=self.choices[:1])
        self.read(exam, "enter", self.alice)
        self.respond(exam, "B")
        exam.end_time = now()-timedelta(seconds=1)
        exam.save()
        def report(user, fail=False):
            url = "/api/school/exam/insights/"
            req = RequestFactory().post(url+"?exam_id="+str(exam.pk), {}, content_type="application/json")
            req.user = user
            r = resolve(url).func(req).data
            self.assertEqual(r["error"], "error" if fail else None)
            return r["data"]
        report(self.alice, True)
        client.assert_not_called()
        generate = client.return_value.with_options.return_value.chat.completions.create
        generate.return_value.choices[0].message.content = "测试报告"
        self.assertEqual(report(self.teacher)["source"], "ai")
        prompt = generate.call_args.kwargs["messages"][1]["content"]
        self.assertNotIn("alice", prompt)
        self.assertNotIn("测试题", prompt)
        self.assertNotIn("内容B", prompt)
        generate.side_effect = RuntimeError("provider offline")
        self.assertEqual(report(self.teacher)["source"], "statistics")

    def test_homework_progress(self):
        task = self.start_exam(exam_type="homework", problems=self.choices[:2])
        self.read(task, "enter", self.alice)
        self.respond(task, "B")
        def homework(user, cid):
            url = "/api/school/class/homework/"
            req = RequestFactory().get(url, {"class_id": cid})
            req.user = user
            return resolve(url).func(req).data
        self.assertEqual(homework(self.other, self.b.id)["error"], "error")
        res = homework(self.teacher, self.b.id)["data"]
        self.assertEqual(len(res["students"]), 1)
        rows = homework(self.teacher, self.a.id)["data"]["students"]
        unstarted = next(r for r in rows if r["user_id"] == self.bob.id)["tasks"][task.id]
        self.assertEqual((unstarted["answered"], unstarted["total"]), (0, 2))
        self.assertEqual(res["tasks"][0]["started"], 1)
        self.assertEqual(res["tasks"][0]["done"], 0)
        self.assertIsNone(res["students"][0]["tasks"][task.id]["rate"])
        task.end_time = now()-timedelta(seconds=1)
        task.save()
        self.assertEqual(homework(self.teacher, self.b.id)["data"]["students"][0]["tasks"][task.id]["rate"], 50)

    def test_monitor_replay_timing_and_scope(self):
        from uuid import uuid4
        exam = self.start_exam(anti_switch_screen=True, allow_early_submit=True)
        entered = self.read(exam, "enter", self.alice)
        self.read(exam, "enter", self.bob)
        args = dict(exam_id=exam.id, user=self.alice, participation_id=entered["participation_id"],
                    event_id=str(uuid4()), occurred_at=now().isoformat())
        self.assertTrue(self.call("monitor", event_type="switch_screen", **args)["created"])
        self.assertFalse(self.call("monitor", event_type="switch_screen", **args)["created"])
        self.call("monitor", event_type="screen_return", duration=2, fail=True, **args)
        self.call("monitor", event_type="switch_screen", fail=True, **dict(args, user=self.bob))
        self.call("monitor", event_type="switch_screen", **dict(args, user=self.bob, participation_id=exam.participations.get(user=self.bob).pk))
        for event in ("screen_return", "connection_lost", "connection_restored"):
            self.call("monitor", event_type=event, duration=12, **dict(args, event_id=str(uuid4())))
        rows = self.read(exam, "live", class_id=self.b.pk)["rows"]
        self.assertEqual(rows[0]["events"], dict(switch_screen=1, screen_return=1,
                                                connection_lost=1, connection_restored=1))
        logs = self.read(exam, "monitor", class_id=self.b.pk)
        self.assertEqual(len(logs), 4)
        self.assertTrue(all(entry["occurred_at"] for entry in logs))
        self.assertEqual(next(e for e in logs if e["event_type"] == "screen_return")["duration"], 12)
        self.call("finish", exam_id=exam.pk, user=self.alice)
        self.call("monitor", event_type="connection_lost", fail=True, **dict(args, event_id=str(uuid4())))

    def test_monitor_does_not_refresh_heartbeat_or_bypass_settings(self):
        exam = self.start_exam(anti_switch_screen=False)
        self.read(exam, "enter", self.alice)
        args = dict(exam_id=exam.pk, user=self.alice)
        exam.participations.update(last_seen=now() - timedelta(seconds=65))
        self.call("monitor", event_type="screen_return", duration=1, fail=True, **args)
        self.call("monitor", event_type="connection_restored", duration=65, **args)
        self.assertEqual(self.read(exam, "live", class_id=self.b.pk)["rows"][0]["state"], "offline")
        self.call("session", **args)
        self.assertEqual(self.read(exam, "live", class_id=self.b.pk)["rows"][0]["state"], "online")

    def test_live_class_scope_attention_and_history(self):
        exam = self.start_exam(anti_switch_screen=True, allow_early_submit=True)
        for user in (self.alice, self.bob):
            self.read(exam, "enter", user)
            self.call("monitor", user=user, exam_id=exam.pk, event_type="connection_lost")
        self.call("monitor", user=self.alice, exam_id=exam.pk, event_type="switch_screen")
        self.call("monitor", user=self.alice, exam_id=exam.pk, event_type="screen_return", duration=9)
        self.call("finish", user=self.alice, exam_id=exam.pk)
        board = self.read(exam, "live")
        self.assertEqual(len(board["rows"]), 2)
        alice, bob = sorted(board["rows"], key=lambda r: r["username"])
        self.assertCountEqual(alice["class_ids"], [self.a.pk, self.b.pk])
        self.assertEqual(alice["attention_count"], 1)
        self.assertTrue(alice["last_alert"] and alice["entered_at"] and alice["submitted_at"])
        self.assertEqual(bob["attention_count"], 0)
        self.assertIsNone(bob["last_alert"])
        scoped = self.read(exam, "live", class_id=self.b.pk)
        self.assertTrue(scoped["can_expand"])
        self.assertFalse(board["can_expand"])
        self.assertEqual(scoped["classes"], [{"id": self.b.pk, "name": self.b.name}])
        self.assertEqual(scoped["rows"][0]["class_ids"], [self.b.pk])
        self.assertEqual(len(scoped["rows"]), 1)
        for user in (self.other, self.alice):
            self.read(exam, "monitor", user, user_id=self.alice.pk, fail=True)
        self.read(exam, "monitor", class_id=self.b.pk, user_id=self.bob.pk, fail=True)
        self.read(exam, "monitor", class_id=self.b.pk, user_id="bad", fail=True)
        log = self.read(exam, "monitor", class_id=self.b.pk, user_id=self.alice.pk)
        self.assertEqual(len(log["events"]), 3)
        self.assertEqual(log["events"][0]["duration"], 9)
        self.assertIsNone(log["before"])

    def test_monitor_pagination_during_live_updates(self):
        from .models import ExamMonitorLog
        exam = self.start_exam()
        ExamMonitorLog.objects.bulk_create([ExamMonitorLog(exam=exam, user=self.alice, event_type="note")
                                            for _ in range(54)])
        exam.monitor_logs.update(create_time=now())
        first = self.read(exam, "monitor", user_id=self.alice.pk)
        self.assertEqual(len(first["events"]), 50)
        exam.monitor_logs.create(user=self.alice, event_type="note")
        second = self.read(exam, "monitor", user_id=self.alice.pk, before=first["before"])
        self.assertIsNone(second["before"])
        self.assertEqual(len({e["id"] for e in first["events"] + second["events"]}), 54)
        self.read(exam, "monitor", user_id=self.bob.pk, before=first["before"], fail=True)

    def test_pause_resume_and_force_submit(self):
        exam = self.start_exam(problems=self.choices[:2], allow_early_submit=True)
        self.read(exam, "enter", self.alice)
        self.respond(exam, "B")
        original = exam.participations.get().deadline
        self.write(exam, "pause", revision=0, user=self.other, fail=True)
        self.write(exam, "pause", revision=0)
        self.write(exam, "pause", revision=1, fail=True)
        self.assertEqual(self.call("session", user=self.alice, exam_id=exam.pk)["state"], "paused")
        self.assertEqual(self.read(exam, "session", self.alice)["state"], "paused")
        self.read(exam, "enter", self.alice, fail=True)
        self.read(exam, "problem", self.alice, problem_id=self.choices[0]["problem_id"], fail=True)
        self.call("finish", user=self.alice, exam_id=exam.pk, fail=True)
        self.call("draft", user=self.alice, exam_id=exam.pk, language="answer", revision=1,
                  problem_id=self.choices[0]["problem_id"], code=json.dumps("C"), fail=True)
        self.write(exam, "resume", revision=0, fail=True)
        self.write(exam, "resume", revision=1)
        self.assertEqual(exam.participations.get().deadline, original)
        self.assertEqual(self.read(exam, "session", self.alice)["state"], "active")
        self.write(exam, "pause", revision=2)
        self.write(exam, "force_submit", revision=3, fail=True)
        self.write(exam, "force_submit", revision=3, confirm=True)
        self.write(exam, "force_submit", revision=3, confirm=True, fail=True)
        session = self.read(exam, "session", self.alice)
        self.assertTrue(session["forced"])
        self.assertEqual(session["state"], "submitted")
        self.assertEqual(exam.participations.get().answers.get().value, "B")
        self.read(exam, "enter", self.alice, fail=True)
        self.write(exam, "reopen", revision=4)
        self.read(exam, "enter", self.alice)
        self.call("finish", user=self.alice, exam_id=exam.pk)
        self.assertFalse(self.read(exam, "session", self.alice)["forced"])

    def test_notice_scope_confirmation_and_privacy(self):
        exam = self.start_exam(allow_early_submit=True)
        for user in (self.alice, self.bob):
            self.read(exam, "enter", user)
        self.write(exam, "note", revision=0)
        self.write(exam, "warn", revision=1)
        self.write(exam, "warn", revision=1, fail=True)
        self.write(exam, "pause", revision=2)
        payload = dict(exam_id=exam.id, action="broadcast", audience="all", reason="还剩十分钟")
        self.call("live", **payload, user=self.other, fail=True)
        self.call("live", **payload, user=self.alice, fail=True)
        self.call("live", **dict(payload, audience=str(self.b.pk)), fail=True)
        self.assertEqual(self.call("live", **payload)["sent"], 2)
        alice = self.read(exam, "session", self.alice)["notices"]
        self.assertEqual([x["kind"] for x in alice], ["warn", "broadcast"])
        self.assertEqual(alice[0]["message"], "网络异常")
        self.assertNotIn("detail", alice[0])
        bob = self.call("session", user=self.bob, exam_id=exam.pk, ack_id=alice[0]["id"])
        self.assertEqual(len(bob["notices"]), 1)
        self.assertEqual(self.read(exam, "session", self.alice)["notices"], alice)
        for i in range(2):
            result = self.call("session", user=self.alice, exam_id=exam.pk, ack_id=alice[0]["id"])
            self.assertEqual(result["notices"], alice[1:])
        live = self.read(exam, "live", class_id=self.b.pk)["rows"][0]
        self.assertEqual(live["state"], "paused")
        self.assertEqual(live["pending_notices"], 1)
        self.assertTrue(exam.monitor_logs.get(event_type="warn").acknowledged_at)
        self.call("finish", user=self.bob, exam_id=exam.pk)
        self.assertEqual(self.call("live", **payload)["sent"], 1)

    def test_paused_programming_and_expired_candidate(self):
        exam = self.start_exam(duration_minutes=10)
        self.read(exam, "enter", self.alice)
        self.write(exam, "pause", revision=0)
        code = dict(user=self.alice, exam_id=exam.pk, problem_id=self.problem.pk, language="C++", code="int main(){}")
        self.call("draft", **code, revision=0, fail=True)
        self.call("submit", **code, fail=True)
        self.assertFalse(exam.submission_set.exists())
        exam.participations.update(first_enter_time=now() - timedelta(minutes=12))
        self.assertEqual(self.read(exam, "session", self.alice)["state"], "expired")
        self.call("live", action="broadcast", exam_id=exam.pk, audience="all", reason="广播", fail=True)
        self.write(exam, "resume", revision=1, fail=True)
        self.write(exam, "force_submit", revision=1, confirm=True, fail=True)
        self.write(exam, "extend", revision=1, minutes=3)
        self.write(exam, "resume", revision=2)
        self.assertEqual(self.read(exam, "session", self.alice)["state"], "active")
