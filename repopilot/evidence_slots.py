"""Allocate a bounded supplement to distinct evidence needs."""
import re
from .gap_retrieval import eligible

IMPLEMENT = re.compile(r"实现|校验|验证|检查|实现位置|implement|validat|check", re.I)
TEST = re.compile(r"测试|用例|\btests?\b", re.I)
DEFAULT = re.compile(r"默认|default", re.I)
CALLER = re.compile(r"调用|选择|决定|优先|覆盖|caller|override|precedence", re.I)


def overlaps(item, others):
    for other in others:
        if item["path"] == other["path"]:
            width = min(item["end"], other["end"]) - max(item["start"], other["start"]) + 1
            if width >= .8 * min(item["end"]-item["start"]+1, other["end"]-other["start"]+1):
                return True
    return False


def allocate(index, paths, question, query, ranked, initial):
    lanes = []
    if IMPLEMENT.search(question) and TEST.search(question):
        lanes.extend([("code", "implementation validate check"), ("tests", "test assert expect")])
    if DEFAULT.search(question) and CALLER.search(question):
        lanes.extend([("any", "const default fallback"), ("code", "caller select override use")])
    selected = []
    for kind, terms in lanes:
        options = index.passages(paths, query + " " + terms)
        for c in options:
            if eligible(c["path"], kind) and not overlaps(c, initial + selected):
                selected.append(c)
                break
    for c in ranked:
        if len(selected) >= 8:
            break
        if not overlaps(c, initial + selected):
            selected.append(c)
    return selected
