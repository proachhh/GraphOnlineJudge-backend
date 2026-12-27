import hashlib
import json
import logging
import os
# import shutil
import tempfile
import zipfile
from wsgiref.util import FileWrapper

logger = logging.getLogger(__name__)

from django.conf import settings
from django.db import transaction
from django.db.models import Q, IntegerField, Value
from django.db.models.functions import Cast, NullIf
from django.http import StreamingHttpResponse, FileResponse

from account.decorators import problem_permission_required, ensure_created_by
from contest.models import Contest, ContestStatus
from fps.parser import FPSHelper, FPSParser
from judge.dispatcher import SPJCompiler
from options.options import SysOptions
from submission.models import Submission, JudgeStatus
from utils.api import APIView, CSRFExemptAPIView, validate_serializer, APIError
from utils.constants import Difficulty
from utils.shortcuts import rand_str, natural_sort_key
from utils.tasks import delete_files
from ..models import Problem, ProblemRuleType, ProblemType, ProblemTag
from ..serializers import (CreateContestProblemSerializer, CompileSPJSerializer,
                           CreateProblemSerializer, EditProblemSerializer, EditContestProblemSerializer,
                           ProblemAdminSerializer, TestCaseUploadForm, ContestProblemMakePublicSerializer,
                           AddContestProblemSerializer, ExportProblemSerializer,
                           ExportProblemRequestSerialzier, UploadProblemForm, ImportProblemSerializer,
                           FPSProblemSerializer)
from ..utils import (TEMPLATE_BASE, build_problem_template, count_code_blanks, parse_problem_template,
                     MAX_BLANK_COUNT)
from ..serializers import GenerateProblemWithAISerializer, GeneratedProblemSerializer
from ..utils.ai import generate_problem_by_ai
from rest_framework.permissions import IsAdminUser


class TestCaseZipProcessor(object):
    def process_zip(self, uploaded_zip_file, spj, dir=""):
        try:
            zip_file = zipfile.ZipFile(uploaded_zip_file, "r")
        except zipfile.BadZipFile:
            raise APIError("Bad zip file")
        name_list = zip_file.namelist()
        test_case_list = self.filter_name_list(name_list, spj=spj, dir=dir)
        if not test_case_list:
            raise APIError("Empty file")

        test_case_id = rand_str()
        test_case_dir = os.path.join(settings.TEST_CASE_DIR, test_case_id)
        os.mkdir(test_case_dir)
        os.chmod(test_case_dir, 0o710)

        size_cache = {}
        md5_cache = {}

        for item in test_case_list:
            with open(os.path.join(test_case_dir, item), "wb") as f:
                content = zip_file.read(f"{dir}{item}").replace(b"\r\n", b"\n")
                size_cache[item] = len(content)
                if item.endswith(".out") or item.endswith(".res"):
                    md5_cache[item] = hashlib.md5(content.rstrip()).hexdigest()
                f.write(content)
        test_case_info = {"spj": spj, "test_cases": {}}

        info = []

        if spj:
            for index, item in enumerate(test_case_list):
                data = {"input_name": item, "input_size": size_cache[item]}
                info.append(data)
                test_case_info["test_cases"][str(index + 1)] = data
        else:
            # ["1.in", "1.out", "2.in", "2.res"] => [("1.in", "1.out"), ("2.in", "2.res")]
            test_case_list = zip(*[test_case_list[i::2] for i in range(2)])
            for index, item in enumerate(test_case_list):
                data = {"stripped_output_md5": md5_cache[item[1]],
                        "input_size": size_cache[item[0]],
                        "output_size": size_cache[item[1]],
                        "input_name": item[0],
                        "output_name": item[1]}
                info.append(data)
                test_case_info["test_cases"][str(index + 1)] = data

        with open(os.path.join(test_case_dir, "info"), "w", encoding="utf-8") as f:
            f.write(json.dumps(test_case_info, indent=4))

        for item in os.listdir(test_case_dir):
            os.chmod(os.path.join(test_case_dir, item), 0o640)

        return info, test_case_id

    def filter_name_list(self, name_list, spj, dir=""):
        # strip macOS metadata, directories, and hidden files
        clean_names = []
        for name in name_list:
            if name.startswith("__MACOSX") or name.endswith("/") or name.startswith("."):
                continue
            clean_names.append(name)

        if spj:
            in_files = sorted(
                [n for n in clean_names if n.endswith(".in")],
                key=natural_sort_key
            )
            return in_files

        # collect .in files and match with .out or .res
        in_files_set = set()
        out_candidates = {}  # base_name -> extension (.out or .res)
        for name in clean_names:
            if name.endswith(".in"):
                in_files_set.add(name[:-3])  # strip .in
            elif name.endswith(".out"):
                base = name[:-4]  # strip .out
                if base not in out_candidates:
                    out_candidates[base] = ".out"
            elif name.endswith(".res"):
                base = name[:-4]  # strip .res
                out_candidates[base] = ".res"  # .res takes priority over .out

        # only keep .in files that have a matching .out or .res
        matched_bases = sorted(
            [b for b in in_files_set if b in out_candidates],
            key=natural_sort_key
        )

        ret = []
        for base in matched_bases:
            ret.append(base + ".in")
            ret.append(base + out_candidates[base])
        return ret


