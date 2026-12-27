import ipaddress
import os

from django.conf import settings
from account.decorators import login_required, check_contest_permission
from contest.models import ContestStatus, ContestRuleType
from judge.tasks import judge_task
from options.options import SysOptions
# from judge.dispatcher import JudgeDispatcher
from problem.models import Problem, ProblemRuleType, ProblemType
from problem.utils import build_fill_blank_submission
from utils.api import APIView, validate_serializer
from utils.cache import cache
from utils.captcha import Captcha
from utils.throttling import TokenBucket
from ..models import Submission, CodeRun
from ..serializers import (CreateSubmissionSerializer, SubmissionModelSerializer,
                           ShareSubmissionSerializer, CodeRunSerializer, CodeRunModelSerializer)
from ..serializers import SubmissionSafeModelSerializer, SubmissionListSerializer
from judge.tasks import judge_task, code_run_task


class SubmissionAPI(APIView):
    def throttling(self, request):
        # 使用 open_api 的请求暂不做限制
        auth_method = getattr(request, "auth_method", "")
        if auth_method == "api_key":
            return
        user_bucket = TokenBucket(key=str(request.user.id),
                                  redis_conn=cache, **SysOptions.throttling["user"])
        can_consume, wait = user_bucket.consume()
        if not can_consume:
            return "Please wait %d seconds" % (int(wait))

        # ip_bucket = TokenBucket(key=request.session["ip"],
        #                         redis_conn=cache, **SysOptions.throttling["ip"])
        # can_consume, wait = ip_bucket.consume()
        # if not can_consume:
        #     return "Captcha is required"

    @check_contest_permission(check_type="problems")
    def check_contest_permission(self, request):
        contest = self.contest
        if contest.status == ContestStatus.CONTEST_ENDED:
            return self.error("The contest have ended")
        if not request.user.is_contest_admin(contest):
            user_ip = ipaddress.ip_address(request.session.get("ip"))
            if contest.allowed_ip_ranges:
                if not any(user_ip in ipaddress.ip_network(cidr, strict=False) for cidr in contest.allowed_ip_ranges):
                    return self.error("Your IP is not allowed in this contest")

    @validate_serializer(CreateSubmissionSerializer)
    @login_required
    def post(self, request):
        data = request.data
        hide_id = False
        if data.get("contest_id"):
            error = self.check_contest_permission(request)
            if error:
                return error
            contest = self.contest
            if not contest.problem_details_permission(request.user):
                hide_id = True

        if data.get("captcha"):
            if not Captcha(request).check(data["captcha"]):
                return self.error("Invalid captcha")
        error = self.throttling(request)
        if error:
            return self.error(error)

        try:
            problem = Problem.objects.get(id=data["problem_id"], contest_id=data.get("contest_id"), visible=True)
        except Problem.DoesNotExist:
            return self.error("Problem not exist")
        if data["language"] not in problem.languages:
            return self.error(f"{data['language']} is not allowed in the problem")
        if problem.problem_type == ProblemType.FILL_BLANK:
            # 编程填空题只接收空位内容，完整代码由服务端校验后拼出
            code, error = build_fill_blank_submission(problem, data["language"], data.get("blanks"))
            if error:
                return self.error(error)
        else:
            code = data.get("code")
            if not code:
                return self.error("Code can not be empty")
        submission = Submission.objects.create(user_id=request.user.id,
                                               username=request.user.username,
                                               language=data["language"],
                                               code=code,
                                               problem_id=problem.id,
                                               ip=request.session["ip"],
                                               contest_id=data.get("contest_id"))
        # use this for debug
        # JudgeDispatcher(submission.id, problem.id).judge()
        judge_task.send(submission.id, problem.id)
        if hide_id:
            return self.success()
        else:
            return self.success({"submission_id": submission.id})

    @login_required
    def get(self, request):
        submission_id = request.GET.get("id")
        if not submission_id:
            return self.error("Parameter id doesn't exist")
        try:
            submission = Submission.objects.select_related("problem").get(exam_id=None, id=submission_id)
        except Submission.DoesNotExist:
            return self.error("Submission doesn't exist")
        if not submission.check_user_permission(request.user):
            return self.error("No permission for this submission")

        if submission.problem.rule_type == ProblemRuleType.OI or request.user.is_admin_role() or submission.user_id == request.user.id:
            submission_data = SubmissionModelSerializer(submission).data
        else:
            submission_data = SubmissionSafeModelSerializer(submission).data
        # 是否有权限取消共享
        submission_data["can_unshare"] = submission.check_user_permission(request.user, check_share=False)

        self._attach_failed_testcase_details(submission, submission_data)

        return self.success(submission_data)

    def _attach_failed_testcase_details(self, submission, data):
        try:
            self._do_attach_failed_details(submission, data)
        except Exception:
            pass

    def _do_attach_failed_details(self, submission, data):
        info = data.get("info", {}) if isinstance(data.get("info"), dict) else {}
        judge_data = info.get("data", [])
        if not judge_data:
            return

        failed_indices = [
            int(tc["test_case"])
            for tc in judge_data
            if tc.get("result") != 0
        ]
        if not failed_indices:
            return

        test_case_dir = os.path.join(settings.TEST_CASE_DIR, submission.problem.test_case_id)
        details = []

        for idx in failed_indices[:5]:
            in_file = os.path.join(test_case_dir, f"{idx}.in")
            out_file = os.path.join(test_case_dir, f"{idx}.out")
            res_file = os.path.join(test_case_dir, f"{idx}.res")

            input_text = ""
            if os.path.isfile(in_file):
                with open(in_file, "r", encoding="utf-8", errors="replace") as f:
                    input_text = f.read(2000)

            expected_text = ""
            if os.path.isfile(res_file):
                with open(res_file, "r", encoding="utf-8", errors="replace") as f:
                    expected_text = f.read(2000)
            elif os.path.isfile(out_file):
                with open(out_file, "r", encoding="utf-8", errors="replace") as f:
                    expected_text = f.read(2000)

            tc_info = next(
                (tc for tc in judge_data if int(tc["test_case"]) == idx),
                {}
            )

            details.append({
                "test_case": idx,
                "input": input_text,
                "expected": expected_text,
                "your_output": tc_info.get("output", ""),
                "result": tc_info.get("result", 0),
                "cpu_time": tc_info.get("cpu_time", 0),
                "memory": tc_info.get("memory", 0),
            })

        data["failed_testcase_details"] = details

    @validate_serializer(ShareSubmissionSerializer)
    @login_required
    def put(self, request):
        """
        share submission
        """
        try:
            submission = Submission.objects.select_related("problem").get(exam_id=None, id=request.data["id"])
        except Submission.DoesNotExist:
            return self.error("Submission doesn't exist")
        if not submission.check_user_permission(request.user, check_share=False):
            return self.error("No permission to share the submission")
        if submission.contest and submission.contest.status == ContestStatus.CONTEST_UNDERWAY:
            return self.error("Can not share submission now")
        submission.shared = request.data["shared"]
        submission.save(update_fields=["shared"])
        return self.success()


