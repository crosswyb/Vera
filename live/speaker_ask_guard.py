"""A deliberately narrow local interpretation of explicit speaker questions.

This is not an NLP name detector. It recognizes a small auditable set of
Chinese requests to read what a person said or personally committed to.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
import re
import unicodedata

from live.store import LiveError


_TIME = "上周|本周|昨天|今天|本场|这场|本次会议|刚才"
_NAME = r"[㐀-鿿·]{2,10}?|[A-Za-z][A-Za-z .'-]{0,24}?"
_NOT_PERSON = {"模型","系统","软件","文章","这份报告","报告","这段材料","方案","产品","Vera","vera","大家","所有人",
               "我们","他们","领导们","会议","本周","上周","今天"}
_EXCLUDED_SUBJECTS = {value.casefold() for value in _NOT_PERSON}
_EXPLICIT = re.compile(
    rf"^(?:请问|帮我查(?:一下)?|我想知道|麻烦查(?:一下)?)?\s*"
    rf"(?P<prefix>{_TIME})?\s*(?P<who>{_NAME})\s*(?P<suffix>{_TIME})?"
    r"\s*(?:在会上|在会议中|当时)?\s*(?P<verb>承诺(?:过|了)?|答应(?:过|了)?|保证(?:过|了)?|"
    r"说(?:过|了)?|提到(?:过|了)?|问(?:过|了)?|回答(?:过|了)?)"
    r"(?:了)?\s*(?:什么(?:事(?:情)?|话|内容)?|啥|哪些(?:事(?:情)?|话|内容)?)(?:吗|呢)?$",
    re.IGNORECASE,
)
_FOLLOW = re.compile(
    r"^(?:他|她|那位发言人|这个人|这位|这个|刚才那条).{0,26}(?:答应|承诺|说过|说了|原话|呢|哪句话|什么|咋说).{0,18}$"
    r"|^(?:还有吗|还有呢|还有什么|再说具体一点|详细点|请继续|继续|说详细些)$"
)
_NO_EVIDENCE = "没有可用的已确认人物原话。请在本机「原话证据」核对人物、会议和授权。本次未发送给文字模型。"
_AMBIGUOUS = "有多位已确认人物使用相同称呼。请在本机「原话证据」明确选择一位。本次未发送给文字模型。"
_NARROW = "当前开启了本机人物保护，自由输入不会自动交给文字模型。请单独写明要查的本机人物原话，或在「原话证据」中选择。此处暂不提供外发确认。"


@dataclass(frozen=True)
class PersonAsk:
    who: str = ""
    when: str = ""
    commitments_only: bool = False
    needs_selector: bool = False


def parse_person_ask(text, *, previous_private=False):
    normalized = unicodedata.normalize("NFKC", text).strip()
    explicit_local = normalized.startswith(("仅本机人物查询:","本机人物原话:"))
    if explicit_local:
        normalized = normalized.partition(":")[2].strip()
    if not normalized:
        return PersonAsk(needs_selector=True) if explicit_local else None
    normalized = normalized[:1000]
    clauses = [part.strip(" ，,。") for part in re.split(r"[。！？!?；;\n]+", normalized) if part.strip(" ，,。")]
    if previous_private and any(_FOLLOW.fullmatch(part) for part in clauses):
        return PersonAsk(needs_selector=True)
    hits = []
    for part in clauses:
        candidate = _EXPLICIT.fullmatch(part)
        if candidate is not None and candidate["who"].strip().casefold() not in _EXCLUDED_SUBJECTS:
            hits.append(candidate)
    if len(hits) == 1 and len(clauses) == 1:
        hit = hits[0]
        return PersonAsk(hit["who"].strip(), hit["suffix"] or hit["prefix"] or "",
                         hit["verb"].startswith(("答应","承诺","保证")))
    if hits or explicit_local:
        return PersonAsk(needs_selector=True)
    return None


def _calendar_bounds(when, now):
    local = datetime.fromtimestamp(now).astimezone()
    today = local.replace(hour=0,minute=0,second=0,microsecond=0)
    monday = today - timedelta(days=today.weekday())
    match when:
        case "上周":
            return (monday-timedelta(days=7)).timestamp(),monday.timestamp()
        case "本周":
            return monday.timestamp(),(monday+timedelta(days=7)).timestamp()
        case "昨天":
            return (today-timedelta(days=1)).timestamp(),today.timestamp()
        case "今天":
            return today.timestamp(),(today+timedelta(days=1)).timestamp()
    return None


def _name(value):
    return unicodedata.normalize("NFKC",value.strip()).casefold()


def local_speaker_answer(db,service,actor,meeting_id,query,*,read_allowed):
    """Project only currently authorized local evidence, never raw retrieval."""
    if not read_allowed:
        return _NO_EVIDENCE,[]
    if query.needs_selector:
        return _NARROW,[]
    rows=[]
    bounds = _calendar_bounds(query.when,service.now())
    if meeting_id:
        try:
            meeting, grant = service.speaker._owner_grant(db,actor,meeting_id)
        except LiveError:
            pass
        else:
            if bounds is None or bounds[0] <= meeting["created_at"] < bounds[1]:
                rows.extend(service._rows(db,actor,meeting,grant,exact_name=query.who))
    if bounds is not None:
        # Only consider scopes with their own live, owner-issued history
        # permission. Do not search any other transcripts or model evidence.
        history_ids = service.history_candidate_ids(db,actor)
        if history_ids is None:
            return _NARROW,[]
        for source in history_ids:
            if source == meeting_id:
                continue
            try:
                historical,grant=service.speaker._owner_grant(db,actor,source)
            except LiveError:
                continue
            if bounds[0] <= historical["created_at"] < bounds[1]:
                rows.extend(service._rows(db,actor,historical,grant,history=True,exact_name=query.who))
    matching=[row for row in rows if _name(row["display_name"])==_name(query.who)]
    subjects={row["person_id"] for row in matching}
    if len(subjects)>1:
        return _AMBIGUOUS,[]
    if query.commitments_only:
        matching=[row for row in matching if row["classification"]=="first_person_commitment"]
    if not matching:
        return _NO_EVIDENCE,[]
    answer="以下只显示已获准的本机原话，不推断责任或截止时间。本次未发送给文字模型。"
    if len(matching)>6:
        answer+=" 当前只显示前 6 条；其余请到本机原话证据查看。"
    literals=[]
    for row in matching[:6]:
        verbatim=row["display_name"]+"： "+row["quote"]
        answer+="\n\n"
        start=len(answer)
        answer+=verbatim
        literals.append([start,len(answer)])
    return answer,literals
