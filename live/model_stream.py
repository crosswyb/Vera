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


class CompletionLimit(RuntimeError):
    def __init__(self, kind, limit):
        super().__init__("completion size limit")
        self.kind, self.limit = kind, limit


def _short_answer_state(content):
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


def read_completion(response, check, progress=None):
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

    content, reasoning_chars, finish_reason, usage = "", 0, None, {}
    decoded_bytes = 0
    last_emit, last_phase, last_draft_len = 0.0, "", 0
    last_parsed_len = 0
    locked_draft = None
    data = []

    def emit(force=False):
        nonlocal last_emit, last_phase, last_draft_len, last_parsed_len, locked_draft
        now = time.monotonic()
        phase = "answering" if content else "thinking" if reasoning_chars else "waiting"
        if progress:
            if locked_draft is not None:
                if not (force or phase != last_phase or now - last_emit >= .15):
                    return
                draft = locked_draft
                draft_grew = len(draft) - last_draft_len >= 8
            else:
                if (not force and phase == last_phase and now - last_emit < .15
                        and len(content) - last_parsed_len < 8):
                    return
                if content:
                    last_parsed_len = len(content)
                    draft, closed = _short_answer_state(content)
                    if closed:
                        locked_draft = draft
                else:
                    draft = ""
                draft_grew = len(draft) - last_draft_len >= 8
            if force or phase != last_phase or draft_grew or now - last_emit >= .15:
                progress("model_delta", {"mode": "stream", "phase": phase, "answer_chars": len(content),
                    "reasoning_chars": reasoning_chars, "draft": draft,
                    "last_response_at": time.time()})
                last_emit, last_phase, last_draft_len = now, phase, len(draft)

    def consume():
        nonlocal content, reasoning_chars, finish_reason, usage, decoded_bytes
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
                content += text
                decoded_bytes += len(text.encode("utf-8"))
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
        # Unbuffered read1 / chunked streaming yields incoming SSE bytes immediately
        # without 1-byte Python loop overhead or waiting to fill a large read buffer.
        for chunk in _raw_chunks():
            if not chunk:
                continue
            check(len(chunk))
            pending.extend(chunk)
            while b"\n" in pending:
                end = pending.index(b"\n")
                if end > DECODED_LIMIT:
                    raise CompletionLimit("event", DECODED_LIMIT)
                yield bytes(pending[:end]).rstrip(b"\r")
                del pending[:end + 1]
            if len(pending) > DECODED_LIMIT:
                raise CompletionLimit("event", DECODED_LIMIT)
        if pending:
            yield bytes(pending)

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
    return {"choices": [{"message": {"content": content}, "finish_reason": finish_reason}], "usage": usage}
