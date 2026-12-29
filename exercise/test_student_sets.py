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

    def test_attempt_retry_and_report_visibility(self):
        from .views import exercise_report, exercise_submit, exercise_set_list
        self.paper.max_attempts = 3
        self.paper.save()
        sub = ExerciseSubmission.objects.create(exercise_set=self.paper, user=self.user)
        get = RequestFactory().get('/')
        get.user = self.user
        self.assertEqual(exercise_report(get, sub.id).status_code, 403)
        self.assertIsNone(json.loads(exercise_set_list(get).content)['data'][0]['latest_submission_id'])
        data = {'submission_id': sub.id, 'answers': [{'question_id': self.paper.questions.get().id, 'answer': 'B'}]}
        req = RequestFactory().post('/', data, content_type='application/json')
        req.user = User.objects.create(username="other")
        self.assertEqual(exercise_submit(req, self.paper.pk).status_code, 404)
        req.user = self.user
        for _ in range(2):
            self.assertEqual(json.loads(exercise_submit(req, self.paper.pk).content)['submission_id'], sub.id)
        self.assertEqual(ExerciseSubmission.objects.count(), 1)
        self.assertEqual(json.loads(exercise_set_list(get).content)['data'][0]['latest_submission_id'], sub.id)
        self.assertIsNone(json.loads(exercise_report(get, sub.id).content)['total_score'])
        self.assertEqual(json.loads(exercise_set_list(get).content)['data'][0]['wrong_count'], 0)
        self.paper.show_score = True
        self.paper.save()
        self.assertEqual(json.loads(exercise_set_list(get).content)['data'][0]['wrong_count'], 1)

    def test_practice_index_is_private_and_marks_do_not_change_verdicts(self):
        from problem.models import Problem, ProblemTag
        from submission.models import Submission
        from .practice import practice, mark
        from django.contrib.auth.models import AnonymousUser
        p = Problem.objects.create(_id='001', title='Visible', created_by=self.user, time_limit=1000,
                                   memory_limit=128, languages=['C'], template={}, samples=[], test_case_score=[])
        p.tags.add(ProblemTag.objects.create(name='栈'))
        get = RequestFactory().get('/')
        get.user = self.user

        def item():
            return json.loads(practice(get).content)['data']['items'][0]

        def update(field):
            req = RequestFactory().post('/', {'field': field, 'value': True, 'problem_id': p.pk},
                                        content_type='application/json')
            req.user = self.user
            return mark(req).status_code

        for result in [5, 6, 7]:
            Submission.objects.bulk_create([Submission(user_id=self.user.id, problem=p, result=result)])
        self.assertFalse(item()['wrong'])
        Submission.objects.bulk_create([Submission(user_id=self.user.id, problem=p, result=-1)])
        self.assertTrue(item()['wrong'])
        self.assertEqual(update('favorite'), 200)
        self.assertEqual(update('mastered'), 200)
        self.assertEqual(update('user_id'), 400)
        self.assertEqual(item()['my_status'], -1)
        self.assertTrue(item()['favorite'] and item()['mastered'])
        Submission.objects.bulk_create([Submission(user_id=self.user.id, problem=p, result=0)])
        self.assertEqual(item()['my_status'], 0)
        for other in [AnonymousUser(), User.objects.create(username='other')]:
            get.user = other
            self.assertFalse(item()['wrong'] or item()['favorite'] or item()['mastered'])
            self.assertIsNone(item()['recent'])
        p.visible = False
        p.save()
        self.assertEqual(update('favorite'), 404)
        self.assertEqual(json.loads(practice(get).content)['data']['items'], [])
