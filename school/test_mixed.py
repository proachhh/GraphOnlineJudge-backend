import json
from datetime import timedelta
from unittest.mock import patch

from django.test import RequestFactory, TestCase, override_settings
from django.utils.timezone import now

from exercise.models import ExerciseSet, QuestionBank
from exercise.views import teacher_bank_question_create, teacher_bank_question_update
from judge.dispatcher import JudgeDispatcher
from problem.models import Problem
from problem.utils import build_problem_template
from .models import Exam
from .test_publishing import ExamFixtures


@override_settings(SCHOOL_ENABLED=True)
class MixedExams(ExamFixtures, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.items = []
        for kind, key in (("choice", "A"), ("multiple_choice", "A,C"), ("true_false", "B"),
                          ("fill_blank", '["Queue|FIFO","Stack"]'), ("short_answer", "先入先出")):
            item = QuestionBank.objects.create(
                created_by=cls.teacher, question_type=kind, correct_answer=key,
                content="___ 和 ___" if kind == "fill_blank" else kind,
                choices=[{"key": k, "text": "选项" + k, "is_answer": True}
                         for k in ("AB" if kind == "true_false" else "ABC")],
                grading_rule={"per_blank": True, "ignore_case": True}, explanation="仅考后可见")
            cls.items.append({"problem_id": -item.pk, "score": 10})
        cls.single, cls.multi, cls.tf, cls.fill, cls.essay = [q["problem_id"] for q in cls.items]

    def enter(self, exam, user=None, **kw):
        return self.call("enter", method="get", exam_id=exam.pk, user=user or self.alice, **kw)

    def close(self, exam):
        exam.end_time = now() - timedelta(seconds=1)
        exam.save(update_fields=["end_time"])

    def answer(self, exam, pid, value, revision=0, **kw):
        return self.call("draft", user=self.alice, exam_id=exam.pk, problem_id=pid, language="answer",
                         code=json.dumps(value), revision=revision, **kw)

    def test_mixed_order_freeze_scoring_and_solutions(self):
        items = [self.items[0], {"problem_id": self.problem.id, "score": 60, "explanation": "求和思路"},
                 *self.items[1:4]]
        exam = self.start_exam(problems=items, show_solutions=True, allow_early_submit=True, max_submissions=1)
        QuestionBank.objects.all().delete()
        info = self.enter(exam)
        self.assertEqual([i["problem_id"] for i in info["problems"]], [i["problem_id"] for i in items])
        params = dict(user=self.alice, exam_id=exam.id)
        problem = self.call("problem", method="get", problem_id=self.single, **params)
        for private in ("solution", "version", "is_answer", "explanation", "correct_answer"):
            self.assertNotIn(private, json.dumps(problem))
        self.assertNotIn("score", self.answer(exam, self.single, "A"))
        self.answer(exam, self.multi, ["C", "A"])
        self.answer(exam, self.tf, "A")
        self.answer(exam, self.fill, ["fifo", "wrong"])
        self.assertEqual(self.enter(exam)["my_submissions_used"], 0)
        self.assertIsNone(self.enter(exam)["problems"][0]["my_best_score"])
        self.assertNotIn("solutions", self.call("score", method="get", **params))
        self.call("finish", **params)
        self.answer(exam, self.tf, "B", 1, fail=True)
        self.close(exam)
        score = self.call("score", method="get", **params)
        self.assertEqual(score["total_score"], 25)
        self.assertEqual(score["solutions"][self.single]["solution"]["answer"], "A")
        self.assertEqual(score["solutions"][self.problem.pk]["solution"]["explanation"], "求和思路")
        self.assertNotIn("solutions", self.call("score", method="get", user=self.bob, exam_id=exam.id))

    def test_mark_adjust_restore_release_and_withdraw(self):
        exam = self.start_exam(problems=[self.items[-1]], manual_release=True, show_solutions=True)
        self.enter(exam)
        self.answer(exam, self.essay, "我的答案")
        common = dict(exam_id=exam.id, user_id=self.alice.id, problem_id=self.essay)
        self.call("review", method="get", fail=True, **common)
        self.close(exam)
        self.assertEqual(exam.phase, "grading")
        self.call("review", action="publish", revision=0, exam_id=exam.id, fail=True)
        self.call("review", method="get", user=self.other, fail=True, **common)
        detail = self.call("review", method="get", **common)
        self.assertEqual(detail["written"]["value"], "我的答案")
        self.assertTrue(detail["grade"]["pending"])
        self.call("review", action="mark", revision=0, score=11, fail=True, **common)
        self.call("review", action="mark", revision=0, score=0, **common)
        self.assertEqual(exam.phase, "ended")
        self.call("review", action="mark", revision=1, score=9, fail=True, **common)
        self.call("review", action="adjust", revision=1, score=8, reason="复核", **common)
        self.assertEqual(self.call("review", method="get", **common)["grade"]["score"], 8)
        self.call("review", action="restore", revision=2, reason="还原", **common)
        self.assertEqual(len(self.call("review", method="get", **common)["history"]), 3)
        self.call("review", action="publish", revision=3, exam_id=exam.id)
        def student_score():
            return self.call("score", method="get", exam_id=exam.id, user=self.alice)
        self.assertEqual(student_score()["total_score"], 0)
        self.assertIn("solutions", student_score())
        self.call("review", action="withdraw", revision=4, exam_id=exam.id)
        self.assertNotIn("solutions", student_score())

    def test_drafts_and_disjoint_papers(self):
        exam = self.start_exam(problems=[dict(q, paper_index=i) for i, q in enumerate(self.items[:2], 1)],
                               paper_count=2, show_solutions=True)
        self.enter(exam)
        exam.participations.update(paper_index=2)
        self.call("problem", method="get", exam_id=exam.id, user=self.alice, problem_id=self.single, fail=True)
        self.answer(exam, self.single, "A", fail=True)
        self.answer(exam, self.multi, ["A", "Z"], fail=True)
        self.answer(exam, self.multi, ["A", "A"], fail=True)
        self.answer(exam, self.multi, ["A"])
        self.assertTrue(self.answer(exam, self.multi, ["B"])["conflict"])
        self.assertFalse(self.answer(exam, self.multi, [], 1)["answered"])
        self.close(exam)
        self.answer(exam, self.multi, ["A", "C"], 2, fail=True)
        result = self.call("score", method="get", exam_id=exam.pk, user=self.alice)
        self.assertEqual(set(result["solutions"]), {self.multi})
        self.assertEqual(result["total_score"], 0)

    def test_makeup_is_independent_and_limited_to_original_students(self):
        exam = self.start_exam(problems=self.items)
        self.enter(exam)
        self.answer(exam, self.single, "A")
        args = dict(action="makeup", exam_id=exam.id, revision=0, class_id=self.a.id)
        self.call(user_ids=[self.bob.id], fail=True, **args)
        self.close(exam)
        self.call(user_ids=[self.late.id], fail=True, **args)
        self.call(user_ids=[self.bob.id], user=self.other, fail=True, **args)
        draft = self.call(user_ids=[self.bob.id], **args)
        self.assertEqual(draft["form"]["problems"], [])
        self.assertEqual([r["user_id"] for r in draft["roster"]], [self.bob.id])
        form = dict(draft["form"], problems=self.items[:1], start_time=(now()-timedelta(minutes=1)).isoformat(),
                    end_time=(now()+timedelta(hours=1)).isoformat())
        saved = self.call(action="save", plan_id=draft["id"], revision=draft["revision"], **form)
        makeup = Exam.objects.get(id=self.publish(saved)["exam_id"])
        self.enter(makeup, self.alice, fail=True)
        self.enter(makeup, self.bob)
        original = self.call("score", method="get", exam_id=exam.pk, user=self.alice)
        self.assertNotIn("solutions", original)
        self.assertEqual(original["total_score"], 10)

    def test_programming_templates_and_submission(self):
        def code_problem(kind, template):
            return Problem.objects.create(
                _id=kind, title=kind, created_by=self.teacher, description="模板题", samples=[],
                problem_type=kind, languages=["C++"], template={"C++": template}, test_case_id="demo",
                test_case_score=[{}], time_limit=1000, memory_limit=128, difficulty="Low", rule_type="ACM")
        fun = code_problem("function", build_problem_template("#include <cstdio>", "int f() {}", "int main(){}"))
        fill = code_problem("fill_blank", "int main(){return ___ + ___;}")
        exam = self.start_exam(problems=[{"problem_id": p.pk} for p in (fun, fill)])
        self.enter(exam)
        params = dict(exam_id=exam.id, user=self.alice)
        f = self.call("problem", method="get", problem_id=fun.id, **params)
        self.assertIn("int f()", f["template"]["C++"])
        self.assertIn("main", f["template_parts"]["C++"]["append"])
        fill.template = {"C++": "changed"}
        fill.save()
        self.call("submit", problem_id=fill.id, language="C++", code='["1",""]', fail=True, **params)
        args = dict(problem_id=fill.id, language="C++", code='["1","2"]', **params)
        self.call("draft", revision=0, **args)
        with patch("school.views.judge_task.send") as send, self.captureOnCommitCallbacks(execute=True):
            self.call("submit", **args)
            self.call("submit", problem_id=fun.id, code="int f(){return 0;}", language="C++", **params)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(exam.submission_set.get(problem_id=fill.id).code, "int main(){return 1 + 2;}")
        self.assertFalse(self.enter(exam)["pending_drafts"])
        # 判题仍使用发布时的完整函数外壳，编程填空只拼装一次。
        fun.template = {"C++": "changed"}
        fun.save()
        with patch("judge.dispatcher.DispatcherBase.__init__", return_value=None), \
                patch("judge.dispatcher.SysOptions") as opts, patch("judge.dispatcher.ChooseJudgeServer") as chooser, \
                patch("judge.dispatcher.process_pending_task"):
            opts.languages = [{"name": "C++", "config": {}}]
            chooser.return_value.__enter__.return_value.service_url = "http://judge.invalid/"
            for problem in (fun, fill):
                sub = exam.submission_set.get(problem_id=problem.pk)
                task = JudgeDispatcher(sub.pk, problem.pk)
                with patch.object(task, "_request", return_value={"err": None, "data": [
                        {"test_case": "1", "cpu_time": 1, "memory": 100, "result": 0}]}) as judge:
                    task.judge()
                source = judge.call_args.kwargs["data"]["src"]
                if problem == fun:
                    self.assertIn("#include <cstdio>", source)
                    self.assertIn("int main(){}", source)
                    self.assertIn(sub.code, source)
                else:
                    self.assertEqual(source, "int main(){return 1 + 2;}")

    def test_bank_filter_and_invalid_questions(self):
        self.call("bank", method="get", source="bank", user=self.alice, fail=True)
        bank = self.call("bank", method="get", source="bank", kind="multiple_choice")
        self.assertEqual(bank["results"][0]["id"], self.multi)
        self.assertEqual(bank["total"], 1)
        draft = self.draft(problems=self.items)
        QuestionBank.objects.filter(pk=-self.tf).update(correct_answer="Z")
        self.publish(draft, fail=True)
        self.call(action="save", title="错题", class_ids=[self.a.pk], problems=self.items, fail=True)

    def test_bank_rejects_bad_choices_and_protects_daily_exercises(self):
        question = QuestionBank.objects.get(pk=-self.single)
        daily = ExerciseSet.objects.create(created_by=self.teacher, title="练习", topic="算法")
        daily.questions.create(bank_question=question, content="题干")
        data = dict(question_type="multiple_choice", content="选择两项", choices=question.choices,
                    correct_answer="A,C")

        def request(method, key):
            req = RequestFactory().generic(method, "/", json.dumps(dict(data, correct_answer=key)),
                                           content_type="application/json")
            req.user = self.teacher
            return req

        self.assertEqual(teacher_bank_question_create(request("POST", "A")).status_code, 400)
        self.assertEqual(teacher_bank_question_create(request("POST", "A,C")).status_code, 200)
        self.assertEqual(teacher_bank_question_update(request("PUT", "A,C"), question.id).status_code, 400)
        self.assertEqual(daily.questions.get().question_type, "choice")

    def test_cleared_answer_is_not_pending_and_last_mark_unlocks_auto_release(self):
        exam = self.start_exam(problems=[self.items[-1]], show_solutions=True)
        self.enter(exam)
        self.enter(exam, self.bob)
        self.answer(exam, self.essay, "临时答案")
        self.answer(exam, self.essay, "", 1)
        self.call("draft", user=self.bob, exam_id=exam.id, problem_id=self.essay,
                  language="answer", code=json.dumps("另一位同学的答案"), revision=0)
        self.close(exam)
        self.assertFalse(exam.score_public())
        self.call("review", exam_id=exam.id, user_id=self.bob.id, problem_id=self.essay,
                  revision=0, action="mark", score=9)
        self.assertTrue(exam.score_public())
        score = self.call("score", method="get", exam_id=exam.id, user=self.alice)
        self.assertIsNone(score["solutions"][self.essay]["value"])
        self.assertEqual(score["total_score"], 0)
        self.assertNotIn("另一位同学的答案", json.dumps(score, ensure_ascii=False))