class SubmissionListAPI(APIView):
    def get(self, request):
        if not request.GET.get("limit"):
            return self.error("Limit is needed")
        if request.GET.get("contest_id"):
            return self.error("Parameter error")

        submissions = Submission.objects.filter(contest_id__isnull=True, exam_id__isnull=True).select_related("problem__created_by")
        problem_id = request.GET.get("problem_id")
        myself = request.GET.get("myself")
        result = request.GET.get("result")
        username = request.GET.get("username")
        if problem_id:
            try:
                problem = Problem.objects.get(_id=problem_id, contest_id__isnull=True, visible=True)
            except Problem.DoesNotExist:
                return self.error("Problem doesn't exist")
            submissions = submissions.filter(problem=problem)
        if (myself and myself == "1") or not SysOptions.submission_list_show_all:
            submissions = submissions.filter(user_id=request.user.id)
        elif username:
            submissions = submissions.filter(username__icontains=username)
        if result:
            submissions = submissions.filter(result=result)
        data = self.paginate_data(request, submissions)
        data["results"] = SubmissionListSerializer(data["results"], many=True, user=request.user).data
        return self.success(data)


class ContestSubmissionListAPI(APIView):
    @check_contest_permission(check_type="submissions")
    def get(self, request):
        if not request.GET.get("limit"):
            return self.error("Limit is needed")

        contest = self.contest
        submissions = Submission.objects.filter(contest_id=contest.id).select_related("problem__created_by")
        problem_id = request.GET.get("problem_id")
        myself = request.GET.get("myself")
        result = request.GET.get("result")
        username = request.GET.get("username")
        if problem_id:
            try:
                problem = Problem.objects.get(_id=problem_id, contest_id=contest.id, visible=True)
            except Problem.DoesNotExist:
                return self.error("Problem doesn't exist")
            submissions = submissions.filter(problem=problem)

        if myself and myself == "1":
            submissions = submissions.filter(user_id=request.user.id)
        elif username:
            submissions = submissions.filter(username__icontains=username)
        if result:
            submissions = submissions.filter(result=result)

        # filter the test submissions submitted before contest start
        if contest.status != ContestStatus.CONTEST_NOT_START:
            submissions = submissions.filter(create_time__gte=contest.start_time)

        # 封榜的时候只能看到自己的提交
        if contest.rule_type == ContestRuleType.ACM:
            if not contest.real_time_rank and not request.user.is_contest_admin(contest):
                submissions = submissions.filter(user_id=request.user.id)

        data = self.paginate_data(request, submissions)
        data["results"] = SubmissionListSerializer(data["results"], many=True, user=request.user).data
        return self.success(data)


