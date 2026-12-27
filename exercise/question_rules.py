"""独立试题库、题集和班级考试共用的题型校验与填空判分。"""
import json
import re

EXAM_ONLY_TYPES = {"true_false", "multiple_choice"}


def multiple_keys(value):
    return [v for v in re.split(r"[,，\s]+", value.strip()) if v]


def choice_error(kind, choices, answer):
    if not isinstance(choices, list) or any(not isinstance(c, dict) for c in choices):
        return "请检查选项格式"
    keys = [c.get("key") for c in choices]
    if (not all(isinstance(k, str) and k.strip() for k in keys) or
            len(set(keys)) != len(keys) or len(keys) < 2 or
            any(not isinstance(c.get("text"), str) or not c["text"].strip() for c in choices) or
            (kind == "true_false" and len(keys) != 2)):
        return "请检查选项"
    if kind == "multiple_choice":
        if (not isinstance(answer, list) or len(set(answer)) < 2 or
                len(set(answer)) != len(answer) or not set(answer) <= set(keys)):
            return "多选题须有至少两个正确选项"
    elif answer not in keys:
        return "请设置正确选项"


# 填空题：题干中用连续三个及以上的下划线表示一个空
BLANK_PATTERN = re.compile(r'_{3,}')
# 填空题判分规则的默认值：按空给分、区分大小写、仅忽略首尾空格
FILL_BLANK_RULE_DEFAULT = {'per_blank': True, 'ignore_case': False, 'space_mode': 'trim'}
SPACE_MODES = ('ignore', 'trim', 'strict')


def _normalize_fill_blank_rule(rule):
    """校验填空题判分规则，只保留合法的配置项。"""
    if not isinstance(rule, dict):
        return {}
    out = {}
    if 'per_blank' in rule:
        out['per_blank'] = bool(rule['per_blank'])
    if 'ignore_case' in rule:
        out['ignore_case'] = bool(rule['ignore_case'])
    if rule.get('space_mode') in SPACE_MODES:
        out['space_mode'] = rule['space_mode']
    return out


def _parse_blank_list(value):
    """把填空题答案解析为字符串数组，兼容数组、JSON 字符串和每行一个空的纯文本。"""
    if isinstance(value, (list, tuple)):
        return [str(x) for x in value]
    text = '' if value is None else str(value).strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, list):
        return [str(x) for x in parsed]
    return [line.strip() for line in text.splitlines() if line.strip()]


def _grade_fill_blank(question, answer, default_rule=None):
    """填空题判分，单题规则优先于题集默认规则。返回 (is_correct, score, 每空是否正确)。"""
    rule = dict(FILL_BLANK_RULE_DEFAULT)
    rule.update(_normalize_fill_blank_rule(default_rule))
    rule.update(_normalize_fill_blank_rule(question.grading_rule))

    expected = _parse_blank_list(question.correct_answer)
    given = _parse_blank_list(answer)
    total = len(expected)
    if total == 0:
        return False, 0, []

    def normalize(text):
        if rule['space_mode'] == 'ignore':
            text = re.sub(r'\s+', '', text or '')
        elif rule['space_mode'] == 'trim':
            text = (text or '').strip()
        return text.lower() if rule['ignore_case'] else text

    details = []
    correct_count = 0
    for idx, expected_text in enumerate(expected):
        # 每个空可以有多个可选答案，用 | 分隔
        alternatives = {normalize(a) for a in str(expected_text).split('|')} - {''}
        given_text = normalize(given[idx]) if idx < len(given) else ''
        is_blank_correct = given_text in alternatives
        correct_count += is_blank_correct
        details.append({'correct': is_blank_correct})

    if not rule['per_blank']:
        earned = question.score if correct_count == total else 0
    else:
        earned = int(question.score * correct_count / total + 0.5)
    return correct_count == total, earned, details
