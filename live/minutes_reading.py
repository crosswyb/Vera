"""Build the short reading view from the caller's already-authorized fact snapshot.

Do not change the underlying ledger, task identities or revision metadata. The
full per-section API remains the way to inspect every claim and its history.
"""

from collections import defaultdict
from decimal import Decimal
import re
import unicodedata

from live.business_memory import _parse_cn_numeral
from live.minutes_pipeline import SECTION_KIND, contains_quantity


_INACTIVE = {"cancelled", "superseded"}
_TENTATIVE = {"conditional", "proposed", "disputed"}
_NOISE = re.compile(r"(?:嗯|啊|好[的吧嘞]?|行吧?|对|可以|明白|收到|是的|然后)+$")
_TRANSIENT = re.compile(r"(?:投(?:一?下|个|一遍)?屏|共享(?:一下)?屏幕|听得见吗|我看一眼|记一下$)")
_NEGATION = re.compile(r"^(?:暂时?|先|已经|就|你|我们|大家|请)*(?:不(?:用|必|要|需要|再)|无需|别|取消|停止|作废|撤回|无需再)")
_ACTION = re.compile(r"约|整理|提[供交]|发[给送出布]|交付|更新|汇总|确认|安排|复核|完成|沟通|转交|补充|准备|跟进|修[改复]|联系|检查|验证|导出|归档")
_UNITS = r"毫秒|秒|分钟|小时|字节|分|条|万元|亿元|元|件|次|人|个|天|周|月|年|季度|台|套|项|倍|家|吨|万|亿"
_QUANTITY = re.compile(rf"([+-]?\d{{1,12}}(?:\.\d{{1,6}})?)\s*(%|[a-zA-Z]{{1,6}}|{_UNITS})?")
_CHANGE = r"\s*[,，]?\s*(?:上升|下降|增长|增加|减少|降|升|提高|缩短|变|调整|改|压降|降低|提升)?(?:至|到|为|成|→)了?\s*"