class SubmissionExistsAPI(APIView):
    def get(self, request):
        if not request.GET.get("problem_id"):
            return self.error("Parameter error, problem_id is required")
        return self.success(request.user.is_authenticated and
                            Submission.objects.filter(exam_id=None, problem_id=request.GET["problem_id"],
                                                      user_id=request.user.id).exists())


class CodeRunAPI(APIView):
    def throttling(self, request):
        user_bucket = TokenBucket(key=str(request.user.id),
                                  redis_conn=cache, **SysOptions.throttling["user"])
        can_consume, wait = user_bucket.consume()
        if not can_consume:
            return "Please wait %d seconds" % (int(wait))

    @validate_serializer(CodeRunSerializer)
    @login_required
    def post(self, request):
        data = request.data
        error = self.throttling(request)
        if error:
            return self.error(error)

        code_run = CodeRun.objects.create(user_id=request.user.id,
                                          username=request.user.username,
                                          language=data["language"],
                                          code=data["code"],
                                          ip=request.session.get("ip"))
        code_run_task.send(code_run.id)
        return self.success({"code_run_id": code_run.id})

    @login_required
    def get(self, request):
        code_run_id = request.GET.get("id")
        if not code_run_id:
            return self.error("Parameter id doesn't exist")
        try:
            code_run = CodeRun.objects.get(id=code_run_id, user_id=request.user.id)
        except CodeRun.DoesNotExist:
            return self.error("Code run doesn't exist")

        return self.success(CodeRunModelSerializer(code_run).data)


class SelfTestAPI(APIView):
    def throttling(self, request):
        user_bucket = TokenBucket(key=str(request.user.id),
                                  redis_conn=cache, **SysOptions.throttling["user"])
        can_consume, wait = user_bucket.consume()
        if not can_consume:
            return "Please wait %d seconds" % (int(wait))

    @login_required
    def post(self, request):
        code = request.data.get("code", "").strip()
        language = request.data.get("language", "")
        input_data = request.data.get("input", "")

        if not code:
            return self.error("Code is required")
        if not language:
            return self.error("Language is required")

        error = self.throttling(request)
        if error:
            return self.error(error)

        from judge.self_test import SelfTestRunner
        runner = SelfTestRunner(code, language, input_data)
        result = runner.run()

        if result.get("success"):
            return self.success(result)
        else:
            return self.error(result.get("error", "Self test failed"))
