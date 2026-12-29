from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils.timezone import now

from account.models import AdminType, User
from school.models import Class, ClassGrant, ClassMember
from school.test_publishing import ExamFixtures
from submission.models import JudgeStatus, Submission
from .models import ExerciseSet, ExerciseSubmission


@override_settings(SCHOOL_ENABLED=True, SCHOOL_PILOT_USERS=set())
class TeacherScopeTests(ExamFixtures, TestCase):
    path = "/api/exercise/teacher/"

    def setUp(self):
        self.client.force_login(self.teacher)
        self.foreign = Class.objects.create(name="外班", created_by=self.other)
        ClassMember.objects.create(class_field=self.foreign, user=self.late)
        self.own = ExerciseSet.objects.create(title="课堂练习", topic="数组", created_by=self.teacher)
        outside = ExerciseSet.objects.create(title="其他课程", topic="树", created_by=self.other)
        for group, student, score in [(self.own, self.alice, 83), (self.own, self.late, 42),
                                      (outside, self.alice, 20), (self.own, self.assistant, 5)]:
            ExerciseSubmission.objects.create(exercise_set=group, user=student, total_score=score, status="graded")

    def get(self, path):
        return self.client.get(self.path + path).json()

    def test_consistent_scope_across_reports_and_submissions(self):
        rows = self.get("students/")["data"]
        self.assertEqual([r["id"] for r in rows], [self.alice.pk, self.bob.pk])
        self.assertEqual((rows[0]["exercise_count"], rows[0]["avg_score"]), (1, 83))
        self.assertNotIn("email", rows[0])
        self.assertEqual(self.get(f"students/{self.alice.pk}/report/")["exercise_count"], 1)
        self.assertEqual(self.get("sets/")["data"][0]["submission_count"], 1)
        records = self.get(f"sets/{self.own.pk}/submissions/")["data"]
        self.assertEqual([r["user_id"] for r in records], [self.alice.pk])
        self.assertEqual({c["id"] for c in self.get("students/")["classes"]}, {self.a.pk, self.b.pk})
        self.assertNotIn("real_name", rows[0])

    def test_class_roster_filter(self):
        ClassMember.objects.filter(class_field=self.b, user=self.alice).update(real_name="小明", student_id="B01")
        data = self.get(f"students/?class_id={self.b.pk}")["data"]
        self.assertEqual([(r["id"], r["real_name"], r["student_id"]) for r in data], [(self.alice.pk, "小明", "B01")])
        for value in ("", "abc", "9"*100, self.foreign.pk):
            self.assertEqual(self.client.get(self.path + f"students/?class_id={value}").status_code, 404)
        self.client.force_login(User.objects.create(username="admin2", admin_type=AdminType.ADMIN))
        self.assertEqual(self.get(f"students/?class_id={self.foreign.pk}")["data"][0]["id"], self.late.pk)
        Class.objects.filter(pk=self.foreign.pk).update(status="archived")
        self.assertEqual(self.client.get(self.path + f"students/?class_id={self.foreign.pk}").status_code, 404)

    def test_grant_expiry_and_revocation(self):
        path = self.path + f"students/{self.late.pk}/"
        grant = ClassGrant.objects.create(classroom=self.foreign, teacher=self.teacher,
                                          status="approved", expires_at=now()+timedelta(days=1))
        self.assertEqual(self.client.get(path+"report/").status_code, 200)
        roster = self.path + f"students/?class_id={self.foreign.pk}"
        self.assertEqual(self.client.get(roster).json()["data"][0]["id"], self.late.pk)
        for state, days in [("approved", -1), ("revoked", 1), ("pending", 1)]:
            ClassGrant.objects.filter(pk=grant.pk).update(status=state, expires_at=now()+timedelta(days=days))
            self.assertEqual(self.client.get(roster).status_code, 404)
            self.assertEqual(self.client.get(path+"report/").status_code, 404)
            self.assertEqual(self.client.post(path+"ai-analysis/").status_code, 404)
        self.client.force_login(User.objects.create(username="admin", admin_type=AdminType.ADMIN))
        self.assertEqual(self.client.get(path+"report/").status_code, 200)

    def test_code_comparison_excludes_other_classes(self):
        for student in (self.alice, self.late):
            Submission.objects.create(problem=self.problem, user_id=student.pk, username=student.username,
                                      code="int main() { return 0; }", language="C++", result=JudgeStatus.ACCEPTED)
        self.assertEqual(self.get("code-check/?problem_id=1024")["checked"], 0)
        ClassMember.objects.filter(class_field=self.a, user=self.late).update(status="active")
        self.assertTrue(self.get("code-check/?problem_id=1024")["data"])

    @override_settings(SCHOOL_ENABLED=False)
    def test_school_disabled(self):
        self.assertEqual(self.get("students/")["data"], [])
