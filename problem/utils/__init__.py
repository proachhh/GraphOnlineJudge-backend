import re
from functools import lru_cache


TEMPLATE_BASE = """//PREPEND BEGIN
{}
//PREPEND END

//TEMPLATE BEGIN
{}
//TEMPLATE END

//APPEND BEGIN
{}
//APPEND END"""


@lru_cache(maxsize=100)
def parse_problem_template(template_str):
    prepend = re.findall(r"//PREPEND BEGIN\n([\s\S]+?)//PREPEND END", template_str)
    template = re.findall(r"//TEMPLATE BEGIN\n([\s\S]+?)//TEMPLATE END", template_str)
    append = re.findall(r"//APPEND BEGIN\n([\s\S]+?)//APPEND END", template_str)
    return {"prepend": prepend[0] if prepend else "",
            "template": template[0] if template else "",
            "append": append[0] if append else ""}


@lru_cache(maxsize=100)
def build_problem_template(prepend, template, append):
    return TEMPLATE_BASE.format(prepend, template, append)


# 编程填空题：代码模板中用连续三个及以上的下划线表示一个空
CODE_BLANK_PATTERN = re.compile(r"_{3,}")
# 单个空位允许的最大长度、单题允许的最大空位数
MAX_BLANK_LENGTH = 200
MAX_BLANK_COUNT = 30


def count_code_blanks(template):
    return len(CODE_BLANK_PATTERN.findall(template or ""))


def validate_blank_content(blank, index):
    """校验学生填入空位的内容，返回错误信息或 None。

    空位只允许放入单行代码，不允许注释符、续行符和控制字符，
    防止学生借空位注释掉或改写模板中的固定代码。
    """
    if re.search(r"[\x00-\x08\x0a-\x1f\x7f]", blank):
        return f"第 {index + 1} 空的内容不能包含换行或控制字符"
    if "/*" in blank or "*/" in blank:
        return f"第 {index + 1} 空的内容不能包含块注释符 /* 或 */"
    if "\\" in blank:
        return f"第 {index + 1} 空的内容不能包含续行符"
    if blank.lstrip().startswith(("#", "//")):
        return f"第 {index + 1} 空的内容不能以注释符开头"
    if len(blank) > MAX_BLANK_LENGTH:
        return f"第 {index + 1} 空的内容不能超过 {MAX_BLANK_LENGTH} 个字符"
    return None


def build_fill_blank_code(template, blanks):
    """把空位内容填进代码模板。只用切分和字符串拼接，不经过任何正则替换或格式化。"""
    pieces = CODE_BLANK_PATTERN.split(template)
    code = pieces[0]
    for blank, piece in zip(blanks, pieces[1:]):
        code += blank + piece
    return code


def build_fill_blank_submission(problem, language, blanks):
    """校验编程填空题的空位内容并拼出完整代码，返回 (code, 错误信息)。"""
    template = problem.template.get(language, "")
    expected = count_code_blanks(template)
    blanks = blanks if isinstance(blanks, list) else []
    if len(blanks) != expected:
        return None, f"本题需要填写 {expected} 个空，但提交了 {len(blanks)} 个"
    for index, blank in enumerate(blanks):
        if not isinstance(blank, str):
            return None, f"第 {index + 1} 空的内容格式不正确"
        error = validate_blank_content(blank, index)
        if error:
            return None, error
    return build_fill_blank_code(template, blanks), None