class TestCaseAPI(CSRFExemptAPIView, TestCaseZipProcessor):
    request_parsers = ()

    def get(self, request):
        problem_id = request.GET.get("problem_id")
        if not problem_id:
            return self.error("Parameter error, problem_id is required")
        try:
            problem = Problem.objects.get(id=problem_id)
        except Problem.DoesNotExist:
            return self.error("Problem does not exists")

        if problem.contest:
            ensure_created_by(problem.contest, request.user)
        else:
            ensure_created_by(problem, request.user)

        test_case_dir = os.path.join(settings.TEST_CASE_DIR, problem.test_case_id)
        if not os.path.isdir(test_case_dir):
            return self.error("Test case does not exists")
        name_list = self.filter_name_list(os.listdir(test_case_dir), problem.spj)
        name_list.append("info")
        file_name = os.path.join(test_case_dir, problem.test_case_id + ".zip")
        with zipfile.ZipFile(file_name, "w") as file:
            for test_case in name_list:
                file.write(f"{test_case_dir}/{test_case}", test_case)
        response = StreamingHttpResponse(FileWrapper(open(file_name, "rb")),
                                         content_type="application/octet-stream")

        response["Content-Disposition"] = f"attachment; filename=problem_{problem.id}_test_cases.zip"
        response["Content-Length"] = os.path.getsize(file_name)
        return response

    def post(self, request):
        form = TestCaseUploadForm(request.POST, request.FILES)
        if form.is_valid():
            spj = form.cleaned_data["spj"] == "true"
            file = form.cleaned_data["file"]
        else:
            return self.error("Upload failed")
        zip_file = f"/tmp/{rand_str()}.zip"
        with open(zip_file, "wb") as f:
            for chunk in file:
                f.write(chunk)
        info, test_case_id = self.process_zip(zip_file, spj=spj)
        os.remove(zip_file)
        return self.success({"id": test_case_id, "info": info, "spj": spj})


class TestCasePreviewAPI(APIView):
    @problem_permission_required
    def get(self, request):
        test_case_id = request.GET.get("test_case_id")
        if not test_case_id:
            return self.error("Parameter error, test_case_id is required")

        test_case_dir = os.path.join(settings.TEST_CASE_DIR, test_case_id)
        if not os.path.isdir(test_case_dir):
            return self.error("Test case does not exist")

        info_path = os.path.join(test_case_dir, "info")
        if not os.path.isfile(info_path):
            return self.error("Test case info file not found")

        with open(info_path, "r", encoding="utf-8") as f:
            info = json.load(f)

        test_cases = []
        for key in sorted(info.get("test_cases", {}).keys(), key=int):
            item = info["test_cases"][key]
            input_path = os.path.join(test_case_dir, item["input_name"])
            input_preview = ""
            if os.path.isfile(input_path):
                with open(input_path, "r", encoding="utf-8", errors="replace") as f:
                    input_preview = f.read(500)

            output_preview = ""
            output_name = item.get("output_name", "")
            if output_name:
                output_path = os.path.join(test_case_dir, output_name)
                if os.path.isfile(output_path):
                    with open(output_path, "r", encoding="utf-8", errors="replace") as f:
                        output_preview = f.read(500)

            test_cases.append({
                "index": key,
                "input_name": item["input_name"],
                "output_name": output_name,
                "input_preview": input_preview,
                "output_preview": output_preview,
            })

        return self.success({"test_cases": test_cases})


class CompileSPJAPI(APIView):
    @validate_serializer(CompileSPJSerializer)
    def post(self, request):
        data = request.data
        spj_version = rand_str(8)
        error = SPJCompiler(data["spj_code"], spj_version, data["spj_language"]).compile_spj()
        if error:
            return self.error(error)
        else:
            return self.success()


class ProblemBase(APIView):
    def common_checks(self, request):
        data = request.data
        if data["spj"]:
            if not data["spj_language"] or not data["spj_code"]:
                return "Invalid spj"
            if not data["spj_compile_ok"]:
                return "SPJ code must be compiled successfully"
            data["spj_version"] = hashlib.md5(
                (data["spj_language"] + ":" + data["spj_code"]).encode("utf-8")).hexdigest()
        else:
            data["spj_language"] = None
            data["spj_code"] = None
        if data["rule_type"] == ProblemRuleType.OI:
            total_score = 0
            for item in data["test_case_score"]:
                total_score += item["score"]
            data["total_score"] = total_score
        data["languages"] = list(data["languages"])
        return self.check_problem_type(data)

    def check_problem_type(self, data):
        """按题目类型检查代码模板与测试点。"""
        problem_type = data["problem_type"]
        template = data["template"]
        if problem_type == ProblemType.FILL_BLANK:
            if len(data["languages"]) != 1 or data["languages"][0] not in template:
                return "编程填空题必须且只能启用一种语言并提供代码模板"
            blank_count = count_code_blanks(template[data["languages"][0]])
            if not 0 < blank_count <= MAX_BLANK_COUNT:
                return f"编程填空题的代码模板需要有 1 到 {MAX_BLANK_COUNT} 个空（用 ___ 表示）"
            if not data["test_case_score"]:
                return "编程填空题必须上传测试点"
        elif problem_type == ProblemType.FUNCTION:
            for language in data["languages"]:
                if not parse_problem_template(template.get(language, ""))["template"].strip():
                    return f"函数题的 {language} 模板必须填写可编辑区"
        return None


