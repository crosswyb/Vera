"""Read OpenAI-compatible SSE without exposing raw reasoning or partial JSON.

Progress is advisory. Only the normal complete-response validation can publish
an answer. Providers returning one JSON response remain supported in-place.
"""

import json
import time

import requests
from pydantic_core import from_json

DECODED_LIMIT = 1_000_000
STREAM_WIRE_LIMIT = 16_000_000
STREAM_IDLE_TIMEOUT = 35.0
SHORT_ANSWER_PARSE_INTERVAL = 0.12


def _set_raw_socket_idle_timeout(response, idle_timeout):
    if not idle_timeout or idle_timeout <= 0:
        return
    raw = getattr(response, "raw", None)
    if raw is None:
        return
    fp = getattr(raw, "_fp", None)
    sock = getattr(getattr(getattr(fp, "fp", None), "raw", None), "_sock", None)
    if sock is None:
        sock = getattr(getattr(raw, "_connection", None), "sock", None)
    if sock is not None and hasattr(sock, "gettimeout") and hasattr(sock, "settimeout"):
        try:
            current = sock.gettimeout()
            if current is None or current > idle_timeout:
                sock.settimeout(idle_timeout)
        except OSError:
            pass


class CompletionLimit(RuntimeError):
    def __init__(self, kind, limit):
        super().__init__("completion size limit")
        self.kind, self.limit = kind, limit


def _short_answer_state(content):
    if '"short_answer"' not in content:
        return "", False
    value = content.lstrip()
    if value.startswith("```json"):
        value = value[7:].lstrip()
    elif value.startswith("```"):
        value = value[3:].lstrip()
    try:
        partial = from_json(value, allow_partial="trailing-strings")
    except ValueError:
        return "", False
    if not isinstance(partial, dict):
        return "", False
    brief = partial.get("brief")
    if not isinstance(brief, dict):
        return "", False
    answer = brief.get("short_answer")
    if not isinstance(answer, str):
        return "", False
    brief_keys = list(brief.keys())
    top_keys = list(partial.keys())
    closed = (brief_keys[-1] != "short_answer") or (top_keys[-1] != "brief")
    return answer, closed


def short_answer_preview(content):
    return _short_answer_state(content)[0]


