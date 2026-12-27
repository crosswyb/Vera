"""Local transcript evidence for active questions. This module makes no model calls."""

import functools
import heapq
import json
import re
import sqlite3
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher

from live.memory_preferences import folded, mentions
from live.source_reader import relevance_terms
from live.store import LiveError, _FTS_ASCII_WORD_RE, _FTS_CJK_RUN_RE, require

_SQLITE_IN_CHUNK = 500


_READABLE = {"active", "ended"}
_QUOTED = re.compile(r"《[^》]*》|「[^」]*」|『[^』]*』|“[^”]*”|\"[^\"]*\"")
_CURRENT = re.compile(r"本场|本次|本会|这(?:一)?场|这次(?:会议|讨论|评审)|\b(?:this|current) meeting\b", re.I)
_LAST_TIME = r"上(?:一|几)?次"
_DECISION_LOOKUP = (
    r"(?:怎么|如何|怎样|是否|有没有)(?:说|定|谈|讨论|约定|规定|决定|确定|确认|定义|叫|称呼|解释|处理|做)|"
    r"(?:说|定|讨论|决定|谈|提|确认|约定)了(?:什么|哪些|吗)|(?:提到|明确|定下)(?:过|了)?(?:什么|哪些|吗)|"
    r"(?:是不是|指的是|是指|是)(?:什么|谁|多少|几时|哪(?:个|天))|"
    r"谁(?:负责|牵头|审批)|(?:结论|决定|口径|含义|安排|定义|负责人)(?:是什么|[？?]|$)"
)
_RELATIVE_HISTORY = re.compile(
    _LAST_TIME + r"(?:的)?(?:会议|例会|评审会|讨论会|工作会|那场)|上一场|上场会议|"
    r"上周.{0,8}(?:会议|评审|讨论)|昨天.{0,6}(?:会议|评审|讨论)|"
    r"(?:^|[，,；;。？！?！]\s*)(?:(?:那(?:么)?|想问|我想问|请问|请告诉我)[，,、：:\s]*)?"
    + _LAST_TIME + r"[^，,；;。？！?！]{0,80}(?:" + _DECISION_LOOKUP + r")|"
    r"\blast meeting\b|\b(?:what|how|who|when) (?:did|was|were|is) [^?.!]{0,70}\blast time\b", re.I)
_TOPICAL_HISTORY_DECISION = re.compile(
    r"(?:^|[，,；;。？！?！]\s*)(?:那(?:么)?[，,、：:\s]*|请问\s*)?"
    r"[\w .·-]{1,40}?" + _LAST_TIME + r"[\w .·-]{0,36}?"
    r"(?:怎么|如何|怎样)(?:(?:定|决定|确定|约定|确认)(?:下(?:来)?|的|下来的?)?|拍板(?:的)?)"
    r"[？?。！!\s]*$", re.I)
_ARCHIVE_SCOPE = re.compile(
    r"(?:往期(?:的)?(?:会议|讨论|例会)?|历史(?:的)?会议|此前的会议|过去的会议|以前的会议)"
    r"(?:[里上中]|有没|有没有|都(?:说|定|怎么)|是怎么|怎么|定了|说了|提到|关于)|"
    r"\b(?:in|from|across) (?:the )?(?:previous|past|earlier|prior) meetings?\b", re.I)
_DENIED_LOOKUP = re.compile(
    r"(?:不用|不需要|不要|别|无需|不必|禁止|不想)\s*(?:再|去|先)?\s*"
    r"(?:查|找|搜索|检索|看|回顾|回看|参考|引用|比对|对照|对比|用)|"
    r"\b(?:don't|do not|no need to)\s+(?:look up|look at|search|check|review|reference|use)\b|\bignore\b", re.I)
_HISTORY_DENIAL = re.compile(
    r"(?:不用|不需要|不要|别|无需|不必|禁止|不想)\s*(?:再|先)?\s*(?:上(?:一|几)?次|上一场|往期|历史|过去)|"
    r"\b(?:no|don't|do not)\b.{0,22}\b(?:previous|past|earlier|last|prior)\b", re.I)
_HISTORY_ACTION = re.compile(
    r"(?:查(?:一下|找|看|看一下)?|对照|回顾|回看|找(?:一下)?|比对).{0,10}"
    r"(?:上次|上一场|往期|历史会议|过去的会议|以前的会议|上周|昨天)|"
    r"(?:(?:跟|和|与|对比).{0,6}(?:上次|往期))|"
    r"\b(?:find|search|check|review|look up)\b.{0,25}\b(?:previous|past|earlier|prior) meetings?\b", re.I)
_DATE = re.compile(
    r"(?<![A-Za-z0-9])(?:(?P<year>20\d{2}|19\d{2})\s*[年./-]\s*)?"
    r"(?P<month>\d{1,2})\s*[月./-]\s*(?P<day>\d{1,2})(?:\s*[日号])?(?!\d)")
_COMPACT_DATE = re.compile(
    r"(?<![A-Za-z0-9])(?:(?P<year>20\d{2}|19\d{2}))?(?P<month>0[1-9]|1[0-2])(?P<day>\d{2})(?![A-Za-z0-9])")
_DATE_MEETING = re.compile(
    r"^(?:那[场次]?(?:的)?|(?:那天|当日|当天)(?:的)?|的)?\s*(?:的)?\s*(?:会|评审|讨论|例会|开会|meeting\b)"
    r"|(?:会|评审|讨论|例会|开会|meeting)\s*(?:在|是|on)?\s*$", re.I)
_TIME_SCOPE = re.compile(r"昨天|上周")
_NAMED_PREFIX = re.compile(
    r"(?:^|[，,；;：:\s])(?:请|帮我|麻烦)?\s*(?:查(?:一下|找|看)?|回顾|回看|比对|find|check|look up)"
    r"\s*[《「『“\"]?\s*$", re.I)
_NAMED_SUFFIX = re.compile(
    r"^(?:那场|的?(?:会[上中里]|(?:会议|例会)(?:[上中里]|纪要|记录))|(?:meeting|minutes)\b)", re.I)
_MEETING_TITLE = re.compile(r"(?:周会|月会|例会|早会|晨会|会议|评审(?:会)?|讨论会|沟通会|复盘会|\bmeeting)\s*$", re.I)
_NAMED_INQUIRY = re.compile(
    r"^(?:当时|里|中|说了|提到|讲了|聊了|讨论了|总结了|梳理|"
    r"怎么|如何|定了|定的|最后|最终|决定|"
    r"的?(?:结论|决议|核心|要点|重点|总结|纪要|摘要|概要|概览|内容|主要|关键|议题|安排|行动|待办))", re.I)
_TITLE_QUOTES = {"《": "》", "「": "」", "『": "』", "“": "”", '"': '"'}
_TITLE_TOKEN = re.compile(r"[A-Za-z0-9]+|[\u4e00-\u9fff]+|[^\sA-Za-z0-9\u4e00-\u9fff]+")
_MULTI_SCOPE = re.compile(r"对比|比较|对照|比对|历次|各场|多场|跨会|全部会议|所有会议|变化|变更|\b(?:compare|across|changes)\b", re.I)
_EXPLICIT_MULTI = re.compile(
    r"历次(?:会|评审|讨论)|各场|多场|两(?:场|次)(?:会|评审|讨论)|这(?:两|几)场|最近(?:几|数)场|跨(?:场|会)|"
    r"(?:全部|所有)会议|\bacross (?:all |multiple |both )?(?:past )?meetings?\b", re.I)
_OVERVIEW_WORDS = re.compile(
    r"汇总|总结|梳理|整理|一下|帮我|看看|说了(?!算)|说什么|讲什么|聊啥|谈什么|做了|定了|有什么|有哪些|什么|啥|"
    r"后续|下一步|行动(?:项|安排)?|待办|安排|结论|决定|要点|重点|主要|的|都|"
    r"核心|内容|概要|概览|纪要|摘要|复盘|回顾|讲了|聊了|谈了|讨论了|关键|全貌|"
    r"大概|大意|主题|议题|这(?:场|次|个)|那(?:场|次|个)|这(?=会议?)|那(?=会议?)|会议")
_OVERVIEW_INTENT = re.compile(
    r"汇总|总结|梳理|整理|要点|重点|核心|内容|概要|概览|纪要|摘要|复盘|回顾|"
    r"说了(?!算)|说什么|讲了|讲什么|聊了|聊啥|谈了|谈什么|讨论了|主要|关键|全貌|大概|大意|主题|议题")
_OVERVIEW_SUBJECT_BLOCK = re.compile(r"[谁他她它]")
# A finished policy card is not a record of an event, attribution or vote.
# These cues supplement the same title/date/history recognizers used for actual
# archive retrieval; they never authorize sending a transcript.
_FACT_OR_ATTRIBUTION = re.compile(
    r"谁|哪(?:次|场|天)|原话|逐字|引文|录音|转写|发言|提案人|责任人|负责人|"
    r"会议|纪要|说过|何时|什么时候|当时|当天|昨天|上(?:周|月|次|一场)|此前|先前|那天|"
    r"(?:是否|有没有)(?:已经|曾|最终|真的|正式|按期|实际|完成|通过|签字)|"
    r"(?:到底|最终|最后|实际|曾经|已经|当初)(?:是怎么|怎么|定了|确定|决定|拍板|签了|完成|通过|提交|说|做)|"
    r"(?:谁来|哪位|哪一位)|怎么(?:定|拍板|决定|确认)的|何日|有无(?:表决|定稿)|"
    r"\b(?:who|when|meeting|minutes|quote|quotation|said|actually|"
    r"whoever|in (?:the )?last|what (?:did|was|were)|has .{1,50} already)\b", re.I)