class ProblemAPI(ProblemBase):
    @problem_permission_required
    @validate_serializer(CreateProblemSerializer)
    def post(self, request):
        data = request.data
        _id = data["_id"]
        if not _id:
            return self.error("Display ID is required")
        if Problem.objects.filter(_id=_id, contest_id__isnull=True).exists():
            return self.error("Display ID already exists")

        error_info = self.common_checks(request)
        if error_info:
            return self.error(error_info)

        # todo check filename and score info
        tags = data.pop("tags")
        data["created_by"] = request.user
        problem = Problem.objects.create(**data)

        for item in tags:
            try:
                tag = ProblemTag.objects.get(name=item)
            except ProblemTag.DoesNotExist:
                tag = ProblemTag.objects.create(name=item)
            problem.tags.add(tag)

        # 同步到 Neo4j 知识图谱
        from submission.tasks import sync_problem_to_neo4j
        sync_problem_to_neo4j.send(problem.id)

        return self.success(ProblemAdminSerializer(problem).data)

    @problem_permission_required
    def get(self, request):
        problem_id = request.GET.get("id")
        rule_type = request.GET.get("rule_type")
        user = request.user
        if problem_id:
            try:
                problem = Problem.objects.get(id=problem_id)
                ensure_created_by(problem, request.user)
                return self.success(ProblemAdminSerializer(problem).data)
            except Problem.DoesNotExist:
                return self.error("Problem does not exist")

        sort = request.GET.get("sort", "id")
        problems = Problem.objects.filter(contest_id__isnull=True).annotate(
            _id_int=Cast(NullIf("_id", Value("")), IntegerField())
        )
        if sort == "create_time":
            problems = problems.order_by("-create_time")
        else:
            problems = problems.order_by("_id_int")
        if rule_type:
            if rule_type not in ProblemRuleType.choices():
                return self.error("Invalid rule_type")
            else:
                problems = problems.filter(rule_type=rule_type)

        keyword = request.GET.get("keyword", "").strip()
        if keyword:
            problems = problems.filter(Q(title__icontains=keyword) | Q(_id__icontains=keyword))
        show_all = request.GET.get("show_all") == "true"
        if not user.can_mgmt_all_problem() and not show_all:
            problems = problems.filter(created_by=user)
        return self.success(self.paginate_data(request, problems, ProblemAdminSerializer))

    @problem_permission_required
    @validate_serializer(EditProblemSerializer)
    def put(self, request):
        data = request.data
        problem_id = data.pop("id")

        try:
            problem = Problem.objects.get(id=problem_id)
            ensure_created_by(problem, request.user)
        except Problem.DoesNotExist:
            return self.error("Problem does not exist")

        _id = data["_id"]
        if not _id:
            return self.error("Display ID is required")
        if Problem.objects.exclude(id=problem_id).filter(_id=_id, contest_id__isnull=True).exists():
            return self.error("Display ID already exists")

        error_info = self.common_checks(request)
        if error_info:
            return self.error(error_info)
        # todo check filename and score info
        tags = data.pop("tags")
        data["languages"] = list(data["languages"])

        for k, v in data.items():
            setattr(problem, k, v)
        problem.save()

        problem.tags.remove(*problem.tags.all())
        for tag in tags:
            try:
                tag = ProblemTag.objects.get(name=tag)
            except ProblemTag.DoesNotExist:
                tag = ProblemTag.objects.create(name=tag)
            problem.tags.add(tag)

        # 同步到 Neo4j 知识图谱
        from submission.tasks import sync_problem_to_neo4j
        sync_problem_to_neo4j.send(problem.id)

        return self.success()

    @problem_permission_required
    def delete(self, request):
        id = request.GET.get("id")
        if not id:
            return self.error("Invalid parameter, id is required")
        try:
            problem = Problem.objects.get(id=id, contest_id__isnull=True)
        except Problem.DoesNotExist:
            return self.error("Problem does not exists")
        ensure_created_by(problem, request.user)
        if problem.examquestionsnapshot_set.exists():
            return self.error("该题已用于已发布的考试，请设为不可见以保留试卷和历史成绩")
        # d = os.path.join(settings.TEST_CASE_DIR, problem.test_case_id)
        # if os.path.isdir(d):
        #     shutil.rmtree(d, ignore_errors=True)
        problem.delete()
        return self.success()