def _key(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def _uncertain(row):
    if row.get("basis_stale") or row.get("disagrees_with"):
        return True
    if row.get("possible_predecessors") or row.get("linkage") == "unresolved":
        return True
    if any(row.get("variant_decisions", {}).get(k) != "choose_variant"
           for k in row.get("variants", {})):
        return True
    refs = row.get("source_refs", [])
    return bool(refs) and all(r.get("disputed") for r in refs)


def task_eligible(row):
    """Only unambiguous assignments/commitments can open a new task."""
    if row.get("status") not in {"assigned", "accepted"} or _uncertain(row):
        return False
    fields = row.get("fields", {})
    text = row.get("text", "").strip()
    key = _key(text)
    if not key or _NOISE.fullmatch(key) or _TRANSIENT.search(key):
        return False
    if (fields.get("condition") or _NEGATION.match(key)
            or re.search(r"[?？]|要不要|是不是|有没有|是否|谁[来参负]|还是谁|吗$|呢$", text)
            or any(r.get("relation") == "contradicts" for r in row.get("source_refs", []))):
        return False
    if re.match(r"^(?:如果|假如|要是|有空再|这(?:个)?(?:报告|材料|文件)?$|那个$)", key):
        return False
    return bool(fields.get("deliverable") or _ACTION.search(key)
                or row.get("field_revisions", {}).get("text"))


def _normalize_quantity(value):
    number = r"[〇零一二两三四五六七八九十百千万]+?(?:点[〇零一二三四五六七八九]+)?"
    if m := re.fullmatch(rf"百分之({number})", value):
        unit = "%"
    elif m := re.fullmatch(rf"({number})(个字节|{_UNITS})", value):
        unit = "字节" if m[2] == "个字节" else m[2]
    else:
        return value
    parsed = _parse_cn_numeral(m[1])
    return parsed[0] + unit if parsed else value


def _observation(row, value):
    """Older minutes often have just one measurement. Do not infer the missing baseline."""
    if row.get("kind") != "material" or not value or len(value) > 32:
        return ()
    if not contains_quantity(row["text"], value) or not any(
        contains_quantity(r.get("quote", ""), value) and not r.get("disputed")
        for r in row.get("field_sources", {}).get("quantity", [])
    ):
        return ()
    label = row.get("topic") or ""
    if not label or re.search(r"预计|目标|可能|约为|差不多|下降了|增加了", row["text"]):
        return ()
    fields = row["fields"]
    for detail in (fields.get("subject"), fields.get("scope")):
        if detail and detail.replace("的", "") not in label.replace("的", ""):
            label += " · " + detail
    value = _normalize_quantity(value)
    if not _QUANTITY.fullmatch(value):
        return ()
    return label, "—", value, "—"


def metric_cells(row):
    """Compare only an explicit transition, never unrelated values in a topic."""
    fields = row.get("fields", {})
    label, old, new = (fields.get(k, "") for k in ("subject", "prior", "quantity"))
    if row.get("status") != "stated" or _uncertain(row):
        return ()
    if row.get("field_revisions") or fields.get("condition") or fields.get("exclusion"):
        return ()
    if not old:
        return _observation(row, new)
    if not label or not new or not all(
        any(fields[key] in r.get("quote", "") and not r.get("disputed")
            for r in row.get("field_sources", {}).get(key, []))
        for key in ("subject", "prior", "quantity")
    ):
        return ()
    before = _QUANTITY.fullmatch(_normalize_quantity(old))
    after = _QUANTITY.fullmatch(_normalize_quantity(new))
    if not before or not after or before[2] != after[2]:
        return ()
    transition = re.compile(
        re.escape(label) + r"[\s，,：:]*(?:由|从|原为|原来为|原来是)?\s*"
        + re.escape(old) + _CHANGE + re.escape(new)
    )
    for ref in row.get("source_refs", []):
        quote = ref.get("quote", "")
        if ref.get("disputed") or label not in quote or ref.get("relation") == "contradicts":
            continue
        match = transition.search(quote)
        if not match:
            continue
        if re.search(r"(?:约|大概|目标|预计|如果|假设|并未|没有|不是|可能|并非|计划|能否|是否|[?？])", quote):
            continue
        # Do not mistake the tail of 150 for 50 or the start of 25 for 2.
        suffix = quote[match.end():]
        if re.match(r"[\d.%a-zA-Z/〇零一二两三四五六七八九十百千万亿点]", suffix):
            continue
        if not before[2] and re.match(r"[\u4e00-\u9fff]", suffix):
            continue
        diff = Decimal(after[1]) - Decimal(before[1])
        sign = "+" if diff > 0 else "−" if diff < 0 else ""
        unit = " 个百分点" if before[2] == "%" else before[2] or ""
        scope = fields.get("scope")
        if scope and scope not in label:
            label += "（" + scope + "）"
        return label, before[0], after[0], f"{sign}{abs(diff):f}{unit}"
    return ()


def _facts(sections):
    # Exclude private/personal summaries and the duplicate raw source index.
    seen = set()
    for section in (*SECTION_KIND.values(), "focus", "overview"):
        for row in sections.get(section, []):
            if not row.get("text") or row.get("local_material_only"):
                continue
            ident = row.get("id") or id(row)
            if ident not in seen:
                seen.add(ident)
                yield section, row


def _anchors(row):
    return frozenset((ref["segment_id"], ref.get("revision"))
                     for ref in row.get("source_refs", []) if ref.get("segment_id"))


def _anchors_from_field(row):
    refs = row.get("field_sources", {}).get("quantity")
    return _anchors({"source_refs": refs}) if refs else _anchors(row)


def _overlapping_repeats(rows):
    """Only collapse identical evidence for the same work. Preserve human edits."""
    chosen = {}
    skipped = set()
    for section, row in rows:
        # Compare against the assignment that existed before the user checked
        # it off. Keep the revised fact, regardless of the order of the rows.
        revisions = row.get("field_revisions", {})
        original = revisions.get("status", {}).get("original_value")
        assignment = dict(row, status=original) if original else row
        if section != "actions" or assignment.get("status") not in ("assigned", "accepted"):
            continue
        anchors = _anchors(row)
        if not anchors or not task_eligible(assignment) or row.get("requires_rebind") or row.get("task_anchor_fid"):
            continue
        fields = row.get("fields", {})
        scope = (anchors, tuple(sorted(row.get("roles", {}).items())), fields.get("scope"),
                 fields.get("due"), assignment["status"])
        key = _key(row["text"])
        old = chosen.get(scope)
        if old:
            previous = old.get("field_revisions", {})
            if (previous and revisions) or (previous.keys() | revisions.keys()) - {"status"}:
                continue
            # One utterance can assign both a report and its appendix.
            explicit = (fields.get("deliverable"), old.get("fields", {}).get("deliverable"))
            if all(explicit) and _key(explicit[0]) != _key(explicit[1]):
                chosen[scope] = row
                continue
            old_key = _key(old["text"])
            if min(len(old_key), len(key)) >= 4 and (old_key in key or key in old_key):
                if previous or (not revisions and len(old_key) <= len(key)):
                    skipped.add(id(row))
                    continue
                skipped.add(id(old))
        chosen[scope] = row
    return skipped


def _conflicts(rows):
    blocked = set()
    claims = defaultdict(list)
    for _, row in rows:
        if row.get("status") == "superseded":
            continue
        if row.get("disagrees_with"):
            blocked.add(row["disagrees_with"])
        if row.get("linkage") != "restatement":
            blocked.update(row.get("possible_predecessors", ()))
        if row.get("kind") != "action":
            continue
        anchors = _anchors(row)
        if anchors:
            claims[anchors, _key(row["text"])].append(row)
    for group in claims.values():
        if len(group) < 2:
            continue
        for field in ("status", "due", "scope", "lead", "assigned", "accepted", "team"):
            values = {r.get("fields", {}).get(field) or r.get("roles", {}).get(field)
                      or r.get(field) for r in group}
            if len(values - {None, ""}) > 1:
                blocked.update(r["id"] for r in group if r.get("id"))
                break
    return blocked


def _ambiguous_decision(row):
    if row.get("field_revisions", {}).get("text"):
        return False
    text = row["text"]
    refs = row.get("source_refs", [])
    if text.endswith(("?", "？")) or any(r.get("relation") == "contradicts" for r in refs):
        return True
    # Spoken "三点开会" is not evidence for "只讨论三点".
    if re.search(r"(?:只|仅|讨论|议题).{0,4}[一二两三四五六七八九十\d]+点", text):
        return not any(re.search(r"(?:讨论|议题|问题|方面).{0,4}[一二两三四五六七八九十\d]+点", r.get("quote", ""))
                       for r in refs)
    return False


def reading_sections(sections):
    result = {k: [] for k in (*SECTION_KIND.values(), "focus", "overview", "sources", "metrics")}
    rows = list(_facts(sections))
    repeated = _overlapping_repeats(rows)
    blocked = _conflicts((section, row) for section, row in rows if id(row) not in repeated)
    background = []
    pending = []
    seen = set()
    for section, row in rows:
        state = row.get("status")
        if state in _INACTIVE or id(row) in repeated:
            continue
        key = _key(row["text"])
        if (not key or _NOISE.fullmatch(key)) and not row.get("field_revisions"):
            continue
        fields = row.get("fields", {})
        edited = bool(row.get("field_revisions"))
        kind = row.get("kind")
        section = SECTION_KIND.get(kind, section)
        doubtful = _uncertain(row) or row.get("id") in blocked
        # Repeated scans of a single utterance must not create extra work.
        anchors = _anchors(row)
        identity = (section, key, anchors or row.get("id"), state,
                    tuple(sorted(fields.items())), tuple(sorted(row.get("roles", {}).items())))
        if identity in seen and not edited:
            continue
        seen.add(identity)
        if section == "actions":
            if not kind and not state:
                result["actions"].append(row)
                continue
            if not edited and _TRANSIENT.search(key):
                continue
            if not doubtful and (state == "done" or task_eligible(row)):
                result["actions"].append(row)
                continue
        elif section == "decisions":
            doubtful |= _ambiguous_decision(row)
            if not doubtful and state not in _TENTATIVE:
                result["decisions"].append(row)
                continue
        elif section == "verification" and row.get("question_version") and not doubtful and state == "stated":
            result["verification"].append(row)
            continue
        elif section not in ("questions", "verification") and not doubtful and state not in _TENTATIVE:
            if cells := metric_cells(row):
                signature = ("measurement", cells[:3], _anchors_from_field(row), fields.get("scope"))
                if signature not in seen:
                    seen.add(signature)
                    result["metrics"].append(row)
            else:
                background.append((section, row))
            continue
        pending.append((section, row))

    # Keep decisions and deliverables intact. Limit supporting detail, not the ledger.
    picked = set()
    proposed = {r.get("topic") for _, r in rows if r.get("status") == "proposed" and r.get("topic")}

    def rank(pair):
        sec, item = pair
        responds = (sec in {"principle", "method", "needs"} and item.get("topic") in proposed
                    and item.get("fields", {}).get("reason"))
        return (not (item.get("replaces") or responds), not item.get("emphasized"),
                not re.search("必须|优先|主要|关键", item["text"]), sec not in {"principle", "needs", "method"})

    for section, row in sorted(background, key=rank):
        text_key = _key(row["text"])
        topic = _key(row.get("topic") or row["text"])
        if text_key in picked and not row.get("field_revisions"):
            continue
        if len(result["focus"]) < 3 and topic not in picked and (
            row.get("emphasized") or section not in ("materials", "positions")
        ):
            result["focus"].append(row)
            picked.update((topic, text_key))
        elif section not in {"focus", "overview"} and (len(result[section]) < 2 or row.get("field_revisions")):
            result[section].append(row)
            picked.add(text_key)

    priority = {"questions": 0, "decisions": 1, "actions": 2}
    pending.sort(key=lambda pair: (not pair[1].get("field_revisions"),
                                   pair[1].get("id") not in blocked,
                                   priority.get(pair[0], 3), not pair[1].get("emphasized")))
    labels = set()
    for section, row in pending:
        # UI folds this list. Never clip pending decisions, questions or work
        # in exported notes, even when a meeting has many disagreements.
        critical = section in priority
        if not critical and len(result["questions"]) >= 6 and not row.get("field_revisions"):
            continue
        label = (_key(row["text"]), row.get("id") if critical else None)
        if not row.get("field_revisions") and (label in labels or
                re.search(r"(?:候选\d+|原句(?:只是|并未|未|无|没有|不))", row["text"])):
            continue
        labels.add(label)
        result["questions"].append(row)
    return result


def fold_pending(lines, start, count):
    """Use the same collapsible Markdown callout in both reading exports."""
    if count <= 0:
        return
    tail = [f"> [!question]- 另有 {count} 项待确认"]
    for line in lines[start:]:
        if line.startswith("  - "):
            tail[-1] += " · " + line[4:]
        else:
            tail.append("> " + line)
    lines[start:] = tail


def reading_payload(sections):
    short = reading_sections(sections)
    view = {k: short[k] for k in ("focus", "decisions", "actions", "questions")}
    view["metrics"] = [dict(r, cells=list(metric_cells(r))) for r in short["metrics"]]
    grouped = defaultdict(list)
    for rows in short.values():
        for row in rows:
            name = row.get("topic") or row["text"]
            grouped[name].append(row)
    # Include the original positions behind corrections without changing their state.
    for _, row in _facts(sections):
        group = grouped.get(row.get("topic"))
        if group and len(group) < 6 and row not in group:
            group.append(row)
    view["topics"] = [{"title": k, "items": items} for k, items in grouped.items()]
    return view