def read_completion(response, check, progress=None, *, timeout_seconds=None):
    headers = getattr(response, "headers", {})
    streaming = "text/event-stream" in str(headers.get("Content-Type", "")).lower()
    if not streaming:
        if progress:
            progress("model_response", {"mode": "buffered", "last_response_at": time.time()})
        chunks = []
        for chunk in response.iter_content(32768):
            check(len(chunk))
            chunks.append(chunk)
        return json.loads(b"".join(chunks))

    if timeout_seconds is not None:
        idle_timeout = min(max(float(STREAM_IDLE_TIMEOUT), float(timeout_seconds)), 90.0)
    else:
        idle_timeout = float(STREAM_IDLE_TIMEOUT)
    _set_raw_socket_idle_timeout(response, idle_timeout)

    content_parts, content_chars = [], 0
    reasoning_chars, finish_reason, usage = 0, None, {}
    decoded_bytes = 0
    last_emit, last_phase, last_draft_len = 0.0, "", 0
    last_parsed_len, last_parsed_at = 0, 0.0
    last_draft = ""
    locked_draft = None
    sa_tail = ""
    sa_found = False
    sa_seen_colon = False
    sa_seen_quote = False
    sa_ready = False
    data = []

    def emit(force=False):
        nonlocal content_parts, last_emit, last_phase, last_draft_len
        nonlocal last_parsed_len, last_parsed_at, last_draft, locked_draft
        if not progress:
            return
        now = time.monotonic()
        phase = "answering" if content_chars else "thinking" if reasoning_chars else "waiting"
        if locked_draft is not None:
            if not (force or phase != last_phase or now - last_emit >= .15):
                return
            draft = locked_draft
            draft_grew = len(draft) - last_draft_len >= 8
        elif not sa_ready:
            if not (force or phase != last_phase or now - last_emit >= .15):
                return
            draft = last_draft
            draft_grew = False
        else:
            should_parse = (
                content_chars > last_parsed_len
                and (
                    force
                    or last_parsed_at == 0.0
                    or now - last_parsed_at >= SHORT_ANSWER_PARSE_INTERVAL
                )
            )
            if should_parse:
                joined = "".join(content_parts)
                content_parts = [joined]
                last_parsed_len = content_chars
                last_parsed_at = now
                draft, closed = _short_answer_state(joined)
                last_draft = draft
                if closed:
                    locked_draft = draft
            else:
                if not (force or phase != last_phase or now - last_emit >= .15):
                    return
                draft = last_draft
            draft_grew = len(draft) - last_draft_len >= 8
        if force or phase != last_phase or draft_grew or now - last_emit >= .15:
            progress("model_delta", {"mode": "stream", "phase": phase, "answer_chars": content_chars,
                "reasoning_chars": reasoning_chars, "draft": draft,
                "last_response_at": time.time()})
            last_emit, last_phase, last_draft_len = now, phase, len(draft)

    def consume():
        nonlocal content_chars, reasoning_chars, finish_reason, usage, decoded_bytes
        nonlocal sa_tail, sa_found, sa_seen_colon, sa_seen_quote, sa_ready
        if not data:
            emit()
            return False
        raw = b"\n".join(data)
        data.clear()
        if len(raw) > DECODED_LIMIT:
            raise CompletionLimit("event", DECODED_LIMIT)
        if raw.strip() == b"[DONE]":
            return True
        value = json.loads(raw)
        if not isinstance(value, dict) or value.get("error"):
            raise ValueError("model response contract rejected")
        if isinstance(value.get("usage"), dict):
            usage = value["usage"]
        for choice in value.get("choices", []):
            if choice.get("index", 0) != 0:
                continue
            delta = choice.get("delta") or {}
            text = delta.get("content")
            if isinstance(text, str):
                if text:
                    content_parts.append(text)
                    content_chars += len(text)
                    decoded_bytes += len(text.encode("utf-8"))
                    if progress and not sa_ready:
                        window = sa_tail + text
                        if not sa_found:
                            idx = window.find('"short_answer"')
                            if idx >= 0:
                                sa_found = True
                                scan = window[idx + 14:]
                            else:
                                scan = ""
                        else:
                            scan = text
                        if sa_found and scan:
                            for ch in scan:
                                if not sa_seen_colon:
                                    if ch == ":":
                                        sa_seen_colon = True
                                elif not sa_seen_quote:
                                    if ch == '"':
                                        sa_seen_quote = True
                                else:
                                    sa_ready = True
                                    break
                        sa_tail = window[-16:]
            # Count activity, never persist or send the model's private reasoning.
            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(reasoning, str):
                reasoning_chars += len(reasoning)
                decoded_bytes += len(reasoning.encode("utf-8"))
            if decoded_bytes > DECODED_LIMIT:
                raise CompletionLimit("decoded", DECODED_LIMIT)
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
        emit()
        return False

    if progress:
        progress("model_response", {"mode": "stream", "last_response_at": time.time()})
    def _raw_chunks():
        raw = getattr(response, "raw", None)
        if raw is not None and hasattr(raw, "read1") and not getattr(raw, "chunked", False):
            import urllib3.exceptions
            while True:
                try:
                    chunk = raw.read1(4096, decode_content=True)
                except TypeError:
                    chunk = raw.read1(4096)
                except urllib3.exceptions.ReadTimeoutError as exc:
                    raise requests.exceptions.ReadTimeout(exc) from None
                except urllib3.exceptions.SSLError as exc:
                    raise requests.exceptions.SSLError(exc) from None
                except urllib3.exceptions.HTTPError as exc:
                    raise requests.exceptions.ChunkedEncodingError(exc) from None
                if not chunk:
                    break
                yield chunk
            return
        yield from response.iter_content(chunk_size=None)

    def lines():
        pending = bytearray()
        skip_leading_lf = False
        # Unbuffered read1 / chunked streaming yields incoming SSE bytes immediately
        # without 1-byte Python loop overhead or waiting to fill a large read buffer.
        # Support LF, CRLF, and lone CR line terminators per WHATWG SSE §9.2.6.
        for chunk in _raw_chunks():
            if not chunk:
                continue
            check(len(chunk))
            if skip_leading_lf:
                skip_leading_lf = False
                if chunk.startswith(b"\n"):
                    chunk = chunk[1:]
                    if not chunk:
                        continue
            pending.extend(chunk)
            pos = 0
            plen = len(pending)
            nl = pending.find(b"\n", 0)
            cr = pending.find(b"\r", 0)
            while pos < plen:
                if 0 <= nl < pos:
                    nl = pending.find(b"\n", pos)
                if 0 <= cr < pos:
                    cr = pending.find(b"\r", pos)
                if nl < 0 and cr < 0:
                    break
                if cr >= 0 and (nl < 0 or cr < nl):
                    end = cr
                    if end - pos > DECODED_LIMIT:
                        raise CompletionLimit("event", DECODED_LIMIT)
                    yield bytes(pending[pos:end])
                    if end + 1 < plen:
                        pos = end + 2 if pending[end + 1] == 10 else end + 1
                    else:
                        pos = end + 1
                        skip_leading_lf = True
                else:
                    end = nl
                    if end - pos > DECODED_LIMIT:
                        raise CompletionLimit("event", DECODED_LIMIT)
                    yield bytes(pending[pos:end]).rstrip(b"\r")
                    pos = end + 1
            if pos:
                del pending[:pos]
            if len(pending) > DECODED_LIMIT:
                raise CompletionLimit("event", DECODED_LIMIT)
        if pending:
            yield bytes(pending).rstrip(b"\r")

    for line in lines():
        if not line:
            if consume():
                break
        elif line.startswith(b"data:"):
            data.append(line[5:].lstrip(b" "))
        elif line.startswith(b":"):
            emit()
    if data:
        consume()
    emit(force=True)
    if not finish_reason:
        raise requests.exceptions.ChunkedEncodingError("incomplete completion stream")
    content = "".join(content_parts)
    return {"choices": [{"message": {"content": content}, "finish_reason": finish_reason}], "usage": usage}