class ContestProblemAPI(ProblemBase):
    @validate_serializer(CreateContestProblemSerializer)
    def post(self, request):
        data = request.data
        try:
            contest = Contest.objects.get(id=data.pop("contest_id"))
            ensure_created_by(contest, request.user)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")

        data["rule_type"] = contest.rule_type

        _id = data["_id"]
        if not _id:
            return self.error("Display ID is required")

        if Problem.objects.filter(_id=_id, contest=contest).exists():
            return self.error("Duplicate Display id")

        error_info = self.common_checks(request)
        if error_info:
            return self.error(error_info)

        # todo check filename and score info
        data["contest"] = contest
        tags = data.pop("tags")
        data["created_by"] = request.user
        problem = Problem.objects.create(**data)

        for item in tags:
            try:
                tag = ProblemTag.objects.get(name=item)
            except ProblemTag.DoesNotExist:
                tag = ProblemTag.objects.create(name=item)
            problem.tags.add(tag)

        # 同步到 Neo4j 知识图谱
        from submission.tasks import sync_problem_to_neo4j
        sync_problem_to_neo4j.send(problem.id)

        return self.success(ProblemAdminSerializer(problem).data)

    def get(self, request):
        problem_id = request.GET.get("id")
        contest_id = request.GET.get("contest_id")
        user = request.user
        if problem_id:
            try:
                problem = Problem.objects.get(id=problem_id)
                ensure_created_by(problem.contest, user)
            except Problem.DoesNotExist:
                return self.error("Problem does not exist")
            return self.success(ProblemAdminSerializer(problem).data)

        if not contest_id:
            return self.error("Contest id is required")
        try:
            contest = Contest.objects.get(id=contest_id)
            ensure_created_by(contest, user)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")
        sort = request.GET.get("sort", "id")
        problems = Problem.objects.filter(contest=contest).annotate(
            _id_int=Cast(NullIf("_id", Value("")), IntegerField())
        )
        if sort == "create_time":
            problems = problems.order_by("-create_time")
        else:
            problems = problems.order_by("_id_int")
        if user.is_admin():
            problems = problems.filter(contest__created_by=user)
        keyword = request.GET.get("keyword")
        if keyword:
            problems = problems.filter(Q(title__icontains=keyword) | Q(_id__icontains=keyword))
        return self.success(self.paginate_data(request, problems, ProblemAdminSerializer))

    @validate_serializer(EditContestProblemSerializer)
    def put(self, request):
        data = request.data
        user = request.user

        try:
            contest = Contest.objects.get(id=data.pop("contest_id"))
            ensure_created_by(contest, user)
        except Contest.DoesNotExist:
            return self.error("Contest does not exist")

        data["rule_type"] = contest.rule_type

        problem_id = data.pop("id")

        try:
            problem = Problem.objects.get(id=problem_id, contest=contest)
        except Problem.DoesNotExist:
            return self.error("Problem does not exist")

        _id = data["_id"]
        if not _id:
            return self.error("Display ID is required")
        if Problem.objects.exclude(id=problem_id).filter(_id=_id, contest=contest).exists():
            return self.error("Display ID already exists")

        error_info = self.common_checks(request)
        if error_info:
            return self.error(error_info)
        # todo check filename and score info
        tags = data.pop("tags")
        data["languages"] = list(data["languages"])

        for k, v in data.items():
            setattr(problem, k, v)
        problem.save()

        problem.tags.remove(*problem.tags.all())
        for tag in tags:
            try:
                tag = ProblemTag.objects.get(name=tag)
            except ProblemTag.DoesNotExist:
                tag = ProblemTag.objects.create(name=tag)
            problem.tags.add(tag)

        # 同步到 Neo4j 知识图谱
        from submission.tasks import sync_problem_to_neo4j
        sync_problem_to_neo4j.send(problem.id)

        return self.success()

    def delete(self, request):
        id = request.GET.get("id")
        if not id:
            return self.error("Invalid parameter, id is required")
        try:
            problem = Problem.objects.get(id=id, contest_id__isnull=False)
        except Problem.DoesNotExist:
            return self.error("Problem does not exists")
        ensure_created_by(problem.contest, request.user)
        if Submission.objects.filter(problem=problem).exists():
            return self.error("Can't delete the problem as it has submissions")
        # d = os.path.join(settings.TEST_CASE_DIR, problem.test_case_id)
        # if os.path.isdir(d):
        #    shutil.rmtree(d, ignore_errors=True)
        problem.delete()
        return self.success()


class MakeContestProblemPublicAPIView(APIView):
    @validate_serializer(ContestProblemMakePublicSerializer)
    @problem_permission_required
    def post(self, request):
        data = request.data
        display_id = data.get("display_id")
        if Problem.objects.filter(_id=display_id, contest_id__isnull=True).exists():
            return self.error("Duplicate display ID")

        try:
            problem = Problem.objects.get(id=data["id"])
        except Problem.DoesNotExist:
            return self.error("Problem does not exist")

        if not problem.contest or problem.is_public:
            return self.error("Already be a public problem")
        problem.is_public = True
        problem.save()
        # https://docs.djangoproject.com/en/1.11/topics/db/queries/#copying-model-instances
        tags = problem.tags.all()
        problem.pk = None
        problem.contest = None
        problem._id = display_id
        problem.visible = False
        problem.submission_number = problem.accepted_number = 0
        problem.statistic_info = {}
        problem.save()
        problem.tags.set(tags)
        return self.success()


