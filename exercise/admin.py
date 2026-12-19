from django.contrib import admin

from .models import ExerciseAnswer, ExerciseQuestion, ExerciseSet, ExerciseSubmission

admin.site.register(ExerciseSet)
admin.site.register(ExerciseQuestion)
admin.site.register(ExerciseSubmission)
admin.site.register(ExerciseAnswer)
