"""Compare time-aligned versions of the same recording."""

from collections import defaultdict
import re


_SEPARATORS = re.compile(r"[\s，。！？；、!?;,]+")


def _text(rows):
    text = " ".join(row["text"] for row in rows)
    text = _SEPARATORS.sub(" ", text.strip()).strip()
    return re.sub(r"(?<=[\u3400-\u9fff]) +(?=[\u3400-\u9fff])", "", text)


def _classify(old, new):
    if not old:
        return "changed"
    before, after = _text(old), _text(new)
    if before and before == after:
        return "same"
    # Lexical changes can affect scope, including names and Chinese numerals.
    # Neither ASR pass establishes which wording was actually spoken.
    return "disputed"


def compare_transcripts(before, after):
    """Group overlapping ranges per track, including split and merged rows.

    A component can span multiple ranges, but adjacent nonoverlapping ranges
    do not connect. Undated rows are reported as a single unmatched group.
    """
    tracks = defaultdict(list)
    undated = [[], []]
    for version, rows in enumerate((before, after)):
        for row in rows:
            start, end = row.get("audio_start_ms"), row.get("audio_end_ms")
            if not isinstance(start, int) or not isinstance(end, int) or start >= end:
                undated[version].append(row)
            else:
                tracks[row.get("source") or ""].append((start, end, version, row))

    result = []
    for track in sorted(tracks):
        group, right = [[], []], -1
        for start, end, version, row in sorted(tracks[track], key=lambda item: item[:3]):
            if start >= right and any(group):
                result.append({"before": group[0], "after": group[1], "status": _classify(*group)})
                group, right = [[], []], -1
            right = max(right, end)
            group[version].append(row)
        if any(group):
            result.append({"before": group[0], "after": group[1], "status": _classify(*group)})
    if any(undated):
        result.append({"before": undated[0], "after": undated[1], "status": "disputed" if undated[0] else "changed"})
    return result
