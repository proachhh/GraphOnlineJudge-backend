"""独立试题库适配。题干在发布时冻结，评判仅使用服务端保存的参考答案。"""
import json
from types import SimpleNamespace

from django.utils.html import strip_tags
from exercise.question_rules import BLANK_PATTERN, _grade_fill_blank, _parse_blank_list, choice_error, multiple_keys

from .models import ExamAnswer

KINDS = {"choice": "单选题", "multiple_choice": "多选题", "true_false": "判断题",
         "fill_blank": "填空题", "short_answer": "简答题"}


def serialize_bank(q):
    kind = q.question_type
    title = " ".join(strip_tags(q.content).split())
    content = {"id": -q.pk, "_id": f"Q{q.pk}", "title": title[:52] or KINDS[kind],
               "description": q.content, "problem_type": kind, "bank_question": True,
               "difficulty": q.difficulty, "tags": [q.topic] if q.topic else [],
               "languages": ["answer"], "default_score": q.default_score, "choices": []}
    answer = q.correct_answer or ""
    if kind in ("choice", "multiple_choice", "true_false"):
        # 仅允许下发选项编号和文字，忽略外部导入可能附带的答案标记。
        content["choices"] = [{"key": str(c.get("key", "")), "text": str(c.get("text", ""))}
                              for c in q.choices if isinstance(c, dict)]
        if kind == "multiple_choice":
            answer = multiple_keys(answer)
    if kind == "fill_blank":
        content["blank_count"] = len(BLANK_PATTERN.findall(q.content))
        answer = _parse_blank_list(answer)
    solution = {"answer": answer, "explanation": q.explanation or "", "grading_rule": q.grading_rule or {}}
    return content, solution


def check_key(content, solution):
    kind, key = content["problem_type"], solution["answer"]
    if not content["description"].strip():
        return "题干不能为空"
    if kind == "fill_blank":
        if not 1 <= len(key) <= 100 or len(key) != content["blank_count"] or any(not a.strip(" |") for a in key):
            return "请检查填空数量及答案"
    elif kind != "short_answer":
        return choice_error(kind, content["choices"], key)


def parse_value(item, code):
    kind = item.content["problem_type"]
    value = json.loads(code) if code else [] if kind in ("fill_blank", "multiple_choice") else ""
    keys = {c["key"] for c in item.content["choices"]}
    if kind in ("fill_blank", "multiple_choice"):
        if not isinstance(value, list) or any(not isinstance(x, str) or len(x) > 3000 for x in value):
            raise ValueError
        if kind == "multiple_choice":
            if len(set(value)) != len(value) or not set(value) <= keys:
                raise ValueError
        elif len(value) != item.content["blank_count"]:
            raise ValueError
    elif not isinstance(value, str) or len(value) > 20000 or (kind != "short_answer" and value and value not in keys):
        raise ValueError
    return value


def grade(item, value):
    kind = item.content["problem_type"]
    key = item.solution["answer"]
    if kind == "short_answer":
        return None, None
    if kind == "fill_blank":
        spec = SimpleNamespace(score=item.score, correct_answer=key, grading_rule=item.solution["grading_rule"])
        return _grade_fill_blank(spec, value)[:2]
    correct = set(value) == set(key) if kind == "multiple_choice" else value == key
    return correct, item.score if correct else 0


def answer_data(answer):
    return {"language": "answer", "code": json.dumps(answer.value, ensure_ascii=False, separators=(",", ":")),
            "revision": answer.revision, "unsubmitted": False, "answered": answer.answered,
            "updated_at": answer.updated_at.isoformat()}


def save_answer(participation, item, data):
    value = parse_value(item, data["code"])
    answer = participation.answers.filter(item=item).first()
    if answer and answer.value == value:
        return answer_data(answer)
    if answer and answer.revision != data["revision"]:
        return {"conflict": True, "current": answer_data(answer)}
    if not answer:
        answer = ExamAnswer(item=item, participation=participation, revision=0)
    answer.value = value
    answer.answered = any(v.strip() for v in value) if isinstance(value, list) else bool(value.strip())
    answer.correct, answer.score = grade(item, value) if answer.answered else (False, 0)
    answer.revision += 1
    answer.save()
    return answer_data(answer)