_FOLLOWUP = re.compile(
    # Inherit a previous meeting only when the question has no independent topic.
    r"(?:(?:那(?:么)?|然后|也就是说)[，,、：:\s]*)?"
    r"(?:(?:(?:这|那)(?:个(?:方案|决定|安排|口径|概念|词)?|件事|项决定|一步)"
    r"|它|刚才(?:提到|说)的(?:方案|决定|安排|口径|概念|词)?)[，,、：:\s的]*)?"
    r"(?:"
    r"谁(?:来|具体|主要)?(?:负责|牵头|审批|执行|落实)(?:的)?|谁是负责人|负责人(?:是谁|呢)|"
    r"(?:(?:接下来|下一步|后续)[，,、：:\s]*)?(?:具体)?(?:怎么|如何)(?:办|干|做|执行|落实|处理|安排|推进|交付|实施|理解)|"
    r"(?:是)?(?:什么(?:意思|含义)|指什么)|(?:具体|原来)?是什么意思|"
    r"(?:什么时候|何时)(?:开始|完成|交付|上线|到期|执行|生效)?|(?:期限|截止时间|交付时间)(?:是)?(?:什么|哪天)|"
    r"(?:有|需要|要满足|适用|受限于|包括)(?:什么|哪些)(?:条件|限制|范围|例外|要求)|"
    r"(?:的)?(?:适用条件|适用范围|前提|限制|原因|下一步)(?:是)?(?:什么|哪些)|"
    r"在什么情况下适用|还(?:有|要做)什么|还有呢|然后呢|为什么|"
    r"(?:能|可以)?(?:具体)?(?:展开|细说|再说|举例)(?:说说|一下|一点|说明)?"
    r")[吗呢]?"
    r"|(?:and\s+)?(?:who\s+(?:owns it|is responsible(?: for it)?|will lead(?: it)?)"
    r"|when\s+(?:is it due|will it (?:start|finish))|why|how\s+do we (?:proceed|do it)"
    r"|what\s+(?:does (?:it|that) mean|about (?:it|that)|comes next)|deadline)", re.I)
_DECISION = re.compile(
    r"属实|最终|定案|确认|就按|决定|统一(?:为|按|用|口径)|修正|收回|不(?:再)?(?:采用|考虑|做)|"
    r"改成|改为|由.{1,14}(?:负责|牵头)|先.{1,22}再|"
    r"\b(?:decided|agreed|adopt(?:ed)?|final decision|assigned to|will lead|use instead)\b", re.I)
_FILLER = re.compile(
    r"帮我|请问|请你|查一下|看一下|查询|告诉我|上一次|上次|往期|历史会议|此前|过去|"
    r"这次会议|本次会议|本场会议|上一场|本场|本次|这场|会议|例会|"
    r"最终(?:确定|决定|定下)?|正式(?:确定|决定)?|怎么(?:定下|确定|决定|解释)?|如何(?:理解|确定|决定)?|"
    r"什么意思|含义是什么|是什么意思|的意思|的含义|接下来|下一步|具体(?:怎么做)?|"
    r"是什么|哪些|什么|为何|为什么|当时|是指|是不是|是否|定下来|定下来的?|定的|决定了|"
    r"\b(?:this|current|past|earlier|last|previous|prior|time|meeting|meetings|"
    r"what|how|was|were|the|of|a|is|final|did|we|mean|decide|decision|decided|on|in|"
    r"who|when|which|why|please|find)\b", re.I)
_WORDS = re.compile(r"[a-z0-9][a-z0-9_.-]+|[\u4e00-\u9fff]{2,}")
_COMMON_TERMS = {"验收", "决定", "方案", "安排", "进展", "结论", "流程", "讨论", "采用", "负责",
                 "同意", "交付", "确认", "口径", "定了", "样的", "说了", "完成", "好了", "根据",
                 "项目", "怎么", "题是", "谁来", "牵头", "来牵", "什么时候", "时候", "那么",
                 "这个", "那个", "谁负", "了吗", "方式", "定成",
                 "delivery", "plan", "owner", "decide", "latest"}
_TITLE_GENERIC_WORDS = re.compile(
    r"周会|月会|例会|早会|晨会|会议|评审会?|讨论会?|沟通会?|复盘会?|培训|\bmeeting\b", re.I)
_PARTICLES = re.compile(r"[的了吗呢啊吧嘛]+")
_BATCH = 128
_EXCERPT_CHARS = 650
_NORMAL_LIMIT = 10
_OVERVIEW_LIMIT = 14
_EXPANDED_LIMIT = 18
_HISTORY_LIMIT = 6
_DEDUP_STRIP = re.compile(r"[\s，,。\.！!？?、；;：:（）()\"'“”‘’]+")
_SENTENCE_END = ("。", "！", "？", "!", "?", "；", ";", "”", "\"")
_FTS_PHASE1_LIMIT = 200
_FTS_PHASE2_LIMIT = 400
_FTS_PHASE1_MIN_MEETINGS = 8
_FTS_RARE_DF_CAP = 250
_FTS_SELECTIVE_DF_BUDGET = 800
_FTS_DF_PROBE_MAX_TOKENS = 24
_FTS_BM25_MAX_DF = 2000
# Restrict size-only ranking to a single pair of assigned Han characters.
# unicode61 may fold Latin accents or case into additional occurrences.
_FTS_SINGLE_BIGRAM = re.compile(r'"([\u4e00-\u9fa5]{2})"')
_SIMPLE_CASE_SAFE = re.compile(r"^[\x00-\x7f\u3000-\u303f\u4e00-\u9fff\uff01-\uff20\uff3b-\uff40\uff5b-\uff65]*$")


class _TitleMatcher:
    __slots__ = ("_title", "_compact_lower", "_simple_case", "_compiled")

    def __init__(self, title, compact):
        self._title = title
        self._compact_lower = compact.lower()
        self._simple_case = _SIMPLE_CASE_SAFE.match(compact) is not None
        self._compiled = None

    def _regex(self):
        compiled = self._compiled
        if compiled is None:
            tokens = _TITLE_TOKEN.findall(self._title)
            pattern = r"\s*".join(re.escape(token) for token in tokens)
            if tokens[0][0].isascii() and tokens[0][0].isalnum():
                pattern = r"(?<![A-Za-z0-9])" + pattern
            if tokens[-1][-1].isascii() and tokens[-1][-1].isalnum():
                pattern = pattern + r"(?![A-Za-z0-9])"
            compiled = re.compile(pattern, re.I)
            self._compiled = compiled
        return compiled

    @property
    def pattern(self):
        return self._regex().pattern

    def may_match(self, question_compact_lower, question_simple_case):
        if self._simple_case and question_simple_case:
            return self._compact_lower in question_compact_lower
        return True

    def finditer(self, text):
        return self._regex().finditer(text)

    def search(self, text):
        return self._regex().search(text)

    def sub(self, repl, text):
        return self._regex().sub(repl, text)


@functools.lru_cache(maxsize=64)
def _question_compact_key(question):
    compact = "".join(question.split())
    return compact.lower(), _SIMPLE_CASE_SAFE.match(compact) is not None


def _day(stamp):
    return datetime.fromtimestamp(stamp).date()


@functools.lru_cache(maxsize=2048)
def _title_pattern(title):
    stripped = title.strip()
    compact = "".join(stripped.split())
    if not compact:
        return None
    return _TitleMatcher(stripped, compact)


def _date_range(question, reference_day):
    """Return the matching local dates. An empty range represents an invalid date."""
    if match := (_DATE.search(question) or _COMPACT_DATE.fullmatch(question.strip())):
        try:
            target = date(int(match["year"] or reference_day.year), int(match["month"]), int(match["day"]))
        except ValueError:
            return ()
        return (target,)
    if "昨天" in question and re.search(r"昨天.{0,6}(?:会|评审|讨论)", question):
        return (reference_day - timedelta(days=1),)
    if "上周" in question and re.search(r"上周.{0,8}(?:会|评审|讨论)", question):
        monday = reference_day - timedelta(days=reference_day.weekday() + 7)
        return tuple(monday + timedelta(days=offset) for offset in range(7))
    return None


def _meeting_date(question, named_title=""):
    title_re = _title_pattern(named_title) if named_title.strip() else None
    for pattern in (_DATE, _COMPACT_DATE):
        for match in pattern.finditer(question):
            left = question[max(0, match.start() - 14):match.start()]
            right = question[match.end():].lstrip()
            if (_DATE_MEETING.match(right) or any(
                    meeting.end() == len(left) for meeting in _DATE_MEETING.finditer(left))):
                return match.group()
            if title_re and re.match(r"^(?:的\s*)?[《「『“\"]?" + title_re.pattern, right, re.I):
                return match.group()
    return ""


def _scope_text(question):
    return _QUOTED.sub(" ", question).strip()


def _denies_lookup(question):
    text = _scope_text(question)
    return bool(_DENIED_LOOKUP.search(text) or _HISTORY_DENIAL.search(text))


def _relative_history(text):
    return bool(_RELATIVE_HISTORY.search(text) or _TOPICAL_HISTORY_DECISION.search(text))


