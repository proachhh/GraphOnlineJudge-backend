"""按配额组卷；考生端乱序与学生实际看到的选项编号保持一致。"""
import random
from string import ascii_uppercase

from rest_framework import serializers

from exercise.models import QuestionBank
from problem.models import ProblemTag
from .access import SchoolAPIView
from .bank_items import KINDS, check_key, serialize_bank
from .grants import covers_classes
from .publishing import bank, load_questions, options, PlanError, validate_program


def ordered_items(participation, items):
    if options(participation.exam).get("shuffle_questions"):
        random.Random(str(participation.shuffle_seed)).shuffle(items)
    return items


def display_choices(participation, item):
    """仅修改本次请求的题目实例。按显示编号存答案，判分与复查使用同一映射。"""
    kind = item.content["problem_type"]
    if kind not in ("choice", "multiple_choice") or not options(participation.exam).get("shuffle_choices"):
        return
    choices = list(item.content["choices"])
    random.Random(f"{participation.shuffle_seed}:{item.bank_id}").shuffle(choices)
    labels = {c["key"]: ascii_uppercase[i] if i < 26 else str(i+1) for i, c in enumerate(choices)}
    item.content = dict(item.content, choices=[dict(c, key=labels[c["key"]]) for c in choices])
    key = item.solution["answer"]
    correct = [labels[k] for k in key] if isinstance(key, list) else labels[key]
    item.solution = dict(item.solution, answer=correct)


PROGRAMS = {"traditional": "traditional", "function": "function", "code_blank": "fill_blank"}


class Quota(serializers.Serializer):
    kind = serializers.ChoiceField(choices=[*PROGRAMS, *KINDS])
    topic = serializers.CharField(allow_blank=True, max_length=128, default="")
    difficulty = serializers.ChoiceField(choices=["Low", "Mid", "High", ""], default="")
    count = serializers.IntegerField(min_value=1, max_value=200)
    score = serializers.IntegerField(min_value=1, max_value=10000)


class Blueprint(serializers.Serializer):
    class_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), allow_empty=False)
    paper_count = serializers.IntegerField(min_value=1, max_value=10)
    distinct = serializers.BooleanField(default=False)
    quotas = Quota(many=True, allow_empty=False)


def candidates(rule):
    kind = rule["kind"]
    program = kind in PROGRAMS
    if program:
        qs = bank().filter(problem_type=PROGRAMS[kind])
    else:
        qs = QuestionBank.objects.filter(question_type=kind)
    if rule["topic"]:
        qs = qs.filter(**{("tags__name" if program else "topic"): rule["topic"]})
    if rule["difficulty"]:
        qs = qs.filter(difficulty=rule["difficulty"])
    if program:
        for q in qs.only("id", "_id", "template", "languages", "test_case_id", "test_case_score", "problem_type").iterator():
            try:
                validate_program(q)
            except PlanError:
                continue
            yield q.pk
    else:
        for q in qs.iterator():
            if not check_key(*serialize_bank(q)):
                yield -q.pk


def match_slots(slots, pools):
    """增广路径匹配，避免宽泛条件先抽走某一小类的唯一候选题。"""
    owner = {}
    assigned = {}

    def assign(slot, seen):
        for pid in pools[slots[slot]]:
            if pid in seen:
                continue
            seen.add(pid)
            if pid not in owner or assign(owner[pid], seen):
                owner[pid] = slot
                assigned[slot] = pid
                return True
        return False

    for i in sorted(range(len(slots)), key=lambda k: len(pools[slots[k]])):
        if not assign(i, set()):
            raise PlanError(f"第 {slots[i]+1} 条规则与其他规则重叠，可用题目不足。请放宽条件或减少题量")
    return [assigned[i] for i in range(len(slots))]


def assemble(data):
    quotas, papers = data["quotas"], data["paper_count"]
    if sum(q["count"] for q in quotas) * papers > 200:
        raise PlanError("所有套卷合计不能超过 200 道题")
    slots, pools = [], []
    for i, rule in enumerate(quotas):
        pool = list(candidates(rule))
        need = rule["count"] * (papers if data["distinct"] else 1)
        if len(pool) < need:
            raise PlanError(f"第 {i+1} 条规则需要 {need} 题，只有 {len(pool)} 道可发布的题目")
        pools.append(pool)
        slots.extend([i] * rule["count"])
    items = []
    for batch in range(1 if data["distinct"] else papers):
        for pool in pools:
            random.shuffle(pool)
        sequence = slots * (papers if data["distinct"] else 1)
        for i, pid in enumerate(match_slots(sequence, pools)):
            paper = batch + i // len(slots) + 1 if papers > 1 else 0
            items.append(dict(problem_id=pid, paper_index=paper, score=quotas[sequence[i]]["score"]))
    questions = load_questions(items)
    for item in items:
        pid = item["problem_id"]
        content, answer = questions[pid]
        item["question"] = dict(content, solution=answer) if pid < 0 else content
    return items


class AssembleAPI(SchoolAPIView):
    def get(self, request):
        if not request.user.is_teacher_or_admin():
            return self.error("只有教师可以组卷")
        topics = set(ProblemTag.objects.filter(problem__in=bank()).values_list("name", flat=True))
        topics.update(QuestionBank.objects.filter(question_type__in=KINDS).values_list("topic", flat=True))
        return self.success(sorted(filter(None, topics)))

    def post(self, request):
        form = Blueprint(data=request.data)
        if not form.is_valid():
            return self.error("请核对组卷班级、题型、题数和每题分值")
        data = form.validated_data
        if not request.user.is_teacher_or_admin() or not covers_classes(request.user, data["class_ids"]):
            return self.error("只能为自己管理的班级组卷")
        try:
            return self.success(assemble(data))
        except PlanError as error:
            return self.error(str(error))