class AddContestProblemAPI(APIView):
    @validate_serializer(AddContestProblemSerializer)
    def post(self, request):
        data = request.data
        try:
            contest = Contest.objects.get(id=data["contest_id"])
            problem = Problem.objects.get(id=data["problem_id"])
        except (Contest.DoesNotExist, Problem.DoesNotExist):
            return self.error("Contest or Problem does not exist")

        if contest.status == ContestStatus.CONTEST_ENDED:
            return self.error("Contest has ended")
        if Problem.objects.filter(contest=contest, _id=data["display_id"]).exists():
            return self.error("Duplicate display id in this contest")

        tags = problem.tags.all()
        problem.pk = None
        problem.contest = contest
        problem.is_public = True
        problem.visible = True
        problem._id = request.data["display_id"]
        problem.submission_number = problem.accepted_number = 0
        problem.statistic_info = {}
        problem.save()
        problem.tags.set(tags)
        return self.success()


class ExportProblemAPI(APIView):
    def choose_answers(self, user, problem):
        ret = []
        for item in problem.languages:
            submission = Submission.objects.filter(problem=problem,
                                                   user_id=user.id,
                                                   language=item,
                                                   result=JudgeStatus.ACCEPTED).order_by("-create_time").first()
            if submission:
                ret.append({"language": submission.language, "code": submission.code})
        return ret

    def process_one_problem(self, zip_file, user, problem, index):
        info = ExportProblemSerializer(problem).data
        info["answers"] = self.choose_answers(user, problem=problem)
        compression = zipfile.ZIP_DEFLATED
        zip_file.writestr(zinfo_or_arcname=f"{index}/problem.json",
                          data=json.dumps(info, indent=4),
                          compress_type=compression)
        problem_test_case_dir = os.path.join(settings.TEST_CASE_DIR, problem.test_case_id)
        with open(os.path.join(problem_test_case_dir, "info")) as f:
            info = json.load(f)
        for k, v in info["test_cases"].items():
            zip_file.write(filename=os.path.join(problem_test_case_dir, v["input_name"]),
                           arcname=f"{index}/testcase/{v['input_name']}",
                           compress_type=compression)
            if not info["spj"]:
                zip_file.write(filename=os.path.join(problem_test_case_dir, v["output_name"]),
                               arcname=f"{index}/testcase/{v['output_name']}",
                               compress_type=compression)

    @validate_serializer(ExportProblemRequestSerialzier)
    def get(self, request):
        problems = Problem.objects.filter(id__in=request.data["problem_id"])
        for problem in problems:
            if problem.contest:
                ensure_created_by(problem.contest, request.user)
            else:
                ensure_created_by(problem, request.user)
        path = f"/tmp/{rand_str()}.zip"
        with zipfile.ZipFile(path, "w") as zip_file:
            for index, problem in enumerate(problems):
                self.process_one_problem(zip_file=zip_file, user=request.user, problem=problem, index=index + 1)
        delete_files.send_with_options(args=(path,), delay=300_000)
        resp = FileResponse(open(path, "rb"))
        resp["Content-Type"] = "application/zip"
        resp["Content-Disposition"] = "attachment;filename=problem-export.zip"
        return resp


class ImportProblemAPI(CSRFExemptAPIView, TestCaseZipProcessor):
    request_parsers = ()

    def post(self, request):
        form = UploadProblemForm(request.POST, request.FILES)
        if form.is_valid():
            file = form.cleaned_data["file"]
            tmp_file = f"/tmp/{rand_str()}.zip"
            with open(tmp_file, "wb") as f:
                for chunk in file:
                    f.write(chunk)
        else:
            return self.error("Upload failed")

        count = 0
        with zipfile.ZipFile(tmp_file, "r") as zip_file:
            name_list = zip_file.namelist()
            for item in name_list:
                if "/problem.json" in item:
                    count += 1
            with transaction.atomic():
                for i in range(1, count + 1):
                    with zip_file.open(f"{i}/problem.json") as f:
                        problem_info = json.load(f)
                        serializer = ImportProblemSerializer(data=problem_info)
                        if not serializer.is_valid():
                            return self.error(f"Invalid problem format, error is {serializer.errors}")
                        else:
                            problem_info = serializer.data
                            for item in problem_info["template"].keys():
                                if item not in SysOptions.language_names:
                                    return self.error(f"Unsupported language {item}")

                        problem_info["display_id"] = problem_info["display_id"][:24]
                        for k, v in problem_info["template"].items():
                            problem_info["template"][k] = build_problem_template(v["prepend"], v["template"],
                                                                                 v["append"])

                        spj = problem_info["spj"] is not None
                        rule_type = problem_info["rule_type"]
                        test_case_score = problem_info["test_case_score"]

                        # process test case
                        _, test_case_id = self.process_zip(tmp_file, spj=spj, dir=f"{i}/testcase/")

                        problem_obj = Problem.objects.create(_id=problem_info["display_id"],
                                                             title=problem_info["title"],
                                                             description=problem_info["description"]["value"],
                                                             input_description=problem_info["input_description"][
                                                                 "value"],
                                                             output_description=problem_info["output_description"][
                                                                 "value"],
                                                             hint=problem_info["hint"]["value"],
                                                             test_case_score=test_case_score if test_case_score else [],
                                                             time_limit=problem_info["time_limit"],
                                                             memory_limit=problem_info["memory_limit"],
                                                             samples=problem_info["samples"],
                                                             template=problem_info["template"],
                                                             rule_type=problem_info["rule_type"],
                                                             source=problem_info["source"],
                                                             spj=spj,
                                                             spj_code=problem_info["spj"]["code"] if spj else None,
                                                             spj_language=problem_info["spj"][
                                                                 "language"] if spj else None,
                                                             spj_version=rand_str(8) if spj else "",
                                                             languages=SysOptions.language_names,
                                                             created_by=request.user,
                                                             visible=False,
                                                             difficulty=Difficulty.MID,
                                                             total_score=sum(item["score"] for item in test_case_score)
                                                             if rule_type == ProblemRuleType.OI else 0,
                                                             test_case_id=test_case_id
                                                             )
                        for tag_name in problem_info["tags"]:
                            tag_obj, _ = ProblemTag.objects.get_or_create(name=tag_name)
                            problem_obj.tags.add(tag_obj)
        return self.success({"import_count": count})