def asks_history(question, current_meeting=None):
    """Consider explicit scope in user input, never a source or prior reply."""
    text = _scope_text(question)
    if _denies_lookup(question):
        return False
    if _CURRENT.search(text) and not _HISTORY_ACTION.search(text):
        return False
    if _relative_history(text) or _HISTORY_ACTION.search(text) or _ARCHIVE_SCOPE.search(text):
        return True
    dated_meeting = _meeting_date(text)
    if not dated_meeting:
        return False
    if current_meeting is None:
        return True
    today = _day(current_meeting["created_at"])
    return _date_range(dated_meeting, today) != (today,)


def is_followup(question):
    """Recognize short dependent questions whose referent came from the preceding turn."""
    text = question.strip(" \t\r\n？?。！!")
    return len(text) <= 48 and _FOLLOWUP.fullmatch(text) is not None


def _needles(question, topic, aliases):
    primary, previous = (folded(_PARTICLES.sub(" ", _FILLER.sub(" ", _TIME_SCOPE.sub(" ", _DATE.sub(" ", value)))))
                         for value in (question, topic))
    literal = {word for word in _WORDS.findall(primary) if len(word) <= 40}
    prior_words = {word for word in _WORDS.findall(previous) if len(word) <= 40}
    for alias, canonical in aliases:
        for spelling, alternative in ((alias, canonical), (canonical, alias)):
            if mentions(primary, spelling):
                literal.add(folded(alternative).strip())
            elif mentions(previous, spelling):
                prior_words.add(folded(alternative).strip())
    terms = relevance_terms(primary)
    prior_terms = relevance_terms(previous)
    for phrase in sorted(literal | prior_words):
        if phrase in literal:
            terms.update(relevance_terms(phrase))
        else:
            prior_terms.update(relevance_terms(phrase))
    return (tuple(sorted(literal, key=lambda word: (-len(word), word))[:16]),
            tuple(sorted(prior_words - literal, key=lambda word: (-len(word), word))[:16]),
            tuple(sorted(terms - literal)[:64]), tuple(sorted(prior_terms - terms - prior_words)[:64]))


def _weight(term, topic=False):
    if term in _COMMON_TERMS:
        return 2
    return min(12, len(term) + (1 if topic else 3))


def _fts_needles_query(needles):
    tokens = _fts_needle_tokens(needles)
    if not tokens:
        return None
    return " OR ".join(f'"{tok}"' for tok in tokens)


def _fts_needle_tokens(needles):
    """Extract ordered, deduplicated FTS5 tokens covering all needles, or None if FTS cannot cover them."""
    literal, prior_words, terms, prior_terms = needles
    all_terms = (*literal, *prior_words, *terms, *prior_terms)
    if not all_terms:
        return None
    anchors = []
    for term in all_terms:
        norm = folded(term)
        if m := _FTS_CJK_RUN_RE.search(norm):
            anchors.append(m.group(0)[:2])
        elif term.isascii() and (m := _FTS_ASCII_WORD_RE.search(norm)):
            anchors.append(m.group(0))
        else:
            return None
    if not anchors:
        return None
    return list(dict.fromkeys(anchors))


def _fts_strict_conjunction(needles):
    """Build a high-specificity AND conjunction from primary non-common literal tokens."""
    literal = needles[0]
    strict_tokens = []
    for term in literal:
        if term in _COMMON_TERMS:
            continue
        norm = folded(term)
        cjk_runs = _FTS_CJK_RUN_RE.findall(norm)
        if cjk_runs:
            for run in cjk_runs:
                first = run[:2]
                if first not in _COMMON_TERMS:
                    strict_tokens.append(first)
                if len(run) >= 4:
                    last = run[-2:]
                    if last not in _COMMON_TERMS and last != first:
                        strict_tokens.append(last)
        elif term.isascii():
            for tok in _FTS_ASCII_WORD_RE.findall(norm):
                if len(tok) >= 2 and tok not in _COMMON_TERMS:
                    strict_tokens.append(tok)
    strict_unique = list(dict.fromkeys(strict_tokens))[:4]
    return " AND ".join(f'"{tok}"' for tok in strict_unique) if len(strict_unique) >= 2 else None


def _match(text, needles):
    """Reward exact phrases and meaningful shared CJK bigrams before recency."""
    value = folded(text)
    literal, prior_words, terms, prior_terms = needles
    def matches(term):
        return term in value and (not term.isascii() or mentions(value, term))
    exact = next((term for term in literal if matches(term)), "")
    prior = next((term for term in prior_words if matches(term)), "")
    hits = [term for term in terms if matches(term)]
    prior_hits = [term for term in prior_terms if matches(term)]
    strength = _weight(exact) * 5 if exact else 0
    strength += _weight(prior, topic=True) * 4 if prior else 0
    strength += sum(_weight(term) for term in hits) + sum(_weight(term, topic=True) for term in prior_hits)
    if not exact and not prior and len(hits) + len(prior_hits) < 2:
        return 0, ""
    return strength, exact or prior or (hits or prior_hits or [""])[0]


def _named_meeting(question, title):
    title = title.strip()
    if len(title) < 2:
        return False
    pattern = _title_pattern(title)
    if pattern is None:
        return False
    q_compact_lower, q_simple_case = _question_compact_key(question)
    if not pattern.may_match(q_compact_lower, q_simple_case):
        return False
    for match in pattern.finditer(question):
        earlier = question[:match.start()]
        after_title = question[match.end():].lstrip()
        later = after_title.lstrip("》」』”\"").lstrip()
        closer = _TITLE_QUOTES.get(earlier.rstrip()[-1:])
        if after_title[:1] in _TITLE_QUOTES.values() and closer != after_title[0]:
            continue
        quoted = bool(closer and after_title.startswith(closer))
        if quoted and _MULTI_SCOPE.search(question):
            return True
        if quoted and (later.startswith("的") or (not earlier.rstrip()[:-1].strip() and later in ("", "?", "？"))):
            return True
        if _NAMED_PREFIX.search(earlier) or _NAMED_SUFFIX.match(later):
            return True
        if (quoted or _MEETING_TITLE.search(title)) and _NAMED_INQUIRY.match(later):
            return True
    return False


def _title_core_match(title, query):
    core = _TITLE_GENERIC_WORDS.sub(" ", _COMPACT_DATE.sub(" ", _DATE.sub(" ", title)))
    core = folded(re.sub(r"[\s_\-—·()（）《》「」『』\"']+", "", core))
    if len(core) < 2:
        return False
    query_folded = folded(query)
    if core in query_folded:
        return True
    covered = [False] * len(core)
    for idx in range(len(core) - 1):
        if core[idx:idx + 2] in query_folded:
            covered[idx] = True
            covered[idx + 1] = True
    return sum(covered) / len(core) >= 0.8


def _is_single_meeting_overview(question, title, topic, aliases):
    if topic or not _OVERVIEW_INTENT.search(question):
        return False
    stripped = question
    if title_re := _title_pattern(title):
        stripped = title_re.sub(" ", stripped)
    if dated := _meeting_date(question, title):
        stripped = stripped.replace(dated, " ")
    stripped = _DATE.sub(" ", stripped)
    stripped = _DATE_MEETING.sub(" ", stripped)
    stripped = _OVERVIEW_WORDS.sub(" ", stripped)
    stripped = re.sub(r"会[上中里]?", " ", stripped)
    if _OVERVIEW_SUBJECT_BLOCK.search(stripped):
        return False
    return not any(_needles(stripped, "", aliases))


def _push_best(queue, rank, value, limit):
    item = (rank, value)
    if len(queue) < limit:
        heapq.heappush(queue, item)
    elif rank > queue[0][0]:
        heapq.heapreplace(queue, item)


def _meeting_info(meeting):
    return {"meeting_id": meeting["id"], "title": meeting["title"], "created_at": meeting["created_at"],
            "date": _day(meeting["created_at"]).isoformat()}


def _segment_position(segment, recording_starts):
    """Follow audio order, including when a late revision has a newer event sequence."""
    sequence = segment["event_seq"]
    audio_start = (segment.get("audio_start_ms") or 0) / 1000
    if segment.get("source") == "file":
        return audio_start, sequence
    recording = (segment.get("capture_epoch"), segment.get("source"))
    if recording in recording_starts:
        return recording_starts[recording] + audio_start, sequence
    return (segment.get("received_at") or 0), sequence


