"""Deterministic, no-script Markdown projection of an authorized minutes revision."""

import hashlib
import json
import re
import unicodedata

from live.minutes_pipeline import PUBLISHABLE_FIELD_LABELS, ROLE_KEYS
from live.minutes_reading import fold_pending, metric_cells, reading_sections, task_eligible
from live.store import require


LABELS = {
    "focus": "全场重点",
    "overview": "概述",
    "discussion": "讨论",
    "positions": "各方观点",
    "needs": "需求与回应",
    "decisions": "明确决定",
    "actions": "全部工作",
    "personal": "与我相关",
    "questions": "未决问题",
    "verification": "问题查证",
    "materials": "相关资料",
    "sources": "依据与原话",
    "definition": "概念定义",
    "principle": "原则与限制",
    "method": "方法与步骤",
}
TEMPLATES = {
    "leader": ("领导会", ["focus", "principle", "decisions"]),
    "customer": ("客户沟通", ["focus", "needs", "positions"]),
    "project": ("项目例会", ["focus", "actions", "decisions"]),
    "personal": ("个人复盘", ["focus", "personal", "questions"]),
    "technical": ("技术研讨", ["focus", "positions", "verification"]),
    "learning": ("学习与课程", ["focus", "definition", "principle", "method"]),
}
OUTPUT_NAMES = {
    "minutes": "会议纪要",
    "personal": "个人会议笔记",
    "verification": "问题查证档案",
    "note": "我的手记",
    "knowledge": "知识",
    "transcript": "全文转写",
}
REQUIRED = [
    "focus",
    "overview",
    "discussion",
    "positions",
    "needs",
    "decisions",
    "actions",
    "personal",
    "questions",
    "verification",
    "materials",
    "sources",
]


_MD_ESCAPE = {
    "<": "&#60;",
    ">": "&#62;",
    "[": "&#91;",
    "]": "&#93;",
    "`": "&#96;",
    "\\": "&#92;",
    "^": "&#94;",
    "|": "&#124;",
    "#": "&#35;",
    "~": "&#126;",
    "$": "&#36;",
}
_STATUS_LABELS = {
    "stated": "陈述",
    "proposed": "提议待定",
    "assigned": "已指派",
    "accepted": "已认领",
    "conditional": "有条件",
    "done": "已完成",
    "cancelled": "已取消",
    "superseded": "已替代",
    "disputed": "待核实",
}


_STRIP_CATEGORIES = frozenset(("Cf", "Cc"))
_HR_RE = re.compile(r"[-*_](?:\s*[-*_]){2,}")
_OL_RE = re.compile(r"\d{1,9}[.)]\s")
_ASCII_TRANSLATE = {
    **{
        cp: None
        for cp in range(128)
        if unicodedata.category(chr(cp)) in _STRIP_CATEGORIES
    },
    **{ord(k): v for k, v in _MD_ESCAPE.items()},
}
_ASCII_SPECIAL_RE = re.compile(
    "[" + "".join(re.escape(chr(cp)) for cp in sorted(_ASCII_TRANSLATE)) + "]"
)
_PRECOMPUTED_STRIP_RANGES = {
    "15.0.0": (
        (0, 31),
        (127, 159),
        (173, 173),
        (1536, 1541),
        (1564, 1564),
        (1757, 1757),
        (1807, 1807),
        (2192, 2193),
        (2274, 2274),
        (6158, 6158),
        (8203, 8207),
        (8234, 8238),
        (8288, 8292),
        (8294, 8303),
        (65279, 65279),
        (65529, 65531),
        (69821, 69821),
        (69837, 69837),
        (78896, 78911),
        (113824, 113827),
        (119155, 119162),
        (917505, 917505),
        (917536, 917631),
    ),
}
_FULL_TEXT_TRANSLATE = None
_FULL_TEXT_SPECIAL_RE = None


