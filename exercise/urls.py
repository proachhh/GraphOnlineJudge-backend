from django.urls import re_path

from . import practice, views

urlpatterns = [
    re_path(r'^practice/?$', practice.practice, name='practice_index'),
    re_path(r'^practice/mark/?$', practice.mark, name='practice_mark'),
    # Student - ExerciseSet
    re_path(r'^topics/?$', views.exercise_topics, name='exercise_topics'),
    re_path(r'^sets/?$', views.exercise_set_list, name='exercise_set_list'),
    re_path(r'^sets/(?P<set_id>\d+)/?$', views.exercise_set_detail, name='exercise_set_detail'),
    re_path(r'^sets/(?P<set_id>\d+)/start/?$', views.exercise_start, name='exercise_start'),
    re_path(r'^sets/(?P<set_id>\d+)/submit/?$', views.exercise_submit, name='exercise_submit'),
    re_path(r'^submissions/(?P<sub_id>\d+)/report/?$', views.exercise_report, name='exercise_report'),
    re_path(r'^submissions/(?P<sub_id>\d+)/grade-stream/?$', views.exercise_grade_stream, name='exercise_grade_stream'),
    re_path(r'^sets/(?P<set_id>\d+)/ranking/?$', views.exercise_ranking, name='exercise_ranking'),

    # Teacher
    re_path(r'^teacher/sets/?$', views.teacher_exercise_set_list, name='teacher_exercise_set_list'),
    re_path(r'^teacher/sets/create/?$', views.teacher_exercise_set_create, name='teacher_exercise_set_create'),
    re_path(r'^teacher/sets/(?P<set_id>\d+)/update/?$', views.teacher_exercise_set_update, name='teacher_exercise_set_update'),
    re_path(r'^teacher/sets/(?P<set_id>\d+)/delete/?$', views.teacher_exercise_set_delete, name='teacher_exercise_set_delete'),
    re_path(r'^teacher/sets/(?P<set_id>\d+)/publish/?$', views.teacher_exercise_set_publish, name='teacher_exercise_set_publish'),
    re_path(r'^teacher/sets/(?P<set_id>\d+)/submissions/?$', views.teacher_exercise_submissions, name='teacher_exercise_submissions'),
    re_path(r'^teacher/ai/generate-questions/?$', views.teacher_ai_generate_questions, name='teacher_ai_generate_questions'),
    re_path(r'^teacher/problem-lookup/?$', views.teacher_problem_lookup, name='teacher_problem_lookup'),
    # Teacher - QuestionBank
    re_path(r'^teacher/bank/questions/?$', views.teacher_bank_question_list, name='teacher_bank_question_list'),
    re_path(r'^teacher/bank/questions/create/?$', views.teacher_bank_question_create, name='teacher_bank_question_create'),
    re_path(r'^teacher/bank/questions/bulk-create/?$', views.teacher_bank_question_bulk_create,
            name='teacher_bank_question_bulk_create'),
    re_path(r'^teacher/bank/questions/(?P<question_id>\d+)/update/?$', views.teacher_bank_question_update,
            name='teacher_bank_question_update'),
    re_path(r'^teacher/bank/questions/(?P<question_id>\d+)/delete/?$', views.teacher_bank_question_delete,
            name='teacher_bank_question_delete'),
    re_path(r'^teacher/students/?$', views.teacher_student_list, name='teacher_student_list'),
    re_path(r'^teacher/students/(?P<user_id>\d+)/report/?$', views.teacher_student_report, name='teacher_student_report'),
    re_path(r'^teacher/students/(?P<user_id>\d+)/ai-analysis/?$', views.teacher_student_ai_analysis, name='teacher_student_ai_analysis'),
    re_path(r'^teacher/topics/?$', views.teacher_topic_list, name='teacher_topic_list'),
    re_path(r'^teacher/stats/?$', views.teacher_stats, name='teacher_stats'),
    re_path(r'^teacher/code-check/?$', views.teacher_code_check, name='teacher_code_check'),
]
