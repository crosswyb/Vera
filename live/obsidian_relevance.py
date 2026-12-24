"""Lexical retrieval shared by the FTS and fallback paths. No guessed facts, embedding provider or network."""

import re
from pathlib import PurePosixPath
from unicodedata import normalize

# Ordinary question/function words have little evidentiary value. Keep numbers and negation in the text.
BOILER = re.compile(
    r"帮我|麻烦|请问|一下|是否|能否|可否|到底|怎样|怎么|如何|什么|哪些|哪个|为什么|有没有|能不能|之前|以前|上一次|这一次|一下子|我想知道|想了解|说明一下|关于|相关的|请查|搜一下|先前|里面|关于|的|了|吗|呢|吧|是|在|和|有|我|请|[\s，。！？；：、（）\[\]“”《》?/,;:()]+"
)
RUN = re.compile(r"[\u3400-\u9fff]+|[a-z0-9][a-z0-9_-]*")
# General language aliases, not project-specific topics or answers.
ALIASES = (
    ("含义", "定义", "意思", "释义"),
    ("负责", "责任人", "负责人"),
    ("截止", "期限", "最晚", "到期"),
    ("费用", "成本", "开支"),
    ("风险", "隐患"),
    ("冲突", "矛盾", "分歧"),
    ("流程", "步骤", "做法", "操作"),
    ("限制", "约束", "局限"),
    ("证据", "依据", "佐证"),
    ("结论", "定论"),
    ("前提", "条件"),
    ("验收", "验收标准"),
    ("指标", "衡量"),
    ("变更", "修改", "变动"),
    ("采购", "购买"),
    ("来源", "出处"),
    ("对照", "比较", "对比"),
    ("复查", "复核"),
    ("差别", "差异", "区别"),
    ("解决", "处理"),
    ("可用", "可行"),
    ("名称", "名字"),
)


def norm(s):
    return normalize("NFKC", s).casefold().strip()


def tokens(q):
    chunks = [
        (w,)
        if w.isascii() or len(w) < 2
        else tuple(w[i : i + 2] for i in range(len(w) - 1))
        for p in BOILER.split(norm(q))
        for w in RUN.findall(p)
    ]
    return tuple(dict.fromkeys(w for chunk in chunks for w in chunk))


def features(q):
    q = norm(q)
    primary = tokens(q)
    equivalents = {
        a: b
        for group in ALIASES
        for a in group
        if a in q
        for b in [tuple(x for x in group if x != a)]
    }
    aliases = tuple(
        dict.fromkeys(
            w for group in equivalents.values() for x in group for w in tokens(x)
        )
    )
    return primary, aliases


def score(q, features, path, body):
    q = norm(q)
    title = norm(PurePosixPath(path).stem)
    text = norm(body)
    if not q or not text:
        return 0.0
    if q in text:
        return 15.0 + (3 if q in title else 0)
    if len(q) == 1:
        return 0.0
    words, others = features
    if not words:
        return 0.0
    got = [w for w in words if w in text or w in title]
    matched = set(got)
    extra = {w for w in others if w in text or w in title}
    marks = sum(
        1.8 if w.isascii() or len(w) > 2 else (1 if len(w) > 1 else 0.25)
        for w in matched
    )
    # Multi-fragment queries need more than a stray letter, intent synonym or generic character.
    strong = sum(1 for w in matched if w.isascii() or len(w) > 1)
    if not strong and not (len(words) <= 2 and extra):
        return 0.0
    if (
        len(words) >= 5
        and strong < 2
        and not extra
        and not any(w.isascii() and len(w) > 2 for w in matched)
    ):
        return 0.0
    if not matched and not extra:
        return 0.0
    return (
        (marks + min(len(extra), 2) * 0.55) / max(len(words), 1)
        + min(2.5, sum(w in title for w in matched) * 0.55)
        + min(2.5, marks * 0.18)
    )