def _get_full_text_tables():
    global _FULL_TEXT_TRANSLATE, _FULL_TEXT_SPECIAL_RE
    table = _FULL_TEXT_TRANSLATE
    regex = _FULL_TEXT_SPECIAL_RE
    if table is not None and regex is not None:
        return table, regex
    precomputed = _PRECOMPUTED_STRIP_RANGES.get(unicodedata.unidata_version)
    if precomputed is not None:
        built = {
            cp: None
            for start, end in precomputed
            for cp in range(start, end + 1)
        }
    else:
        built = {
            cp: None
            for cp in range(0x110000)
            if unicodedata.category(chr(cp)) in _STRIP_CATEGORIES
        }
    built.update({ord(k): v for k, v in _MD_ESCAPE.items()})
    cps = sorted(built)
    ranges = []
    start = prev = cps[0]
    for cp in cps[1:]:
        if cp == prev + 1:
            prev = cp
        else:
            ranges.append((start, prev))
            start = prev = cp
    ranges.append((start, prev))
    pattern = (
        "["
        + "".join(
            re.escape(chr(a))
            if a == b
            else f"{re.escape(chr(a))}-{re.escape(chr(b))}"
            for a, b in ranges
        )
        + "]"
    )
    compiled = re.compile(pattern)
    _FULL_TEXT_TRANSLATE = built
    _FULL_TEXT_SPECIAL_RE = compiled
    return built, compiled


def _md_escape_match(match):
    return _MD_ESCAPE.get(match.group(0), "")


def text(value):
    # Keep user content readable while preventing HTML, wikilink, embed, fence, math, comment or block injection.
    raw = " ".join(str(value or "").split())
    if not raw:
        return ""
    if raw.isascii():
        escaped = _ASCII_SPECIAL_RE.sub(_md_escape_match, raw)
    else:
        _, special_re = _get_full_text_tables()
        escaped = special_re.sub(_md_escape_match, raw)
    if "%%" in escaped:
        escaped = escaped.replace("%%", "&#37;&#37;")
    if escaped:
        c0 = escaped[0]
        if (
            c0 in "-*+_"
            and (escaped.startswith(("- ", "* ", "+ ")) or _HR_RE.fullmatch(escaped))
        ) or (c0.isdecimal() and _OL_RE.match(escaped)):
            return f"&#{ord(c0)};" + escaped[1:]
    return escaped


def draft_body(value):
    """Only headings and bullet lists from unverified prose may create markup."""
    lines = []
    for line in value.splitlines():
        line = line.strip()
        if line.startswith("#"):
            lines.append("## " + text(line.lstrip("# ")))
        elif line.startswith(("- ", "* ")):
            lines.append("- " + text(line[2:]))
        else:
            lines.append(text(line))
    return "\n".join(lines)


def note_body(value):
    raw_lines = str(value or "").splitlines()
    if not raw_lines:
        return ""
    return "\n".join(text(line) if line.strip() else "" for line in raw_lines)


