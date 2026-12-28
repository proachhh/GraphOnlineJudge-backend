import json

from django.test import RequestFactory, TestCase

from account.models import User
from .models import ExerciseQuestion, ExerciseSet, ExerciseSubmission
from .views import exercise_set_detail, exercise_start


class StudentSetTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="student")
        self.paper = ExerciseSet.objects.create(
            title="Practice", topic="Graph", time_limit=5, max_attempts=1,
            is_published=True, created_by=self.user, show_score=False,
        )
        ExerciseQuestion.objects.create(
            exercise_set=self.paper, content="Q", correct_answer="A", explanation="Example",
        )
        self.request = RequestFactory().post("/api/exercise/sets/1/start/")
        self.request.user = self.user

    def test_start_returns_public_details_and_reuses_timer(self):
        req = RequestFactory().get("/api/exercise/sets/1/")
        req.user = self.user
        detail = json.loads(exercise_set_detail(req, self.paper.id).content)
        first = json.loads(exercise_start(self.request, self.paper.id).content)
        self.assertEqual(detail.pop("questions"), first["questions"])
        self.assertEqual(detail, first["exercise_set"])
        self.assertNotIn("correct_answer", first["questions"][0])
        self.assertNotIn("explanation", first["questions"][0])
        again = json.loads(exercise_start(self.request, self.paper.id).content)
        self.assertEqual(again["submission_id"], first["submission_id"])
        self.assertEqual(again["create_time"], first["create_time"])

    def test_max_attempts_and_unpublished(self):
        sub = ExerciseSubmission.objects.create(exercise_set=self.paper, user=self.user, status="graded")
        res = exercise_start(self.request, self.paper.id)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(json.loads(res.content)["submission_id"], sub.pk)
        self.paper.is_published = False
        self.paper.save()
        self.assertEqual(exercise_start(self.request, self.paper.id).status_code, 404)
        self.assertEqual(ExerciseSubmission.objects.count(), 1)
