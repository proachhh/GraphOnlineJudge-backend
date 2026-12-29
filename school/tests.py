from datetime import timedelta

from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, TestCase, override_settings
from django.urls import resolve
from django.utils.timezone import now

from account.models import AdminType, User, UserProfile
from .models import Class, ClassMember, Exam, ExamClass, ExamParticipation


@override_settings(SCHOOL_ENABLED=True, SCHOOL_PILOT_USERS=set())
class ClassFlowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.teacher = User.objects.create(username="teacher", admin_type=AdminType.TEACHER)
        cls.other = User.objects.create(username="other", admin_type=AdminType.TEACHER)
        cls.alice = User.objects.create(username="alice")
        cls.bob = User.objects.create(username="bob")
        cls.both = User.objects.create(username="both")
        UserProfile.objects.create(user=cls.alice, student_id="2026001", real_name="小明")
        cls.a = Class.objects.create(name="A 班", created_by=cls.teacher, join_method="approval")
        cls.b = Class.objects.create(name="B 班", created_by=cls.teacher)

    def call(self, user, path="class", method="get", *, fail=False, **data):
        url = "/api/school/" + path + "/"
        factory = RequestFactory()
        if method in ("get", "delete"):
            request = factory.get(url, data)
            request.method = method.upper()
        else:
            request = getattr(factory, method)(url, data, content_type="application/json")
        request.user = user
        response = resolve(url).func(request).data
        if fail:
            self.assertIn(response["error"], ("error", "permission-denied", "login-required"), response)
        else:
            self.assertIsNone(response["error"], response)
        return response["data"]

    def join(self, user, group, **options):
        return self.call(user, "class/member", "post", invite_code=group.invite_code, **options)

    def act(self, group, member, action, user=None, **options):
        return self.call(user or self.teacher, "class/member", "put", class_id=group.pk,
                         member_id=member["id"], action=action, **options)

    def test_manager_and_legacy_creator_counts(self):
        self.call(self.alice, method="post", name="学生建班", fail=True)
        new = self.call(self.teacher, method="post", name="程序设计", semester="秋季")
        self.assertTrue(new["invite_code"])
        self.assertEqual(self.call(self.teacher)[0]["member_count"], 0)
        ClassMember.objects.create(class_field=self.a, user=self.teacher, role="assistant")
        self.join(self.alice, self.a)
        self.act(self.a, self.join(self.both, self.a), "approve")
        card = self.call(self.teacher, "class/detail", id=self.a.pk)
        self.assertEqual((card["member_count"], card["assistant_count"], card["pending_count"]), (1, 0, 1))
        self.assertEqual(len(self.call(self.teacher, "class/member", class_id=self.a.pk)), 1)
        self.call(self.other, "class/detail", "put", id=self.a.pk, name="修改", fail=True)
        self.call(self.other, "class/member", class_id=self.a.pk, fail=True)
        self.assertEqual(self.call(self.other), [])

    def test_review_reapply_withdraw_and_remove(self):
        pending = self.join(self.alice, self.a)
        self.assertEqual(self.call(self.alice)[0]["membership_status"], "pending")
        self.call(self.alice, "class/detail", id=self.a.pk, fail=True)
        self.join(self.alice, self.a, fail=True)
        self.act(self.a, pending, "reject")
        self.assertEqual(self.call(self.alice)[0]["membership_status"], "rejected")
        self.assertEqual(self.join(self.alice, self.a)["id"], pending["id"])
        self.call(self.alice, "class/member", "delete", class_id=self.a.pk)
        self.assertEqual(self.call(self.alice), [])
        member = self.join(self.alice, self.b)
        self.assertEqual(member["status"], "active")
        self.assertNotIn("invite_code", self.call(self.alice)[0])
        self.call(self.alice, "class/member", class_id=self.b.pk, fail=True)
        self.act(self.b, member, "reject", fail=True)
        self.act(self.b, member, "remove")
        self.assertEqual(self.call(self.alice)[0]["membership_status"], "removed")
        self.call(self.alice, "class/detail", id=self.b.pk, fail=True)
        self.assertEqual(self.join(self.alice, self.b)["status"], "pending")
        self.act(self.b, member, "approve")
        self.call(self.alice, "class/member", "delete", class_id=self.b.pk)
        self.assertEqual(self.call(self.alice), [])

    def test_assistant_can_review_only(self):
        assistant = self.join(self.alice, self.a)
        self.act(self.a, assistant, "set_assistant", fail=True)
        self.act(self.a, assistant, "approve")
        self.act(self.a, assistant, "set_assistant")
        info = self.call(self.alice, "class/detail", id=self.a.pk)
        self.assertEqual((info["role"], info["assistant_count"], info["member_count"]), ("assistant", 1, 0))
        self.assertTrue(info["can_review"])
        self.assertNotIn("invite_code", info)
        student = self.join(self.bob, self.a)
        self.act(self.a, student, "approve", self.alice)
        self.act(self.a, student, "approve", self.alice, fail=True)
        self.assertEqual(len(self.call(self.alice, "class/member", class_id=self.a.pk)), 2)
        for action in ("remove", "set_assistant", "set_student", "update_info"):
            self.act(self.a, student, action, self.alice, fail=True)
        self.call(self.alice, "class/member", "delete", class_id=self.a.pk, fail=True)
        self.call(self.alice, "class/detail", "delete", id=self.a.pk, fail=True)
        self.act(self.a, assistant, "set_student")
        self.call(self.alice, "class/member", class_id=self.a.pk, fail=True)

    def test_withdraw_after_approval_does_not_quit(self):
        student = self.join(self.alice, self.a)
        self.act(self.a, student, "approve")
        self.call(self.alice, "class/member", "delete", class_id=self.a.pk, expected_status="pending", fail=True)
        self.assertEqual(self.call(self.alice)[0]["membership_status"], "active")
        self.assertEqual(self.call(self.teacher, "class/dashboard", class_id=self.a.pk)["member_count"], 1)
        self.call(self.alice, "class/dashboard", class_id=self.a.pk, fail=True)

    def test_removed_member_must_reapply_even_with_direct_code(self):
        student = self.join(self.alice, self.b)
        self.act(self.b, student, "remove")
        self.assertEqual(self.join(self.alice, self.b)["status"], "pending")
        self.call(self.alice, "class/member", "delete", class_id=self.b.pk, expected_status="pending")
        self.assertEqual(self.join(self.alice, self.b)["status"], "pending")
        self.act(self.b, student, "approve")
        self.assertEqual(self.call(self.alice)[0]["membership_status"], "active")

    def test_profile_and_cross_class_actions(self):
        student = self.join(self.alice, self.b, student_id="002")
        self.act(self.a, student, "remove", fail=True)
        row = self.call(self.teacher, "class/member", class_id=self.b.pk)[0]
        self.assertEqual((row["student_id"], row["real_name"]), ("002", "小明"))
        self.act(self.b, student, "update_info", student_id="", real_name="新姓名")
        row = self.call(self.teacher, "class/member", class_id=self.b.pk)[0]
        self.assertEqual((row["student_id"], row["real_name"]), ("", "新姓名"))
        self.assertEqual(self.alice.userprofile.real_name, "小明")

    def test_archive_restore_and_rotate_code(self):
        self.call(self.alice, "class/member", "post", class_id=self.b.pk, fail=True)
        self.join(self.alice, self.b)
        old = self.b.invite_code
        self.call(self.teacher, "class/detail", "put", id=self.b.pk, reset_invite_code=True, name="新班级")
        self.b.refresh_from_db()
        self.assertNotEqual(old, self.b.invite_code)
        self.assertEqual(self.b.name, "新班级")
        self.call(self.bob, "class/member", "post", invite_code=old, fail=True)
        self.call(self.teacher, "class/detail", "delete", id=self.b.pk)
        self.assertEqual(self.call(self.alice)[0]["status"], "archived")
        self.assertNotIn("invite_code", self.call(self.teacher, "class/detail", id=self.b.pk))
        self.join(self.bob, self.b, fail=True)
        self.call(self.alice, "class/detail", "put", id=self.b.pk, restore=True, fail=True)
        self.call(self.teacher, "class/detail", "put", id=self.b.pk, name="修改", fail=True)
        self.call(self.teacher, "class/detail", "put", id=self.b.pk, restore=True)
        self.assertEqual(self.call(self.alice)[0]["status"], "active")
        self.join(self.bob, self.b)

    def test_exam_list_separated_by_class(self):
        alice = self.join(self.alice, self.a)
        self.join(self.bob, self.b)
        self.join(self.both, self.b)
        self.act(self.a, self.join(self.both, self.a), "approve")
        for group in (self.a, self.b):
            exam = Exam.objects.create(title=group.name, created_by=self.teacher,
                                       start_time=now(), end_time=now() + timedelta(hours=1))
            ExamClass.objects.create(class_field=group, exam=exam)
            ExamParticipation.objects.create(exam=exam, user=self.both)
        self.call(self.alice, "exam", class_id=self.a.pk, fail=True)
        self.call(self.bob, "exam", class_id=self.a.pk, fail=True)
        self.act(self.a, alice, "approve")
        self.assertEqual(len(self.call(self.alice, "exam", class_id=self.a.pk)), 1)
        self.call(self.teacher, "class/detail", "delete", id=self.a.pk, fail=True)
        for group in (self.a, self.b):
            rows = self.call(self.both, "exam", class_id=group.pk)
            self.assertEqual([e["title"] for e in rows], [group.name])
            self.assertEqual(self.call(self.teacher, "exam", class_id=group.pk)[0]["participant_count"], 1)

    @override_settings(SCHOOL_ENABLED=False)
    def test_access_flag_also_applies_to_direct_routes(self):
        self.call(AnonymousUser(), fail=True)
        for path in ("class", "class/detail", "class/member", "class/dashboard", "exam", "exam/enter",
                     "exam/problem", "exam/submit", "exam/score", "exam/score/export", "exam/review", "exam/monitor"):
            self.assertEqual(self.call(self.alice, path, fail=True), "班级与考试暂未开放")
        with self.settings(SCHOOL_PILOT_USERS={str(self.alice.pk)}):
            self.assertEqual(self.call(self.alice), [])
            self.call(self.teacher, fail=True)
            request = RequestFactory().get("/api/profile")
            request.user = self.alice
            self.assertTrue(resolve(request.path).func(request).data["data"]["school_enabled"])

    def test_grant_scope_approval_revocation_and_history(self):
        admin = User.objects.create(username="schooladmin", admin_type=AdminType.ADMIN)
        root = User.objects.create(username="schoolroot", admin_type=AdminType.SUPER_ADMIN)
        path = "class/grant"
        req = dict(class_id=self.a.id, until=(now() + timedelta(days=4)).date().isoformat(), reason="代课")
        self.call(self.alice, path, "post", fail=True, **req)
        self.call(self.teacher, path, "post", fail=True, **req)
        self.call(self.other, path, "post", fail=True, **{**req, "until": "2001-01-01"})
        item = self.call(self.other, path, "post", **req)
        self.assertFalse(item["name"])
        self.call(self.other, path, "post", fail=True, **req)
        self.assertEqual(self.call(self.teacher, path), [])
        self.assertEqual(self.call(self.other), [])
        self.call(self.other, path, "put", fail=True, id=item["id"], action="approve")
        self.call(self.other, "class/member", "post", fail=True, invite_code=self.a.invite_code)
        self.call(self.other, "class/detail", fail=True, id=self.a.pk)
        self.call(admin, path, "put", id=item["id"], action="approve")
        self.call(admin, path, "put", id=item["id"], action="approve", fail=True)
        group, = self.call(self.other)
        self.assertTrue(group["is_manager"])
        self.assertFalse(group["is_owner"])
        self.assertEqual(group["id"], self.a.pk)
        self.assertEqual(self.call(admin), [])
        self.assertEqual(group["management"], "authorized")
        self.assertEqual(self.call(self.teacher)[0]["management"], "created")
        for privileged in (admin, root):
            visible = self.call(privileged, scope="all")
            self.assertEqual(len(visible), Class.objects.count())
            self.assertTrue(all(row["management"] == "admin" for row in visible))
        for restricted in (self.alice, self.teacher, self.other):
            self.call(restricted, scope="all", fail=True)
        self.call(self.other, "class/detail", "delete", id=self.a.pk, fail=True)
        self.call(self.other, "class/detail", "put", id=self.a.pk, reset_invite_code=True, fail=True)
        m = self.join(self.alice, self.a)
        self.act(self.a, m, "approve", user=self.other)
        self.act(self.a, m, "set_assistant", user=self.other, fail=True)
        self.call(self.other, "class/dashboard", class_id=self.a.pk)
        self.call(self.other, "class/dashboard", class_id=self.b.pk, fail=True)
        self.call(root, path, "put", id=item["id"], action="revoke", note="课程结束")
        log, = self.call(self.other, path)
        self.assertEqual((log["status"], log["reviewer"], log["revoker"]), ("revoked", admin.username, root.username))
        self.assertEqual(self.call(self.other), [])
        self.call(self.other, "class/member", class_id=self.a.pk, fail=True)
        new = self.call(self.other, path, "post", **req)
        self.call(admin, path, "put", id=new["id"], action="reject", note="暂不需要")
        self.assertEqual(len(self.call(self.other, path)), 2)