class FPSProblemImport(CSRFExemptAPIView):
    request_parsers = ()

    def _create_problem(self, problem_data, creator):
        if problem_data["time_limit"]["unit"] == "ms":
            time_limit = problem_data["time_limit"]["value"]
        else:
            time_limit = problem_data["time_limit"]["value"] * 1000
        template = {}
        prepend = {}
        append = {}
        for t in problem_data["prepend"]:
            prepend[t["language"]] = t["code"]
        for t in problem_data["append"]:
            append[t["language"]] = t["code"]
        for t in problem_data["template"]:
            our_lang = lang = t["language"]
            if lang == "Python":
                our_lang = "Python3"
            template[our_lang] = TEMPLATE_BASE.format(prepend.get(lang, ""), t["code"], append.get(lang, ""))
        spj = problem_data["spj"] is not None
        Problem.objects.create(_id=f"fps-{rand_str(4)}",
                               title=problem_data["title"],
                               description=problem_data["description"],
                               input_description=problem_data["input"],
                               output_description=problem_data["output"],
                               hint=problem_data["hint"],
                               test_case_score=problem_data["test_case_score"],
                               time_limit=time_limit,
                               memory_limit=problem_data["memory_limit"]["value"],
                               samples=problem_data["samples"],
                               template=template,
                               rule_type=ProblemRuleType.ACM,
                               source=problem_data.get("source", ""),
                               spj=spj,
                               spj_code=problem_data["spj"]["code"] if spj else None,
                               spj_language=problem_data["spj"]["language"] if spj else None,
                               spj_version=rand_str(8) if spj else "",
                               visible=False,
                               languages=SysOptions.language_names,
                               created_by=creator,
                               difficulty=Difficulty.MID,
                               test_case_id=problem_data["test_case_id"])

    def post(self, request):
        form = UploadProblemForm(request.POST, request.FILES)
        if form.is_valid():
            file = form.cleaned_data["file"]
            with tempfile.NamedTemporaryFile("wb") as tf:
                for chunk in file.chunks(4096):
                    tf.file.write(chunk)

                tf.file.flush()
                os.fsync(tf.file)

                problems = FPSParser(tf.name).parse()
        else:
            return self.error("Parse upload file error")

        helper = FPSHelper()
        with transaction.atomic():
            for _problem in problems:
                test_case_id = rand_str()
                test_case_dir = os.path.join(settings.TEST_CASE_DIR, test_case_id)
                os.mkdir(test_case_dir)
                score = []
                for item in helper.save_test_case(_problem, test_case_dir)["test_cases"].values():
                    score.append({"score": 0, "input_name": item["input_name"],
                                  "output_name": item.get("output_name")})
                problem_data = helper.save_image(_problem, settings.UPLOAD_DIR, settings.UPLOAD_PREFIX)
                s = FPSProblemSerializer(data=problem_data)
                if not s.is_valid():
                    return self.error(f"Parse FPS file error: {s.errors}")
                problem_data = s.data
                problem_data["test_case_id"] = test_case_id
                problem_data["test_case_score"] = score
                self._create_problem(problem_data, request.user)
        return self.success({"import_count": len(problems)})

# ai生成题目
class ProblemGenerateWithAIAPI(APIView):
    # permission_classes = [IsAdminUser]  # 只允许 admin 和 superadmin

    def post(self, request):
        serializer = GenerateProblemWithAISerializer(data=request.data)
        if not serializer.is_valid():
            return self.error(serializer.errors)
        prompt = serializer.validated_data['prompt']
        try:
            generated = generate_problem_by_ai(prompt)
        except Exception as e:
            return self.error(f"AI 生成失败: {str(e)}")
        # 验证生成的字段是否符合预期
        validate_serializer = GeneratedProblemSerializer(data=generated)
        if not validate_serializer.is_valid():
            return self.error(f"AI 返回数据格式错误: {validate_serializer.errors}")
        return self.success(generated)


def _get_topic_candidates():
    """获取教案知识点候选集（LessonPlan.title），即 Neo4j Topic 节点的中文名。
    AI 生成的标签必须严格取自该集合，才能让题目挂载到教案知识点体系。"""
    from lesson_plan.models import LessonPlan
    seen = set()
    candidates = []
    for name in LessonPlan.objects.exclude(title__in=['测试', '']).values_list("title", flat=True):
        name = (name or '').strip()
        if name and name not in seen:
            seen.add(name)
            candidates.append(name)
    return candidates


