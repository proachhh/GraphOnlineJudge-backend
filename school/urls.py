from django.conf.urls import url

from .arrangement import AssembleAPI
from .invigilation import LiveAPI
from .monitor_report import MonitorReportAPI
from .insights import InsightsAPI, HomeworkAPI
from .workspace import ExamDraftAPI, ExamSessionAPI
from .grants import ClassGrantAPI
from .publishing import ExamBankAPI, ExamPlanAPI
from .grade_views import ExamScoreAPI, ExamScoreExportAPI, ExamReviewAPI
from .views import (ClassAPI, ClassDetailAPI, ClassMemberAPI, ClassDashboardAPI,
                    ExamAPI, ExamFinishAPI, ExamEnterAPI, ExamProblemAPI, ExamSubmissionAPI,
                    ExamMonitorAPI)

urlpatterns = [
    url(r"^class/?$", ClassAPI.as_view()),
    url(r"^class/grant/?$", ClassGrantAPI.as_view()),
    url(r"^class/detail/?$", ClassDetailAPI.as_view()),
    url(r"^class/member/?$", ClassMemberAPI.as_view()),
    url(r"^class/dashboard/?$", ClassDashboardAPI.as_view()),
    url(r"^exam/?$", ExamAPI.as_view()),
    url(r"^exam/insights/?$", InsightsAPI.as_view()),
    url(r"^class/homework/?$", HomeworkAPI.as_view()),
    url(r"^exam/assemble/?$", AssembleAPI.as_view()),
    url(r"^exam/live/?$", LiveAPI.as_view()),
    url(r"^exam/bank/?$", ExamBankAPI.as_view()),
    url(r"^exam/plan/?$", ExamPlanAPI.as_view()),
    url(r"^exam/finish/?$", ExamFinishAPI.as_view()),
    url(r"^exam/session/?$", ExamSessionAPI.as_view()),
    url(r"^exam/draft/?$", ExamDraftAPI.as_view()),
    url(r"^exam/enter/?$", ExamEnterAPI.as_view()),
    url(r"^exam/problem/?$", ExamProblemAPI.as_view()),
    url(r"^exam/submit/?$", ExamSubmissionAPI.as_view()),
    url(r"^exam/score/?$", ExamScoreAPI.as_view()),
    url(r"^exam/review/?$", ExamReviewAPI.as_view()),
    url(r"^exam/score/export/?$", ExamScoreExportAPI.as_view()),
    url(r"^exam/monitor/report/?$", MonitorReportAPI.as_view()),
    url(r"^exam/monitor/?$", ExamMonitorAPI.as_view()),
]
