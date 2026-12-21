"""Deterministic article layout for a single, already-authorized transcript snapshot."""

import base64
import hashlib
from datetime import datetime
from functools import lru_cache
from html import escape
from pathlib import Path
from string import Template


_ASSETS = Path(__file__).resolve().parents[1] / "templates" / "transcript_reading"


@lru_cache(maxsize=1)
def _assets():
    def inline(name, tag):
        content = (_ASSETS / name).read_text(encoding="utf-8")
        # These are packaged source files, never user data.
        if "</" + tag in content.lower():
            raise ValueError(f"unexpected closing tag in {name}")
        token = base64.b64encode(hashlib.sha256(content.encode("utf-8")).digest()).decode("ascii")
        return content, token

    return (
        Template((_ASSETS / "reading.html").read_text(encoding="utf-8")),
        *inline("reading.css", "style"),
        *inline("reading.js", "script"),
    )


class ReadingTextError(ValueError):
    """The HTML serialization cannot faithfully preserve this character."""


def _text(value):
    # HTML tokenization otherwise normalizes carriage return characters.
    # NUL cannot be accurately represented by an HTML text node.
    if "\x00" in value:
        raise ReadingTextError("transcript cannot preserve a NUL character in HTML")
    return escape(value, quote=True).replace("\r", "&#13;")


def _blocks(records):
    batch, size = [], 0
    for index, record in records:
        annotated = record.get("capture_epoch") == "manual" or record.get("transcript_disputed")
        length = len(record["text"])
        if batch and (annotated or len(batch) == 4 or size + length > 115):
            yield batch
            batch, size = [], 0
        if annotated:
            yield [(index, record)]
        else:
            batch.append((index, record))
            size += length
    if batch:
        yield batch


def _named_blocks(records, tags):
    """Only verified matching people may share an article block."""
    batch = []
    size = 0
    last_tag = None
    for index, record in records:
        tag = tags.get(index - 1)
        length = len(record["text"])
        if batch and (tag != last_tag or len(batch) == 4 or size + length > 115):
            yield batch
            batch, size = [], 0
        if tag is None or record.get("capture_epoch") == "manual" or record.get("transcript_disputed"):
            yield [(index, record)]
        else:
            batch.append((index, record))
            last_tag = tag
            size += length
    if batch:
        yield batch


def _clock(offset_ms):
    seconds = offset_ms // 1000
    hours, remaining = divmod(seconds, 3600)
    minutes, seconds = divmod(remaining, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def render_reading_html(meeting, segments, *, version, sound_offsets=None, incomplete=False, confirmed_tags=None):
    """Keep every text slice in order; offsets are supplied only by the archive gate."""
    sound_offsets = sound_offsets or {}
    template, style, style_hash, script, script_hash = _assets()
    title = _text(meeting["title"])
    date = datetime.fromtimestamp(meeting["created_at"]).astimezone().date().isoformat()
    date_html = f'<time datetime="{date}">{date}</time> · '
    count = len(segments)
    sections, links = [], []
    visible_second = -1
    latest_proven_offset = -1
    # Keep a section about the size of the approved sample; very long meetings
    # should not fill the first screen with dozens of navigation links.
    section_size = max(30, (count + 19) // 20)
    for start in range(0, count, section_size):
        stop = min(count, start + section_size)
        first = start + 1
        heading = str(first) if first == stop else f"{first}–{stop}"
        if section_size < count:
            links.append(f'<a href="#r{first}">{heading}</a>')
            sections.append(f'<section id="r{first}" aria-labelledby="h{first}"><h2 id="h{first}">记录 {heading}</h2>')
        else:
            sections.append('<section aria-label="转写正文">')
        records = zip(range(first, stop + 1), segments[start:stop])
        blocks = _blocks(records) if confirmed_tags is None else _named_blocks(records, confirmed_tags)
        for block in blocks:
            utterances = [f'<p class="utterance">{_text(record["text"])}</p>' for _, record in block]
            if confirmed_tags is not None:
                utterances = [f'<p class="utterance" id="original-{ordinal}">{_text(record["text"])}</p>'
                              for ordinal, record in block]
            number, first_record = block[0]
            earlier_offset = latest_proven_offset
            block_offsets = [sound_offsets.get(index - 1) for index, _ in block]
            latest_proven_offset = max([earlier_offset] + [value for value in block_offsets if value is not None])
            manual = first_record.get("capture_epoch") == "manual"
            disputed = bool(first_record.get("transcript_disputed"))
            if manual or disputed:
                label = "文字补充 · 待核对" if manual and disputed else "文字补充" if manual else "转写待核对"
                kind = "review" if disputed else "note"
                sections.append(f'<div class="annotation {kind}"><strong class="annotation-title">{label}</strong>'
                                + "".join(utterances) + "</div>")
                continue

            lead = sound_offsets.get(number - 1)
            clock = ""
            if (lead is not None and lead >= earlier_offset and lead // 1000 > visible_second
                    and all(value is not None for value in block_offsets)
                    and all(first <= second for first, second in zip(block_offsets, block_offsets[1:]))):
                clock = f'<p class="reading-clock"><time aria-label="录音相对时间 {_clock(lead)}">{_clock(lead)}</time></p>'
                visible_second = lead // 1000
            speaker = ""
            if confirmed_tags is not None and (tag := confirmed_tags.get(number - 1)):
                speaker = f'<p class="annotation-title">{_text(tag[-1])}</p>'
            sections.append('<div class="cluster">' + clock + speaker + "".join(utterances) + "</div>")
        sections.append("</section>")
    navigation = ('<nav aria-label="阅读导航"><span>跳到记录</span>' + "".join(links) + "</nav>") if links else ""
    coverage = "<p>有些录音片段未能完整转写，本稿仅含现有记录。</p>" if incomplete else ""
    if confirmed_tags is not None:
        coverage += "<p>本机受管实名稿 · 仅显示人工确认称呼。另存或已复制的副本无法由 Vera 撤回。</p>"
    return template.substitute(
        title=title, date_html=date_html, count=count, version=version, navigation=navigation, article="\n".join(sections),
        coverage_note=coverage,
        style=style, style_hash=style_hash, script=script, script_hash=script_hash,
    )