def auto_match_problem_tags(title, description, input_description, output_description):
    """用 LLM 从教案知识点中为题目匹配 2-5 个标签，返回标签名列表。
    导入 LOJ 题目时调用此函数替换原站英文标签，使题目挂载到教案知识点体系。"""
    existing_tags = _get_topic_candidates()
    if not existing_tags:
        return []

    tags_str = "\n".join([f"- {t}" for t in existing_tags])
    prompt = f"""你是一个编程题库智能标签助手。请根据以下题目信息，从给定的知识点列表中选择最合适的 2-5 个知识点作为标签。

【知识点列表】（必须严格从此列表中选取，不得编造列表外的标签）
{tags_str}

【题目信息】
标题：{title}
题目描述：{description[:1500]}
输入说明：{input_description[:500]}
输出说明：{output_description[:500]}

要求：
1. 只能从上面的【知识点列表】中选择，不得新增或翻译列表外的名称
2. 选 2-5 个最匹配的知识点
3. 仅返回 JSON 数组，不要包含任何其他文字或解释
4. 如果没有知识点匹配，返回空数组 []

示例返回：["动态规划", "背包问题", "贪心"]"""

    try:
        from aiChat.utils import ask_ai
        raw_response = ask_ai(prompt)
    except Exception:
        return []

    import re
    raw_response = re.sub(r'心智.*?```', '', raw_response, flags=re.DOTALL).strip()
    json_match = re.search(r'\[.*\]', raw_response, re.DOTALL)
    if not json_match:
        return []
    try:
        matched = json.loads(json_match.group())
    except json.JSONDecodeError:
        return []
    return [t for t in matched if isinstance(t, str) and t in existing_tags]


class MatchProblemTagsAPI(APIView):
    @problem_permission_required
    def post(self, request):
        title = request.data.get("title", "")
        description = request.data.get("description", "")
        input_description = request.data.get("input_description", "")
        output_description = request.data.get("output_description", "")

        existing_tags = _get_topic_candidates()
        if not existing_tags:
            return self.success({"tags": [], "message": "数据库暂无教案知识点，请先导入教案"})

        tags_str = "\n".join([f"- {t}" for t in existing_tags])

        prompt = f"""你是一个编程题库智能标签助手。请根据以下题目信息，从给定的知识点列表中选择最合适的 2-5 个知识点作为标签。

【知识点列表】（必须严格从此列表中选取，不得编造列表外的标签）
{tags_str}

【题目信息】
标题：{title}
题目描述：{description[:1500]}
输入说明：{input_description[:500]}
输出说明：{output_description[:500]}

要求：
1. 只能从上面的【知识点列表】中选择，不得新增或翻译列表外的名称
2. 选 2-5 个最匹配的知识点
3. 仅返回 JSON 数组，不要包含任何其他文字或解释
4. 如果没有知识点匹配，返回空数组 []

示例返回：["动态规划", "背包问题", "贪心"]"""

        try:
            from aiChat.utils import ask_ai
            raw_response = ask_ai(prompt)
        except Exception as e:
            return self.error(f"AI 服务调用失败：{str(e)}")

        import re
        raw_response = re.sub(r'<think>.*?</think>', '', raw_response, flags=re.DOTALL).strip()
        json_match = re.search(r'\[.*\]', raw_response, re.DOTALL)
        if not json_match:
            return self.success({"tags": [], "message": "AI 未找到匹配标签"})

        try:
            matched = json.loads(json_match.group())
        except json.JSONDecodeError:
            return self.success({"tags": [], "message": "AI 返回数据解析失败"})

        valid_tags = [t for t in matched if isinstance(t, str) and t in existing_tags]
        return self.success({"tags": valid_tags, "message": f"匹配到 {len(valid_tags)} 个标签" if valid_tags else "未匹配到标签"})


class ScrapeProblemAPI(APIView):
    @problem_permission_required
    def post(self, request):
        url = (request.data.get('url') or '').strip()
        if not url:
            return self.error('请输入题目链接')

        from problem.utils.scraper import parse_loj_url
        try:
            info = parse_loj_url(url)
        except ValueError as e:
            return self.error(str(e))

        return self.success(info)


class ParseLojJsonAPI(APIView):
    @problem_permission_required
    def post(self, request):
        raw = request.data.get('raw')
        if not raw:
            return self.error('请提供 LOJ API 返回的 JSON 数据')

        from problem.utils.scraper import parse_loj_api_json
        try:
            data = parse_loj_api_json(raw)
        except ValueError as e:
            return self.error(str(e))
        except Exception as e:
            return self.error(f'数据解析失败：{str(e)}')

        return self.success(data)


class FetchLojProblemAPI(APIView):
    """直接从 LOJ API 获取题目元数据（服务器端请求，无需手动 curl）。
    仅抓取题目信息，不下载测试点——测试点由 FetchLojTestcasesAPI 单独获取，
    以便前端分阶段显示进度（先“获取题目信息”，再“下载测试点”）。"""
    @problem_permission_required
    def post(self, request):
        url = (request.data.get('url') or '').strip()
        if not url:
            return self.error('请输入题目链接')

        from problem.utils.scraper import parse_loj_url, fetch_loj_problem, parse_loj_api_json
        try:
            info = parse_loj_url(url)
            problem_id = info['problem_id']
            raw = fetch_loj_problem(problem_id)
            data = parse_loj_api_json(raw)
            # 用 AI 从数据库已有标签匹配，替换 LOJ 原站英文标签
            data['tags'] = auto_match_problem_tags(
                data.get('title', ''), data.get('description', ''),
                data.get('input_description', ''), data.get('output_description', ''))
            return self.success(data)
        except ValueError as e:
            return self.error(str(e))
        except Exception as e:
            logger.exception("LOJ fetch failed")
            return self.error(f'获取题目失败：{str(e)}')