def opaque(*fields):
    return hashlib.sha256(
        json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()[:30]


def yaml_value(value):
    return json.dumps(value, ensure_ascii=False)


def options():
    return [
        {
            "id": key,
            "label": value[0],
            "sections": value[1] + [s for s in REQUIRED if s not in value[1]],
        }
        for key, value in TEMPLATES.items()
    ]


def safe_wikilink(path, block=None, label=None):
    # Path comes exclusively from accepted server-side path components; never interpret label Markdown.
    stem = path.removesuffix(".md")
    return (
        "[["
        + stem
        + ("#^" + block if block else "")
        + ("|" + text(label) if label else "")
        + "]]"
    )


def taskid(vault, mid, fid):
    return "t-" + opaque(vault, mid, fid)[:16]


def _reference_label(ref):
    at = ref.get("start_ms")
    if type(at) is not int or at < 0:
        return "原话"
    minutes, seconds = divmod(at // 1000, 60)
    return f"{minutes // 60:02d}:{minutes % 60:02d}:{seconds:02d}" if minutes >= 60 else f"{minutes:02d}:{seconds:02d}"


def render(
    note,
    *,
    mid,
    vault,
    series,
    rev,
    kind,
    source,
    path,
    clock,
    previous=None,
    edited=False,
    task_anchors=None,
    allow_new_tasks=False,
    sections_order=None,
    only_fact=None,
    bindings=None,
    transcript_target=None,
):
    require(kind in OUTPUT_NAMES, "文件种类无效", 400)
    require(
        kind in ("note", "knowledge", "transcript")
        or note.get("complete") is True
        or (kind in ("minutes", "personal", "verification") and bool(note.get("run"))),
        "尚无完整纪要；不会导出空壳",
        409,
    )
    var = note.get("sections", {})
    note_fresh = note.get("complete") is True and not note.get("basis_stale")
    actionable = set()
    if kind in ("minutes", "personal"):
        reading = reading_sections(var)
        # The personal template keeps its detail, but cannot mint a checkbox
        # for a claim routed to review, merged into a different task, or stale.
        actionable = {
            row.get("id") for row in reading["actions"]
            if note_fresh
            and not row.get("basis_stale")
            and (task_eligible(row) or ("kind" not in row and "status" not in row))
        }
        if kind == "minutes":
            var = reading
    title = str(note.get("title") or "未命名会议")
    meeting_token = opaque(vault["id"], mid, "meeting")
    current = "vera://open/" + meeting_token + "/current"
    page = opaque(series, rev)
    layout = vault.get("template_layout", {})
    extra_tags = [
        t for t in layout.get("tags", []) if t not in ("Vera", OUTPUT_NAMES[kind])
    ]
    lines = [
        "---",
        "vera_id: " + yaml_value(page),
        "vera_series: " + yaml_value(series),
        "vera_rev: " + str(rev),
        "vera_writer: " + yaml_value(vault["writer"]),
        "vera_published: " + yaml_value(clock),
        "tags: " + yaml_value(["Vera", OUTPUT_NAMES[kind], *extra_tags]),
    ]
    for key, value in layout.get("properties", {}).items():
        lines.append(yaml_value(key) + ": " + yaml_value(value))
    for entity_link in bindings or ():
        lines.append(
            entity_link.get("label", "关联")
            + str(entity_link["order"])
            + ": "
            + yaml_value(safe_wikilink(entity_link["path"]))
        )
    heading = text((layout.get("title_prefix", "") + " " + title).strip()) + " · " + OUTPUT_NAMES[kind]
    notice = "本页记录发布时的内容与分工。"
    if kind == "minutes" and note.get("draft"):
        # A page may outlive the version that was current when we wrote it.
        # Never rewrite prior pages to mark them obsolete.
        heading += f" · 第 {rev} 版"
        notice = "本页记录发布时的安排，后续可能有更新。执行前请"
    lines += [
        "---",
        "",
        "# " + heading,
        "",
        f"> {notice}[在 Vera 看当前版]({current})",
    ]
    if previous:
        lines.append("> 上一版：" + safe_wikilink(previous))
    if kind == "minutes" and note.get("draft"):
        lines.append("> 本机修订稿。" if note.get("document_manual") else "> 自动整理，未经逐条核对。")
    elif kind == "minutes":
        lines.append("> 本页为摘要，完整讨论和修订记录见 Vera 的「全部事实」。")
    if kind in ("minutes", "personal", "verification") and note.get("basis_stale"):
        lines.append("> 转写或查证依据在生成后有更新，以下保留上一版内容。")
    if edited:
        lines.append("> 上版有库内编辑，保留在原页，未自动合入。")
    if kind in ("minutes", "personal", "verification", "transcript") and note.get("transcript_gaps"):
        lines.append("> 转写或录音存在缺口，本页只涵盖已保存的发言。")
    lines.append("")
    new_anchors, deep_links = {}, {}
    if kind == "minutes" and note.get("draft"):
        return "\n".join([*lines, draft_body(note["draft"]), ""]), {}, {}
    if kind == "note":
        lines += [note_body(note.get("body")), ""]
        if note.get("offset_ms") is not None:
            lines += ["会议时间点：" + str(note["offset_ms"] // 1000) + " 秒", ""]
        return "\n".join(lines), new_anchors, deep_links
    if kind == "transcript":
        for s in note["transcript"]:
            tok = opaque(vault["id"], mid, s["id"], s["revision"], "source")
            deep_links[tok] = {"segment_id": s["id"], "revision": s["revision"]}
            seconds = int(s.get("audio_start_ms") or 0) // 1000
            loc = f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"
            lines += [
                "["
                + loc
                + "](vera://open/"
                + meeting_token
                + "/"
                + tok
                + ")"
                + (" · 有转录分歧" if s.get("transcript_disputed") else ""),
                "",
                text(s["text"]) + " ^s-" + tok,
                "",
            ]
        return "\n".join(lines), new_anchors, deep_links
    if kind == "knowledge":
        k = note["knowledge"]
        lines += [
            text(k["body"]),
            "",
            "适用范围：" + text(k["scope"]),
            "",
            "理由：" + text(k["reason"]),
            "",
        ]
        for key, label in (
            ("steps", "步骤"),
            ("condition", "条件"),
            ("exclusion", "明确排除"),
            ("limitation", "来源局限"),
        ):
            if k.get(key):
                lines.extend([label + "：" + text(k[key]), ""])
        for ref in k["source_refs"]:
            source_mid = ref.get("source_mid", mid)
            mt = opaque(vault["id"], source_mid, "meeting")
            tok = opaque(
                vault["id"], source_mid, ref["segment_id"], ref["revision"], "source"
            )
            deep_links[tok] = {
                "segment_id": ref["segment_id"],
                "revision": ref["revision"],
                "source_mid": source_mid,
            }
            lines.append(
                "出处："
                + text(ref.get("source_title") or "本场会议")
                + " · [查看原话](vera://open/"
                + mt
                + "/"
                + tok
                + ")"
            )
            if vault["quotes"] and ref.get("quote"):
                lines.append("引文：" + text(ref["quote"]))
        for source in k.get("external_sources", []):
            lines.append(
                "外部来源："
                + text(source["url"])
                + "（"
                + text(source["accessed_at"])
                + "）"
            )
        return "\n".join(lines), new_anchors, deep_links
    shown_quotes = set()

    def citations(row, *, in_table=False):
        links, seen = [], set()
        for ref in row.get("source_refs") or []:
            if not isinstance(ref, dict) or not ref.get("segment_id"):
                continue
            sid, revision = str(ref["segment_id"]), ref.get("revision")
            tok = opaque(vault["id"], mid, sid, revision, "source")
            if tok in seen:
                continue
            seen.add(tok)
            deep_links[tok] = {"segment_id": sid, "revision": revision}
            label = _reference_label(ref)
            if transcript_target and tok in transcript_target["sources"]:
                link = safe_wikilink(transcript_target["path"], "s-" + tok, label)
                if in_table:
                    link = link.replace("|", r"\|")
            else:
                link = "[" + label + "](vera://open/" + meeting_token + "/" + tok + ")"
            if vault.get("quotes") and isinstance(ref.get("quote"), str):
                quote = text(ref["quote"])
                if quote and quote not in shown_quotes and quote != text(row.get("text")):
                    shown_quotes.add(quote)
                    link += " " + quote
            links.append(link)
            if kind == "minutes" and len(links) == 3:
                break
        return " · ".join(links)

    order = list(sections_order or dict(TEMPLATES)[vault["template"]][1])
    order += [
        k
        for k in REQUIRED
        if k not in order and (kind == "personal" or k != "personal")
    ]
    if kind == "minutes":
        order = [s for s in order if s != "personal"]
        order.insert(order.index("focus") + 1, "metrics")
        order.extend(sec for sec in ("definition", "principle", "method") if sec not in order)
    if kind == "verification":
        order = ["verification"]
    for sec in order:
        items = var.get(sec) or []
        if sec == "metrics":
            if items:
                data = [(row, metric_cells(row)) for row in items]
                compare = any(cells[1] != "—" for _, cells in data)
                lines += ["## 关键数据", ""]
                if compare:
                    lines += ["| 指标 | 原值 | 记录值 | 变化 | 原话 |", "| --- | ---: | ---: | ---: | --- |"]
                else:
                    lines += ["| 指标 | 记录值 | 原话 |", "| --- | ---: | --- |"]
                for row, values in data:
                    cells = [text(cell) for cell in (values if compare else values[::2])]
                    cells.append(citations(row, in_table=True))
                    lines.append("| " + " | ".join(cells) + " |")
                lines.append("")
            continue
        if kind != "minutes" and sec in ("definition", "method", "principle") and not items:
            items = [i for i in var.get("focus", []) if i.get("kind") == sec]
        if not items and kind == "minutes":
            continue
        label = LABELS[sec]
        if kind == "minutes":
            label = {"questions": "待确认", "actions": "后续工作"}.get(sec, label)
        lines += ["## " + label, ""]
        if not items:
            lines += ["尚无有据条目。", ""]
            continue
        fold = kind == "minutes" and sec == "questions" and not only_fact and len(items) > 6
        for index, row in enumerate(items):
            if fold and index == 6:
                lines.append("")
                fold_start = len(lines)
            if not isinstance(row, dict) or (
                only_fact and str(row.get("id")) != only_fact
            ):
                continue
            fid = str(row.get("id") or "")
            description = (
                "本机原话定位"
                if (sec == "sources" or row.get("kind") == "source")
                and not vault.get("quotes")
                else text(row.get("text"))
            )
            if not description:
                continue
            line = "- " + description
            if (sec in {"actions", "personal"} or row.get("kind") == "action") and fid:
                tid = taskid(vault["id"], mid, fid)
                anchor = (task_anchors or {}).get(tid) or new_anchors.get(tid)
                parent_fid = row.get("task_anchor_fid")
                if (
                    isinstance(parent_fid, str)
                    and parent_fid.strip()
                    and not row.get("requires_rebind")
                ):
                    old = (task_anchors or {}).get(
                        taskid(vault["id"], mid, parent_fid)
                    ) or new_anchors.get(taskid(vault["id"], mid, parent_fid))
                    line += " · " + (
                        safe_wikilink(old["path"], old["block"], "经核对的原任务位置")
                        if old and not old.get("missing")
                        else "已确认承接，原位置不可用，请重新绑定"
                    )
                elif row.get("requires_rebind"):
                    line += " · 工作承接待确认，不新建可勾选项"
                    if anchor and not anchor.get("missing"):
                        line += " · " + safe_wikilink(
                            anchor["path"], anchor["block"], "原任务位置（关系待确认）"
                        )
                elif allow_new_tasks and note_fresh and sec == "actions" and anchor is None and row["id"] in actionable and not row.get("basis_stale"):
                    if layout.get("tasks", "checkbox") == "checkbox":
                        new_anchors[tid] = {"path": path, "block": tid}
                        line = "- [ ] " + description + " ^" + tid
                    else:
                        line = "- " + description
                elif anchor and anchor.get("missing"):
                    line += " · 原任务块不可用，请重新绑定"
                elif anchor:
                    line += " · " + safe_wikilink(
                        anchor["path"], anchor["block"], "首次任务位置"
                    )
                elif not allow_new_tasks or sec == "personal":
                    # Do not add extra checkboxes when this output does not own them.
                    line += " · [在 Vera 查看](" + current + ")"
            lines.append(line)
            field_revs = row.get("field_revisions") or {}
            if t_rev := field_revs.get("text"):
                orig_text = t_rev.get("original_value")
                lines.append(
                    f"  - 表述来源：会后修订（原表述：{text(orig_text)}）"
                    if orig_text
                    else "  - 表述来源：会后修订"
                )
            if links := citations(row):
                lines.append("  - " + links)
            status = _STATUS_LABELS.get(row.get("status"))
            if kind == "minutes" and sec == "questions":
                status = f"待核实（{status}）" if status and status != "待核实" else "待核实"
            if status and (
                sec in ("actions", "questions") or row.get("status") != "stated" or "status" in field_revs
            ):
                if s_rev := field_revs.get("status"):
                    orig_status = s_rev.get("original_value")
                    suffix = (
                        f"（原值：{_STATUS_LABELS.get(orig_status, text(orig_status))}；来源：会后修订）"
                        if orig_status
                        else "（来源：会后修订）"
                    )
                    lines.append("  - 状态：" + status + suffix)
                else:
                    lines.append("  - 状态：" + status)
            if kind == "minutes" and (sec == "actions" or row.get("kind") == "action") and not any(
                value and value != "本人" for key, value in (row.get("roles") or {}).items()
                if key in ("lead", "assigned", "accepted", "team")
            ):
                lines.append("  - 负责人待确认")
            for group in ("fields", "roles"):
                for key, value in (row.get(group) or {}).items():
                    if (
                        key not in PUBLISHABLE_FIELD_LABELS
                        or not isinstance(value, str)
                        or not value
                    ):
                        continue
                    if kind == "minutes" and key not in field_revs and text(value) == description:
                        continue
                    if (
                        kind != "personal"
                        and group == "roles"
                        and key in ROLE_KEYS
                        and value == "本人"
                    ):
                        continue
                    item_line = "  - " + PUBLISHABLE_FIELD_LABELS[key] + "：" + text(value)
                    if rev_info := field_revs.get(key):
                        orig_val = rev_info.get("original_value")
                        if orig_val and not (
                            kind != "personal" and key in ROLE_KEYS and orig_val == "本人"
                        ):
                            item_line += f"（原值：{text(orig_val)}；来源：会后修订）"
                        else:
                            item_line += "（来源：会后修订）"
                    lines.append(item_line)
            for detail in (
                "condition",
                "status_label",
                "due_raw",
                "response",
                "limitations",
            ):
                if isinstance(row.get(detail), str) and row[detail]:
                    lines.append("  - " + text(row[detail]))
        if fold:
            fold_pending(lines, fold_start, len(items) - 6)
        lines.append("")
    return "\n".join(lines), new_anchors, deep_links