def _excerpt(meeting_info, segment, term):
    text = segment["text"]
    # The offset comes from the source itself and survives case-fold expansion.
    if term:
        match = re.search(re.escape(term), text, re.I)
    else:
        match = max(_DECISION.finditer(text), key=lambda option: option.start(), default=None)
    start = max(0, match.start() - _EXCERPT_CHARS // 3) if match else 0
    start = min(start, max(0, len(text) - _EXCERPT_CHARS))
    excerpt = text[start:start + _EXCERPT_CHARS]
    timing = ("segment_id", "event_seq", "revision", "source", "capture_epoch",
              "occurred_at", "received_at", "audio_start_ms", "audio_end_ms")
    return {**meeting_info, **{key: segment.get(key) for key in timing}, "text": excerpt,
            "text_start": start, "truncated": len(excerpt) < len(text)}


def _is_near_duplicate(seg_a, pos_a, seg_b, pos_b):
    src_a, src_b = seg_a.get("source"), seg_b.get("source")
    if not src_a or not src_b or src_a == src_b:
        return False
    rec_a, rec_b = seg_a.get("received_at"), seg_b.get("received_at")
    if isinstance(rec_a, (int, float)) and isinstance(rec_b, (int, float)):
        if abs(rec_a - rec_b) > 15.0:
            return False
    elif abs(pos_a[0] - pos_b[0]) > 15.0:
        return False
    norm_a = _DEDUP_STRIP.sub("", seg_a.get("text") or "")
    norm_b = _DEDUP_STRIP.sub("", seg_b.get("text") or "")
    if min(len(norm_a), len(norm_b)) < 12:
        return False
    return SequenceMatcher(None, norm_a, norm_b).ratio() >= 0.55


def _is_adjacent_continuation(seed, candidate):
    if (seed.get("capture_epoch"), seed.get("source")) != (candidate.get("capture_epoch"), candidate.get("source")):
        return False
    s_start, s_end = seed.get("audio_start_ms"), seed.get("audio_end_ms")
    c_start, c_end = candidate.get("audio_start_ms"), candidate.get("audio_end_ms")
    if all(isinstance(v, (int, float)) for v in (s_start, s_end, c_start, c_end)):
        return max(c_start - s_end, s_start - c_end) <= 5000
    return abs(candidate["event_seq"] - seed["event_seq"]) <= 2


def _is_mid_sentence_truncated(segment):
    text = (segment.get("text") or "").rstrip()
    return bool(text) and not text.endswith(_SENTENCE_END)


class MeetingAskEvidence:
    def __init__(self, workbench, *, archive=None):
        self.workbench = workbench
        self.store = workbench.store
        self.archive = archive

    def _read(self, *, fenced=False):
        return self.store.read_transaction(fenced=fenced)

    def check_meeting(self, db, principal, meeting_id):
        meeting = self.history_meeting(db, principal, meeting_id)
        require(meeting.get("mode") != "demo", "内置演示不参与会议问答", 409, code="ask_meeting_unavailable")
        return meeting

    def history_meeting(self, db, principal, meeting_id):
        # An owner can still revoke a grant that predates built-in playback.
        meeting = self.workbench._meeting(db, principal, meeting_id)
        require(meeting["state"] in _READABLE, "会议正在删除或已不可用", 409, code="ask_meeting_unavailable")
        if self.archive:
            require(self.archive.meeting(meeting), "会议不在回放范围内", 409, code="ask_meeting_unavailable")
        return meeting

    @staticmethod
    def needs_scope(question):
        return _denies_lookup(question) or bool(_CURRENT.search(_scope_text(question)))

    @staticmethod
    @functools.lru_cache(maxsize=2048)
    def _title_prefilter_anchors(title):
        """Return sound casefolded >=2-char ASCII-alnum / CJK anchor tokens, or () for fallback."""
        tokens = _TITLE_TOKEN.findall(title.strip())
        if not tokens:
            return ()
        anchors = []
        for tok in tokens:
            if len(tok) < 2:
                continue
            if tok.isascii() and tok.isalnum():
                anchors.append(tok.casefold())
            elif "\u4e00" <= tok[0] <= "\u9fff":
                anchors.append(tok)
        if not anchors:
            return ()
        anchors.sort(key=len, reverse=True)
        return tuple(anchors)

    def readable_meeting_titles(self, db, project_id):
        if self.archive is None:
            return tuple(
                title
                for (title,) in db.execute(
                    """SELECT json_extract(data,'$.title') FROM records
                       WHERE kind='wb_meeting'
                         AND json_extract(data,'$.project_id')=?
                         AND COALESCE(json_extract(data,'$.mode'),'') != 'demo'
                         AND json_extract(data,'$.state') IN ('active','ended')""",
                    (project_id,),
                )
                if isinstance(title, str) and len(title.strip()) >= 2
            )
        return tuple(
            meeting["title"]
            for meeting in self._readable_meetings(db, project_id)
            if isinstance(meeting.get("title"), str) and len(meeting["title"].strip()) >= 2
        )

    def needs_meeting_evidence(self, db, principal, question, *, readable_titles=None):
        """Use archive intent/title recognition before a different source class answers."""
        scope = _scope_text(question)
        if (self.needs_scope(question) or asks_history(question)
                or _EXPLICIT_MULTI.search(scope) or _FACT_OR_ATTRIBUTION.search(scope)
                or _DATE.search(scope) or _meeting_date(scope)):
            return True
        titles = (
            self.readable_meeting_titles(db, principal["project_id"])
            if readable_titles is None
            else readable_titles
        )
        if not titles:
            return False
        q_norm = question
        if "\u0130" in q_norm or "\u0131" in q_norm:
            q_norm = q_norm.replace("\u0130", "i").replace("\u0131", "i")
        q_folded = q_norm.casefold()
        anchors_for = self._title_prefilter_anchors
        for title in titles:
            anchors = anchors_for(title)
            if anchors and not all(tok in q_folded for tok in anchors):
                continue
            if _named_meeting(question, title):
                return True
        return False

    def meeting(self, principal, meeting_id):
        with self._read() as db:
            return self.check_meeting(db, principal, meeting_id)

    def _readable_meetings(self, db, project_id, exclude=""):
        after = ""
        while rows := db.execute(
            """SELECT id, data FROM records WHERE kind='wb_meeting' AND id>?
               AND json_extract(data,'$.project_id')=? AND id!=?
               AND COALESCE(json_extract(data,'$.mode'),'') != 'demo'
               AND json_extract(data,'$.state') IN ('active','ended') ORDER BY id LIMIT ?""",
            (after, project_id, exclude, _BATCH)
        ).fetchall():
            for _, data in rows:
                meeting = json.loads(data)
                if not self.archive or self.archive.meeting(meeting):
                    yield meeting
            after = rows[-1][0]

    def _segments(self, db, meeting_id):
        # Segment keys use the same meeting prefix index as Workbench.search_meeting.
        after = meeting_id + ":"
        stop = meeting_id + ";"
        while rows := db.execute(
            """SELECT id, data FROM records WHERE kind='wb_segment' AND id>? AND id<?
               AND json_extract(data,'$.type')='transcript.final' ORDER BY id LIMIT ?""",
            (after, stop, _BATCH)
        ).fetchall():
            for _, data in rows:
                segment = json.loads(data)
                if not self.archive or self.archive.segment(meeting_id, segment):
                    yield segment
            after = rows[-1][0]

    def disputed(self, db, meeting, question, topic=""):
        mid = meeting["id"]
        disputed_ids = [r[0] for r in db.execute(
            "SELECT id FROM wb_segment_meta WHERE meeting_id=? AND transcript_disputed=1 AND type='transcript.final'",
            (mid,),
        )]
        if not disputed_ids:
            return None
        needles = _needles(question, topic, ())
        best = None
        disputed_ids.sort()
        for offset in range(0, len(disputed_ids), 200):
            chunk = disputed_ids[offset:offset + 200]
            placeholders = ",".join("?" for _ in chunk)
            for (raw,) in db.execute(f"SELECT data FROM records WHERE kind='wb_segment' AND id IN ({placeholders}) ORDER BY id", chunk):
                segment = json.loads(raw)
                if self.archive and not self.archive.segment(mid, segment):
                    continue
                if not segment.get("transcript_disputed"):
                    continue
                strength = max(_match(text, needles)[0]
                               for text in (segment["text"], segment.get("relisten_alternative", "")))
                if strength and (best is None or strength > best[0]):
                    ref = {**_excerpt(_meeting_info(meeting), segment, ""), "text": "", "text_start": 0, "truncated": False}
                    best = strength, ref
        return best


    @staticmethod
    def dispute_relevance(text, question, topic):
        return _match(text, _needles(question, topic, ()))[0]

    def history_requested(self, principal, origin_meeting_id, question):
        with self._read() as db:
            origin = self.check_meeting(db, principal, origin_meeting_id)
            if asks_history(question, origin):
                return True
            text = _scope_text(question)
            if _denies_lookup(question) or _CURRENT.search(text) or _named_meeting(question, origin["title"]):
                return False
            return any(_named_meeting(question, meeting["title"])
                       for meeting in self._readable_meetings(db, origin["project_id"], origin["id"]))

    @staticmethod
    def _single_bigram_hits(db, query, token, limit):
        # fts_segment_tokens deduplicates tokens. For one exact token the
        # term frequency is always one, so BM25 strictly prefers fewer
        # indexed tokens. Only the third column is indexed. Its FTS5 size
        # follows two zeroes, with 1 or 2 bytes in ascending varint order.
        layout = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='wb_segment_fts'"
        ).fetchone()
        if not layout or layout[0] != (
            "CREATE VIRTUAL TABLE wb_segment_fts USING fts5("
            "seg_key UNINDEXED, mid UNINDEXED, tokens, tokenize='unicode61')"
        ):
            return None
        # A missing/unknown size or a noncanonical occurrence can change
        # BM25. Sort those first as NULL so even one invalid hit anywhere
        # in the posting list sends the entire query to SQLite's scorer.
        # Allow intervening marks when looking for repeated characters.
        repeated = "*" + "*".join(token * 2) + "*"
        try:
            rows = db.execute(
                """SELECT c.c0, c.c1,
                          CASE WHEN ((length(d.sz)=3 AND d.sz BETWEEN x'000001' AND x'00007F')
                                 OR (length(d.sz)=4 AND d.sz BETWEEN x'00008100' AND x'0000FF7F'
                                     AND substr(d.sz,-1)<=x'7F'))
                                AND instr(c.c2, char(0))=0
                                AND instr(c.c2, ?)>0
                                AND c.c2 NOT GLOB ?
                               THEN d.sz END AS size
                   FROM wb_segment_fts AS f
                   LEFT JOIN wb_segment_fts_docsize AS d ON d.id=f.rowid
                   LEFT JOIN wb_segment_fts_content AS c ON c.id=f.rowid
                   WHERE wb_segment_fts MATCH ?
                   ORDER BY size, f.rowid DESC LIMIT ?""",
                (token, repeated, query, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            return None
        if rows and rows[0][2] is None:
            return None
        return [(key, mid) for key, mid, _ in rows]

    def _run_fts_query(self, db, fts_query, allowed_mids, limit, *, filter_mid_in_sql=True, known_max_df=None):
        if not filter_mid_in_sql and (known_max_df is None or known_max_df > _FTS_BM25_MAX_DF):
            df_probe = db.execute(
                "SELECT COUNT(*) FROM (SELECT 1 FROM wb_segment_fts WHERE wb_segment_fts MATCH ? LIMIT ?)",
                (fts_query, _FTS_BM25_MAX_DF + 1),
            ).fetchone()[0]
            if df_probe == 0:
                return []
            if df_probe > _FTS_BM25_MAX_DF:
                if match := _FTS_SINGLE_BIGRAM.fullmatch(fts_query):
                    rows = self._single_bigram_hits(db, fts_query, match[1], limit)
                    if rows is not None:
                        return rows
                # OR hits have different matching terms. Rank the complete
                # posting list, then fetch content only for the chosen IDs.
                return db.execute(
                    """SELECT f.seg_key, f.mid FROM (
                           SELECT rowid AS rid, bm25(wb_segment_fts) AS score
                           FROM wb_segment_fts WHERE wb_segment_fts MATCH ?
                           ORDER BY score, rid DESC LIMIT ?
                       ) AS hits CROSS JOIN wb_segment_fts AS f ON f.rowid=hits.rid
                       ORDER BY hits.score, hits.rid DESC""",
                    (fts_query, limit),
                ).fetchall()
        if not filter_mid_in_sql:
            return db.execute(
                "SELECT seg_key, mid FROM wb_segment_fts WHERE wb_segment_fts MATCH ? "
                "ORDER BY bm25(wb_segment_fts), rowid DESC LIMIT ?",
                (fts_query, limit),
            ).fetchall()
        if len(allowed_mids) <= 900:
            mid_list = list(allowed_mids)
            placeholders = ",".join("?" for _ in mid_list)
            return db.execute(
                f"SELECT seg_key, mid FROM wb_segment_fts WHERE wb_segment_fts MATCH ? "
                f"AND mid IN ({placeholders}) ORDER BY bm25(wb_segment_fts), rowid DESC LIMIT ?",
                (fts_query, *mid_list, limit),
            ).fetchall()
        return db.execute(
            "SELECT seg_key, mid FROM wb_segment_fts WHERE wb_segment_fts MATCH ? "
            "AND mid IN (SELECT value FROM json_each(?)) ORDER BY bm25(wb_segment_fts), rowid DESC LIMIT ?",
            (fts_query, json.dumps(list(allowed_mids)), limit),
        ).fetchall()

    def _probe_fts_token_df(self, db, tokens, *, cap=_FTS_RARE_DF_CAP + 1):
        """Bounded posting-list probe per token in one SQL round-trip without touching docsize/content."""
        probe = tokens[:_FTS_DF_PROBE_MAX_TOKENS]
        if not probe:
            return []
        exprs = ", ".join(
            f"(SELECT COUNT(*) FROM (SELECT 1 FROM wb_segment_fts WHERE wb_segment_fts MATCH ? LIMIT {cap}))"
            for _ in probe
        )
        counts = db.execute("SELECT " + exprs, [f'"{tok}"' for tok in probe]).fetchone()
        return list(zip(probe, counts))

    def _phase_two_queries(self, db, tokens, token_dfs):
        # Never drop unprobed terms. A document matching both groups can rank
        # above either group's top 400, so it must be scored on the full union.
        def union(terms):
            return " OR ".join(f'"{token}"' for token in terms)

        if len(tokens) > len(token_dfs):
            return (union(tokens),)
        active = [token for token, count in token_dfs if count]
        if len(active) <= 1:
            return (union(active),) if active else ()
        overflow = [token for token, count in token_dfs if count > _FTS_RARE_DF_CAP]
        high = {
            token for token, count in self._probe_fts_token_df(db, overflow, cap=_FTS_BM25_MAX_DF + 1)
            if count > _FTS_BM25_MAX_DF
        }
        if not high or len(high) == len(active):
            return (union(active),)
        medium_query = union(token for token in active if token not in high)
        high_query = union(token for token in active if token in high)
        overlap = db.execute(
            "SELECT 1 FROM wb_segment_fts WHERE wb_segment_fts MATCH ? LIMIT 1",
            (f"({medium_query}) AND ({high_query})",),
        ).fetchone()
        if overlap:
            return (union(active),)
        # Disjoint postings retain their within-group rank. Keep a complete
        # shortlist from each to avoid starving either group or any meeting.
        return medium_query, high_query

    def _fetch_segments_batch(self, db, fetch_keys, segments_by_key, confirmed_nonempty):
        missing = [k for k in fetch_keys if k not in segments_by_key]
        for offset in range(0, len(missing), 400):
            chunk = missing[offset:offset + 400]
            placeholders = ",".join("?" for _ in chunk)
            for seg_key, raw in db.execute(
                f"SELECT id, data FROM records WHERE kind='wb_segment' AND id IN ({placeholders})",
                chunk,
            ):
                segment = json.loads(raw)
                if segment.get("type") != "transcript.final":
                    continue
                mid = segment["meeting_id"]
                if self.archive and not self.archive.segment(mid, segment):
                    continue
                segments_by_key[seg_key] = segment
                confirmed_nonempty.add(mid)

    def _has_final_segment(self, db, mid):
        if self.archive is None:
            return db.execute(
                "SELECT 1 FROM wb_segment_meta WHERE meeting_id=? AND type='transcript.final' LIMIT 1",
                (mid,),
            ).fetchone() is not None
        return next(self._segments(db, mid), None) is not None

    def _prefilter_fts_hits(self, db, allowed_mids, needles, memory_anchors=None):
        tokens = _fts_needle_tokens(needles)
        if not tokens or not allowed_mids:
            return None
        try:
            if db.execute("SELECT 1 FROM wb_segment_fts_state WHERE dirty=1 LIMIT 1").fetchone():
                return None
            # Prioritize non-common tokens for bounded DF probing so rare discriminating
            # tokens are discovered in O(1) without scanning ubiquitous posting lists.
            ordered_probe = [t for t in tokens if t not in _COMMON_TERMS] + [
                t for t in tokens if t in _COMMON_TERMS
            ]
            token_dfs = self._probe_fts_token_df(db, ordered_probe)
            selective = [(cnt, tok) for tok, cnt in token_dfs if 0 < cnt <= _FTS_RARE_DF_CAP]
            has_overflow = (
                any(cnt > _FTS_RARE_DF_CAP for _, cnt in token_dfs)
                or len(ordered_probe) > _FTS_DF_PROBE_MAX_TOKENS
            )

            hits_by_mid = {}
            seen_keys = set()
            segments_by_key = {}
            confirmed_nonempty = set()

            def absorb(rows):
                new_keys = []
                for seg_key, mid in rows:
                    if mid in allowed_mids and seg_key not in seen_keys:
                        seen_keys.add(seg_key)
                        hits_by_mid.setdefault(mid, []).append(seg_key)
                        new_keys.append(seg_key)
                return new_keys

            # Phase 1A: DF-selective tokens (union stays tiny; skips 50k-row noise postings).
            literal_tokens = set(_fts_needle_tokens((needles[0], (), (), ())) or ())
            non_common_literal_tokens = {t for t in literal_tokens if t not in _COMMON_TERMS}
            required_primary_tokens = non_common_literal_tokens or literal_tokens
            primary_needles = (needles[0], (), needles[2], ())

            phase1_matched_meaningful = False
            selective_truncated = False
            if selective:
                selective.sort()
                chosen_sel = []
                budget = 0
                for cnt, tok in selective:
                    if chosen_sel and budget + cnt > _FTS_SELECTIVE_DF_BUDGET:
                        selective_truncated = True
                        has_overflow = True
                        break
                    chosen_sel.append(tok)
                    budget += cnt
                sel_query = " OR ".join(f'"{tok}"' for tok in chosen_sel)
                new_keys = absorb(
                    self._run_fts_query(db, sel_query, allowed_mids, _FTS_PHASE2_LIMIT, known_max_df=budget)
                )
                if new_keys:
                    self._fetch_segments_batch(db, new_keys, segments_by_key, confirmed_nonempty)
                    if required_primary_tokens:
                        dropped_primary = selective_truncated and any(
                            tok in required_primary_tokens for _, tok in selective[len(chosen_sel):]
                        )
                        if not dropped_primary and required_primary_tokens.intersection(chosen_sel):
                            phase1_matched_meaningful = any(
                                _match(segments_by_key[k]["text"], primary_needles)[0] > 0
                                for k in new_keys
                                if k in segments_by_key
                            )
                    else:
                        prior_word_tokens = set(_fts_needle_tokens((needles[1], (), (), ())) or ())
                        if not prior_word_tokens or prior_word_tokens.intersection(chosen_sel):
                            phase1_matched_meaningful = any(
                                _match(segments_by_key[k]["text"], needles)[0] > 0
                                for k in new_keys
                                if k in segments_by_key
                            )

            # Phase 1B + Phase 2 fallback when no selective hits produced a real primary match
            # and high-DF or budget-truncated tokens remain in the query.
            if not phase1_matched_meaningful and has_overflow:
                phase1_conj = _fts_strict_conjunction(needles)
                if phase1_conj is not None and db.execute(
                    "SELECT 1 FROM wb_segment_fts WHERE wb_segment_fts MATCH ? LIMIT 1",
                    (phase1_conj,),
                ).fetchone():
                    absorb(self._run_fts_query(db, phase1_conj, allowed_mids, _FTS_PHASE1_LIMIT))
                if len(hits_by_mid) < _FTS_PHASE1_MIN_MEETINGS:
                    for query in self._phase_two_queries(db, tokens, token_dfs):
                        rows = self._run_fts_query(db, query, allowed_mids, _FTS_PHASE2_LIMIT, filter_mid_in_sql=False)
                        added = absorb(rows)
                        if len(added) < min(32, len(rows)) and len(rows) == _FTS_PHASE2_LIMIT:
                            absorb(self._run_fts_query(db, query, allowed_mids, _FTS_PHASE2_LIMIT))

            fetch_keys = list(seen_keys)
            if memory_anchors:
                for mid in allowed_mids:
                    for ref in memory_anchors.get(mid, ()):
                        if "segment_id" in ref:
                            seg_key = f"{mid}:{ref['segment_id']}"
                            if seg_key not in seen_keys:
                                seen_keys.add(seg_key)
                                fetch_keys.append(seg_key)
            self._fetch_segments_batch(db, fetch_keys, segments_by_key, confirmed_nonempty)
            return hits_by_mid, segments_by_key, confirmed_nonempty
        except sqlite3.OperationalError:
            return None

    def _memory_boost_indexed(self, db, mid, needles, mem_targets, stop_early, fts_bundle):
        if fts_bundle is None or stop_early:
            return self._memory_boost(self._segments(db, mid), needles, mem_targets, stop_early)
        hits_by_mid, segments_by_key, confirmed_nonempty = fts_bundle
        if mid not in confirmed_nonempty:
            if not self._has_final_segment(db, mid):
                return None, 0
            return 0, 0
        best = 0
        mem_hit = False
        for seg_key in hits_by_mid.get(mid, ()):
            segment = segments_by_key.get(seg_key)
            if segment is None:
                continue
            strength, _ = _match(segment["text"], needles)
            if strength > best:
                best = strength
            if mem_targets and not segment.get("transcript_disputed") and mem_targets.get(segment["segment_id"]) == segment["revision"]:
                mem_hit = True
        if mem_targets and not mem_hit:
            for sid, rev in mem_targets.items():
                segment = segments_by_key.get(f"{mid}:{sid}")
                if segment is not None and not segment.get("transcript_disputed") and segment["revision"] == rev:
                    mem_hit = True
                    break
        boost = (12 if best == 0 else 6) if mem_hit else 0
        return best, boost

    @staticmethod
    def _memory_boost(segments, needles, mem_targets, stop_early):
        best = None
        mem_hit = False
        for segment in segments:
            strength, _ = _match(segment["text"], needles)
            best = max(strength, best or 0)
            if not segment.get("transcript_disputed") and mem_targets.get(segment["segment_id"]) == segment["revision"]:
                mem_hit = True
            if stop_early and not mem_targets:
                break
        if best is None:
            return None, 0
        boost = (12 if best == 0 else 6) if mem_hit else 0
        return best, boost

    def candidates(self, principal, origin_meeting_id, question, *, topic="", aliases=(), memory_anchors=None):
        if self.archive is None:
            try:
                self.store.flush_dirty_segment_fts()
            except sqlite3.OperationalError:
                pass
        with self._read() as db:
            origin = self.check_meeting(db, principal, origin_meeting_id)
            scope = _scope_text(question)
            # A date in the question can be a deadline. Only treat it as a meeting
            # filter when the question names it as such or asks for a dated meeting.
            meetings = list(self._readable_meetings(db, origin["project_id"], origin["id"]))
            date_scope = _meeting_date(scope)
            named = False
            titled_ids = set()
            for meeting in meetings:
                if _named_meeting(question, meeting["title"]):
                    named = True
                    titled_ids.add(meeting["id"])
                    if not date_scope:
                        date_scope = _meeting_date(question, meeting["title"])
            date_scope = date_scope or _DATE.sub(" ", scope)
            date_filter = _date_range(date_scope, _day(origin["created_at"]))
            if date_filter == ():
                return []
            needles = _needles(question, topic, aliases)
            topical = any(needles)
            relative = bool(_relative_history(scope) or _HISTORY_ACTION.search(scope) or
                            re.match(r"^(?:那(?:么)?[，,、：:\s]*)?" + _LAST_TIME, scope))
            eligible_meetings = []
            for meeting in meetings:
                created = meeting["created_at"]
                if date_filter is not None and _day(created) not in date_filter:
                    continue
                titled = meeting["id"] in titled_ids
                if named and not titled:
                    continue
                if (relative or not titled) and date_filter is None and created >= origin["created_at"]:
                    continue
                eligible_meetings.append((meeting, titled))
            fts_bundle = self._prefilter_fts_hits(
                db, {m["id"] for m, _ in eligible_meetings}, needles, memory_anchors=memory_anchors
            ) if topical and eligible_meetings else None
            top = []
            deferred = []
            confirmed_nonempty = fts_bundle[2] if fts_bundle is not None else None
            for meeting, titled in eligible_meetings:
                created = meeting["created_at"]
                title_score, _ = _match(meeting["title"], needles)
                similar_series = meeting["title"].casefold() == origin["title"].casefold()
                score = title_score + (4 if similar_series else 0)
                stop_early = not topical or (titled and date_filter is not None)
                if fts_bundle is not None and not stop_early and meeting["id"] not in confirmed_nonempty:
                    if titled or score or date_filter is not None or not topical:
                        deferred.append(((score, created, meeting["id"]), meeting))
                    continue
                mem_targets = {ref["segment_id"]: ref["revision"]
                               for ref in (memory_anchors or {}).get(meeting["id"], ()) if "segment_id" in ref}
                best, boost = self._memory_boost_indexed(
                    db, meeting["id"], needles, mem_targets, stop_early, fts_bundle,
                )
                if best is None:
                    continue
                score += best + boost
                rank = (score, created, meeting["id"])
                if titled or score or date_filter is not None or not topical:
                    _push_best(top, rank, _meeting_info(meeting), 3)
            if deferred:
                deferred.sort(key=lambda item: item[0], reverse=True)
                for rank, meeting in deferred:
                    if len(top) >= 3 and rank <= top[0][0]:
                        break
                    if self._has_final_segment(db, meeting["id"]):
                        _push_best(top, rank, _meeting_info(meeting), 3)
            ordered = sorted(top, reverse=True)
            if not ordered:
                return []
            score = ordered[0][0][0]
            # Close relevance is ambiguous. Date sorts the display but does not
            # turn that close match into a definitive answer.
            threshold = max(0, score - max(5, round(score * 0.22)))
            return [info for rank, info in ordered if rank[0] >= threshold]

    def compares_meetings(self, principal, question, *, meetings=None):
        scope = _scope_text(question)
        if _denies_lookup(question):
            return False
        if _EXPLICIT_MULTI.search(scope):
            return True
        if not _MULTI_SCOPE.search(scope):
            return False
        if _HISTORY_ACTION.search(scope) and _CURRENT.search(scope):
            return True
        if meetings is not None:
            return len({meeting["title"] for meeting in meetings if _named_meeting(question, meeting["title"])}) > 1
        with self._read() as db:
            project = principal["project_id"]
            self.store._acl(db, principal, project, {"owner"})
            return self.compares_meetings(principal, question, meetings=self._readable_meetings(db, project))

    def global_candidates(self, principal, question, *, origin=None, topic="", aliases=(), memory_anchors=None):
        """Find a bounded shortlist locally. Only the selected excerpts may be disclosed."""
        if self.archive is None:
            try:
                self.store.flush_dirty_segment_fts()
            except sqlite3.OperationalError:
                pass
        with self._read() as db:
            project = principal["project_id"]
            self.store._acl(db, principal, project, {"owner"})
            scope = _scope_text(question)
            relative = _relative_history(scope) or _HISTORY_ACTION.search(scope)
            reference_day = (_day(origin["created_at"]) if origin else
                             _day(self.archive.as_of) if self.archive else date.today())
            meetings = list(self._readable_meetings(db, project))
            named = [meeting for meeting in meetings if _named_meeting(question, meeting["title"])]
            date_scope = _meeting_date(scope)
            if not date_scope and len(named) == 1:
                date_scope = _meeting_date(question, named[0]["title"])
            dates = _date_range(date_scope or _DATE.sub(" ", scope), reference_day)
            compare = self.compares_meetings(principal, question, meetings=named)
            needles = _needles(question, topic, aliases)
            overview = (compare and bool(_EXPLICIT_MULTI.search(scope)) and
                        not any(_needles(_OVERVIEW_WORDS.sub(" ", _EXPLICIT_MULTI.sub(" ", scope)), topic, aliases)))
            eligible_meetings = []
            for meeting in named or meetings:
                created = meeting["created_at"]
                if dates is not None and _day(created) not in dates:
                    continue
                if origin and relative and not compare and created >= origin["created_at"]:
                    continue
                eligible_meetings.append(meeting)
            has_needles = any(needles)
            fts_bundle = self._prefilter_fts_hits(
                db, {m["id"] for m in eligible_meetings}, needles, memory_anchors=memory_anchors
            ) if (not named and not overview and has_needles and eligible_meetings) else None
            top, mem_hits, title_core_hits = [], set(), set()
            deferred = []
            is_named = bool(named)
            confirmed_nonempty = fts_bundle[2] if fts_bundle is not None else None
            for meeting in eligible_meetings:
                created = meeting["created_at"]
                title_score, _ = _match(meeting["title"], needles)
                if origin and meeting["title"].casefold() == origin["title"].casefold():
                    title_score += 4
                stop_early = is_named or overview or not has_needles
                if fts_bundle is not None and not stop_early and meeting["id"] not in confirmed_nonempty:
                    score = 0 if overview else title_score
                    if is_named or overview or dates is not None or score or (relative and not has_needles):
                        deferred.append(((score, created, meeting["id"]), meeting))
                    continue
                mem_targets = {ref["segment_id"]: ref["revision"]
                               for ref in (memory_anchors or {}).get(meeting["id"], ()) if "segment_id" in ref}
                best, mem_boost = self._memory_boost_indexed(
                    db, meeting["id"], needles, mem_targets, stop_early, fts_bundle,
                )
                if best is None:
                    continue
                if best > 0 and _title_core_match(meeting["title"], scope):
                    title_score = max(title_score, 22)
                    title_core_hits.add(meeting["id"])
                if mem_boost > 0:
                    mem_hits.add(meeting["id"])
                score = 0 if overview else title_score + best + mem_boost
                if is_named or overview or dates is not None or score or (relative and not has_needles):
                    _push_best(top, (score, created, meeting["id"]), _meeting_info(meeting), 4)
            if deferred:
                deferred.sort(key=lambda item: item[0], reverse=True)
                for rank, meeting in deferred:
                    if len(top) >= 4 and rank <= top[0][0]:
                        break
                    if self._has_final_segment(db, meeting["id"]):
                        _push_best(top, rank, _meeting_info(meeting), 4)
            ordered = sorted(top, reverse=True)
            if not ordered:
                return [], False
            highest = ordered[0][0][0]
            threshold = max(0, highest - max(5, round(highest * 0.22)))
            title_threshold = max(0, highest - max(10, round(highest * 0.45)))
            mem_threshold = max(0, highest - max(8, round(highest * 0.35)))
            kept = [
                info for rank, info in ordered
                if named or dates is not None or rank[0] >= threshold
                or (info["meeting_id"] in title_core_hits and rank[0] >= title_threshold)
                or (info["meeting_id"] in mem_hits and rank[0] >= mem_threshold)
            ]
            if relative and not compare:
                relevant = kept[:3]
                return relevant, len(relevant) > 1
            if named and not compare and len({meeting["title"] for meeting in named}) == 1:
                relevant = [info for _, info in ordered][:3]
                return relevant, len(relevant) > 1
            return kept, False

    def select(self, principal, meeting_id, question, *, topic="", aliases=(), anchor=None, memory_anchor=None,
               expanded=False, minimize=False):
        anchor_refs = anchor or ()
        memory_refs = memory_anchor or ()
        with self._read(fenced=False) as db:
            meeting = self.check_meeting(db, principal, meeting_id)
            overview = (
                not minimize
                and not anchor_refs
                and _is_single_meeting_overview(question, meeting["title"], topic, aliases)
            )
            if not (overview and self.workbench.capabilities.get("minutes_v2")):
                return self._select(
                    db, meeting, question, topic, aliases, anchor_refs, memory_refs,
                    expanded, minimize,
                )
        with self._read(fenced=True) as db:
            meeting = self.check_meeting(db, principal, meeting_id)
            return self._select(
                db, meeting, question, topic, aliases, anchor_refs, memory_refs,
                expanded, minimize,
            )

    def _select(self, db, meeting, question, topic, aliases, anchor, memory_anchor, expanded, minimize):
        overview = not minimize and not anchor and _is_single_meeting_overview(question, meeting["title"], topic, aliases)
        needles = _needles(question, topic, aliases)
        limit = _HISTORY_LIMIT if minimize else _EXPANDED_LIMIT if expanded else _OVERVIEW_LIMIT if overview else _NORMAL_LIMIT
        by_anchor = self._anchors(db, meeting["id"], anchor)
        mem_by_anchor = self._memory_anchors(db, meeting["id"], memory_anchor, limit=6 if overview else 4)
        recordings = {(rec["epoch"], rec["source"]): rec["started_at"]
                      for rec in meeting.get("recordings", ()) if rec.get("started_at") is not None}
        ordered_segments = []
        for segment in self._segments(db, meeting["id"]):
            if segment.get("transcript_disputed") or not (segment.get("text") or "").strip():
                continue
            ordered_segments.append((_segment_position(segment, recordings), segment))
        ordered_segments.sort(key=lambda item: item[0])
        index_by_id = {segment["segment_id"]: idx for idx, (_, segment) in enumerate(ordered_segments)}
        pos_by_id = {segment["segment_id"]: pos for pos, segment in ordered_segments}
        for _, (segment, _) in [*by_anchor.items(), *mem_by_anchor.items()]:
            pos_by_id.setdefault(segment["segment_id"], _segment_position(segment, recordings))
        if overview:
            self.workbench._hydrate_meeting_summary(db, meeting)
            # V2 references select original transcript excerpts only. Do not pass
            # private notes, derived Vault prose or after-meeting reassignment to a model.
            if self.workbench.capabilities.get("minutes_v2"):
                from live.minutes_service import original_hints
                hints = original_hints(self.workbench, db, meeting)
                if hints is not None:
                    meeting = {**meeting,"summary":{"result":hints}}
            chosen = self._select_overview(
                meeting, ordered_segments, index_by_id, pos_by_id, mem_by_anchor, limit
            )
            info = _meeting_info(meeting)
            return [_excerpt(info, segment, term) for segment, term in sorted(
                chosen.values(), key=lambda item: _segment_position(item[0], recordings))]
        ranked, matched_earliest, earliest, latest, decisions = [], [], [], [], []
        for position, segment in ordered_segments:
            strength, term = _match(segment["text"], needles)
            if strength:
                _push_best(ranked, (strength, *position), (segment, term), limit)
                _push_best(matched_earliest, (-position[0], -position[1]), (segment, term), 1)
            _push_best(earliest, (-position[0], -position[1]), (segment, term), 2)
            _push_best(latest, position, (segment, term), 5 if expanded else 3)
            if _DECISION.search(segment["text"]):
                _push_best(decisions, position, (segment, term), 5 if expanded else 3)
        leading = sorted(ranked, reverse=True)
        chosen = dict(by_anchor)
        mem_cap = min(limit, len(chosen) + 4)
        for sid, item in mem_by_anchor.items():
            if len(chosen) >= mem_cap:
                break
            if sid in chosen or self._has_near_duplicate(chosen, item[0], pos_by_id):
                continue
            chosen[sid] = item
        key_matches = leading[:max(2, limit // 2)]
        self._add_segments(chosen, key_matches, limit, pos_by_id=pos_by_id)
        continuations, adjacent = self._neighbours(ordered_segments, index_by_id, chosen, mem_by_anchor, key_matches)
        self._add_segments(chosen, continuations, limit, pos_by_id=pos_by_id)
        self._add_segments(chosen, matched_earliest, limit, pos_by_id=pos_by_id)
        if not minimize or not key_matches:
            # A wide current-meeting scan includes subsequent decisions that use
            # only a pronoun. A focused history scan skips unrelated bookends.
            self._add_segments(chosen, sorted(decisions, reverse=True)[:2], limit, pos_by_id=pos_by_id)
            if not minimize or not chosen:
                self._add_segments(chosen, sorted(latest, reverse=True)[:2], limit, pos_by_id=pos_by_id)
            if not minimize:
                self._add_segments(chosen, sorted(earliest, reverse=True)[:1], limit, pos_by_id=pos_by_id)
        self._add_segments(chosen, adjacent, limit, pos_by_id=pos_by_id)
        self._add_segments(chosen, leading, limit, pos_by_id=pos_by_id)
        if not minimize:
            self._add_segments(chosen, sorted(decisions, reverse=True), limit, pos_by_id=pos_by_id)
            self._add_segments(chosen, sorted(latest, reverse=True), limit, pos_by_id=pos_by_id)
            self._add_segments(chosen, sorted(earliest, reverse=True), limit, pos_by_id=pos_by_id)
        info = _meeting_info(meeting)
        return [_excerpt(info, segment, term) for segment, term in sorted(
            chosen.values(), key=lambda item: _segment_position(item[0], recordings))]

    def _select_overview(self, meeting, ordered_segments, index_by_id, pos_by_id, mem_by_anchor, limit):
        chosen = {}
        seg_by_id = {seg["segment_id"]: (idx, seg) for idx, (_, seg) in enumerate(ordered_segments)}
        summary = meeting.get("summary") or {}
        summary_result = {} if summary.get("basis_stale") else (summary.get("result") or {})
        summary_cap = min(limit, max(6, limit // 2))
        for section in ("topics", "decisions", "actions", "open_questions"):
            for item in summary_result.get(section) or ():
                if len(chosen) >= summary_cap:
                    break
                for ref in item.get("source_refs") or ():
                    sid = ref.get("segment_id")
                    found = seg_by_id.get(sid)
                    if found and found[1].get("revision") == ref.get("revision"):
                        if sid not in chosen and not self._has_near_duplicate(chosen, found[1], pos_by_id):
                            chosen[sid] = (found[1], "")
                        break
        mem_cap = min(limit, len(chosen) + 6)
        for sid, item in mem_by_anchor.items():
            if len(chosen) >= mem_cap:
                break
            if sid not in chosen and not self._has_near_duplicate(chosen, item[0], pos_by_id):
                chosen[sid] = item
        if chosen and len(chosen) < limit:
            seeds = [(index_by_id[sid], (seg, "")) for sid, (seg, _) in list(chosen.items())[:4] if sid in index_by_id]
            continuations, _ = self._neighbours(ordered_segments, index_by_id, chosen, mem_by_anchor, seeds)
            self._add_segments(chosen, continuations, min(limit, len(chosen) + 2), pos_by_id=pos_by_id)
        remaining = limit - len(chosen)
        if remaining > 0 and ordered_segments:
            bucket_count = min(remaining, len(ordered_segments), 8)
            total = len(ordered_segments)
            for b in range(bucket_count):
                if len(chosen) >= limit:
                    break
                start = (b * total) // bucket_count
                end = ((b + 1) * total) // bucket_count
                candidates = []
                for idx in range(start, max(start + 1, end)):
                    _, seg = ordered_segments[idx]
                    sid = seg["segment_id"]
                    if sid in chosen or self._has_near_duplicate(chosen, seg, pos_by_id):
                        continue
                    score = (1 if _DECISION.search(seg["text"]) else 0, min(len(seg["text"]), 400), -idx)
                    candidates.append((score, idx, seg))
                if candidates:
                    _, _, best_seg = max(candidates)
                    chosen[best_seg["segment_id"]] = (best_seg, "")
        if len(chosen) < limit:
            seeds = [(index_by_id[sid], (seg, "")) for sid, (seg, _) in list(chosen.items())[:4] if sid in index_by_id]
            continuations, _ = self._neighbours(ordered_segments, index_by_id, chosen, mem_by_anchor, seeds)
            self._add_segments(chosen, continuations, limit, pos_by_id=pos_by_id)
        return chosen

    def _memory_anchors(self, db, meeting_id, refs, *, limit=4):
        selected = list(refs[:limit])
        if not selected:
            return {}
        loaded = self._segments_by_keys(db, [(meeting_id, ref["segment_id"]) for ref in selected])
        result = {}
        for ref in selected:
            segment = loaded.get((meeting_id, ref["segment_id"]))
            if segment and not segment.get("transcript_disputed") and segment["revision"] == ref["revision"]:
                result[segment["segment_id"]] = (segment, "")
        return result

    @staticmethod
    def _has_near_duplicate(chosen, candidate, pos_by_id):
        cand_pos = pos_by_id.get(candidate["segment_id"])
        if cand_pos is None:
            return False
        for existing, _ in chosen.values():
            ex_pos = pos_by_id.get(existing["segment_id"])
            if ex_pos is not None and _is_near_duplicate(candidate, cand_pos, existing, ex_pos):
                return True
        return False

    @classmethod
    def _add_segments(cls, chosen, options, limit, *, pos_by_id=None):
        for _, (segment, term) in options:
            if len(chosen) >= limit:
                break
            sid = segment["segment_id"]
            if sid in chosen:
                continue
            if pos_by_id is not None and cls._has_near_duplicate(chosen, segment, pos_by_id):
                continue
            chosen[sid] = (segment, term)

    def _anchors(self, db, meeting_id, refs):
        if isinstance(refs, dict):
            refs = (refs,)
        require(len(refs) <= 6, "一次最多选择 6 段发言", 400)
        if not refs:
            return {}
        loaded = self._segments_by_keys(db, [(meeting_id, ref["segment_id"]) for ref in refs])
        result = {}
        for ref in refs:
            segment = loaded.get((meeting_id, ref["segment_id"]))
            require(segment and not segment.get("transcript_disputed") and segment["revision"] == ref["revision"],
                    "依据发言已被更正或撤回", 409,
                    code="source_revision_stale")
            result[segment["segment_id"]] = (segment, "")
        return result

    @staticmethod
    def _neighbours(ordered_segments, index_by_id, chosen, mem_by_anchor, key_matches):
        seeds, seen_seeds = [], set()
        for segment, _ in [*list(mem_by_anchor.values())[:2], *(entry for _, entry in key_matches[:3])]:
            sid = segment["segment_id"]
            if sid in index_by_id and sid not in seen_seeds:
                seen_seeds.add(sid)
                seeds.append(segment)
            if len(seeds) >= 4:
                break
        continuations, adjacent, seen_out = [], [], set()
        for seed in seeds:
            idx = index_by_id[seed["segment_id"]]
            stream = (seed.get("capture_epoch"), seed.get("source"))
            next_cand = None
            for j in range(idx + 1, len(ordered_segments)):
                cand = ordered_segments[j][1]
                if (cand.get("capture_epoch"), cand.get("source")) == stream:
                    next_cand = (j, cand)
                    break
            if next_cand is not None:
                j, cand = next_cand
                cid = cand["segment_id"]
                if cid not in seen_out and _is_adjacent_continuation(seed, cand):
                    seen_out.add(cid)
                    item = (j, (cand, ""))
                    if cid not in chosen and _is_mid_sentence_truncated(seed):
                        continuations.append(item)
                    elif cid not in chosen:
                        adjacent.append(item)
            for j in range(idx - 1, -1, -1):
                cand = ordered_segments[j][1]
                if (cand.get("capture_epoch"), cand.get("source")) == stream:
                    cid = cand["segment_id"]
                    if cid not in chosen and cid not in seen_out and _is_adjacent_continuation(seed, cand):
                        seen_out.add(cid)
                        adjacent.append((j, (cand, "")))
                    break
        return continuations, adjacent

    def _segments_by_keys(self, db, keys):
        unique = list(dict.fromkeys(keys))
        result = {key: None for key in unique}
        if not unique:
            return result
        id_to_key = {f"{mid}:{sid}": (mid, sid) for mid, sid in unique}
        db_ids = list(id_to_key)
        for offset in range(0, len(db_ids), _SQLITE_IN_CHUNK):
            chunk = db_ids[offset:offset + _SQLITE_IN_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            rows = db.execute(
                f"SELECT id, data FROM records WHERE kind='wb_segment' AND id IN ({placeholders}) "
                "AND json_extract(data,'$.type')='transcript.final'",
                chunk,
            ).fetchall()
            for row_id, raw in rows:
                key = id_to_key.get(row_id)
                if key is None:
                    continue
                segment = json.loads(raw)
                if not self.archive or self.archive.segment(key[0], segment):
                    result[key] = segment
        return result

    def preload_check_context(self, db, principal, evidence, *, checked, segments, meetings=None):
        """Pre-validate unique meeting_ids and batch-load wb_segment rows for authorized meetings."""
        missing_keys = []
        for ref in evidence:
            meeting_id = ref["meeting_id"]
            if meeting_id not in checked:
                try:
                    meeting = self.check_meeting(db, principal, meeting_id)
                    checked[meeting_id] = _meeting_info(meeting)
                    if meetings is not None:
                        meetings[meeting_id] = meeting
                except LiveError as exc:
                    checked[meeting_id] = exc
            if not isinstance(checked[meeting_id], LiveError):
                key = (meeting_id, ref["segment_id"])
                if key not in segments:
                    missing_keys.append(key)
        if missing_keys:
            segments.update(self._segments_by_keys(db, missing_keys))

    def _segment(self, db, meeting_id, segment_id):
        row = db.execute("SELECT data FROM records WHERE kind='wb_segment' AND id=? AND "
                         "json_extract(data,'$.type')='transcript.final'", (meeting_id + ":" + segment_id,)).fetchone()
        segment = json.loads(row[0]) if row else None
        if segment and (not self.archive or self.archive.segment(meeting_id, segment)):
            return segment
        return None

    def check(self, db, principal, evidence, *, check_metadata=True, checked=None, segments=None):
        """Validate the exact evidence already prepared locally before allowing it to leave."""
        # Preloading and validation must see the same refs, including one-shot iterators.
        evidence = tuple(evidence)
        if not evidence:
            return
        if checked is None:
            checked = {}
        if segments is None:
            segments = {}
        self.preload_check_context(db, principal, evidence, checked=checked, segments=segments)
        fields = ("revision", "event_seq", "source", "capture_epoch", "occurred_at",
                  "received_at", "audio_start_ms", "audio_end_ms")
        for ref in evidence:
            meeting_id = ref["meeting_id"]
            info = checked[meeting_id]
            if isinstance(info, LiveError):
                raise LiveError(info.args[0], info.status, **info.details)
            key = meeting_id, ref["segment_id"]
            segment = segments.get(key)
            start, text = ref.get("text_start", 0), ref["text"]
            local_dispute = ref.get("transcript_disputed") and not check_metadata and text == ""
            fresh = (segment is not None and start >= 0 and
                     (local_dispute and segment.get("transcript_disputed") or
                      not ref.get("transcript_disputed") and not segment.get("transcript_disputed")
                      and bool(text) and text == segment["text"][start:start + len(text)])
                     and all(ref.get(k) == segment.get(k) for k in fields)
                     and (not check_metadata or
                          all(ref.get(k) == val for k, val in info.items())))
            require(fresh, "依据发言已被更正或撤回，请重新提问", 409, code="source_revision_stale")