class FetchLojTestcasesAPI(APIView, TestCaseZipProcessor):
    """下载 LOJ 题目的测试点并处理，返回与 TestCaseAPI 一致的 {id, info, spj}。
    供前端在已获取题目元数据后单独请求，实现分阶段进度提示。
    任何失败都以 success + testcase_error 返回（不抛 500），便于前端给出明确提示。"""
    @problem_permission_required
    def post(self, request):
        url = (request.data.get('url') or '').strip()
        if not url:
            return self.error('请输入题目链接')

        from problem.utils.scraper import parse_loj_url, fetch_loj_testcases
        try:
            info = parse_loj_url(url)
            problem_id = info['problem_id']
        except ValueError as e:
            return self.error(str(e))

        try:
            zip_path = fetch_loj_testcases(problem_id)
            if not zip_path or not os.path.isfile(zip_path):
                return self.success({'testcase_count': 0,
                                     'testcase_error': '该题目未提供可下载的测试点文件，请手动上传'})
            test_case_score, test_case_id = self.process_zip(zip_path, spj=False)
            os.remove(zip_path)
            return self.success({
                'test_case_id': test_case_id,
                'test_case_score': test_case_score,
                'testcase_count': len(test_case_score),
                'spj': False,
            })
        except APIError as e:
            return self.success({'testcase_count': 0,
                                 'testcase_error': f'测试点解析失败：{e.msg}'})
        except Exception as e:
            logger.warning("LOJ testcases download failed for %s: %s", problem_id, e, exc_info=True)
            return self.success({'testcase_count': 0,
                                 'testcase_error': f'测试点下载失败：{str(e)}'})


class ImportLojProblemAPI(APIView, TestCaseZipProcessor):
    """从 LOJ 获取题目并直接导入到本 OJ（含测试点）"""
    @problem_permission_required
    @transaction.atomic
    def post(self, request):
        url = (request.data.get('url') or '').strip()
        if not url:
            return self.error('请输入题目链接')

        from problem.utils.scraper import parse_loj_url, fetch_loj_problem, parse_loj_api_json, fetch_loj_testcases
        try:
            info = parse_loj_url(url)
            problem_id = info['problem_id']
            raw = fetch_loj_problem(problem_id)
            data = parse_loj_api_json(raw)
        except ValueError as e:
            return self.error(str(e))
        except Exception as e:
            logger.exception("LOJ fetch failed")
            return self.error(f'获取题目失败：{str(e)}')

        # 使用 LOJ 原始题号作为 display_id
        display_id = str(data.get("problem_id", problem_id))
        if Problem.objects.filter(_id=display_id, contest_id__isnull=True).exists():
            return self.error(f'题目 {display_id} 已存在')

        # 下载测试点
        test_case_id = ''
        test_case_score = []
        testcase_count = 0
        try:
            zip_path = fetch_loj_testcases(problem_id)
            if zip_path and os.path.isfile(zip_path):
                test_case_score, test_case_id = self.process_zip(zip_path, spj=False)
                testcase_count = len(test_case_score)
                os.remove(zip_path)
        except APIError as e:
            logger.warning("LOJ testcases parse failed for %s: %s", problem_id, e.msg)
        except Exception as e:
            logger.warning("LOJ testcases download failed for %s: %s", problem_id, e, exc_info=True)

        # 创建题目
        problem = Problem.objects.create(
            _id=display_id,
            title=data['title'][:255] if data['title'] else f'LOJ #{problem_id}',
            description=data['description'] or '',
            input_description=data['input_description'] or '',
            output_description=data['output_description'] or '',
            samples=data['samples'],
            test_case_id=test_case_id,
            test_case_score=test_case_score,
            hint=data['hint'] or '',
            languages=list(SysOptions.language_names),
            template={},
            created_by=request.user,
            time_limit=data.get('time_limit', 1000),
            memory_limit=data.get('memory_limit', 256),
            spj=False,
            rule_type=ProblemRuleType.ACM,
            visible=True,
            difficulty=data.get('difficulty', 'Mid'),
            source=f'LOJ #{problem_id}',
        )

        # 用 AI 从数据库已有标签匹配（不导入 LOJ 原站英文标签）
        for tag_name in auto_match_problem_tags(
                data.get('title', ''), data.get('description', ''),
                data.get('input_description', ''), data.get('output_description', '')):
            tag, _ = ProblemTag.objects.get_or_create(name=tag_name)
            problem.tags.add(tag)

        # 同步到 Neo4j
        from submission.tasks import sync_problem_to_neo4j
        sync_problem_to_neo4j.send(problem.id)

        return self.success({
            'id': problem.id,
            '_id': problem._id,
            'title': problem.title,
            'testcase_count': testcase_count,
            'imported': True,
        })

