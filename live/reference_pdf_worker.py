"""Bounded, private subprocess for offline reference PDF text extraction."""
import ctypes
import json
import os
from dataclasses import asdict
from pathlib import Path
import resource
import selectors
import subprocess
import sys
import threading
import time

from live.store import LiveError

WORKER_ARG = "--vera-pdf-worker-v1"
MAX_PDF_PAGES = 500
MAX_PDF_PAGE_CHARS = 100_000
MAX_PDF_CHARS = 2_000_000
MAX_PDF_CHUNKS = 5000
MAX_PDF_REPLY_BYTES = 12 * 1024 * 1024  # Bounded even before JSON decoding.
PDF_MEMORY_BYTES = 384 * 1024 * 1024
PDF_CPU_SECONDS = 18
PDF_WALL_SECONDS = 25
_DECODED_STREAM_LIMIT = 32 * 1024 * 1024
_PDF_SLOT = threading.BoundedSemaphore(1)

_LIMIT_MESSAGE = "PDF 解析超出安全限制，请拆分后重新添加。"
_UNAVAILABLE_MESSAGE = "本机 PDF 解析暂不可用，请重试或导出为纯文本。"


def _worker_command():
    if getattr(sys, "frozen", False):
        executable = str(Path(sys.executable).resolve())
        return [executable, WORKER_ARG], str(Path(executable).parent), {"PYINSTALLER_RESET_ENVIRONMENT": "1"}
    root = str(Path(__file__).resolve().parents[1])
    bootstrap = ("import runpy,sys; sys.path.insert(0,sys.argv[1]); "
                 "runpy.run_module('live.reference_pdf_worker',run_name='__main__')")
    return [sys.executable, "-I", "-B", "-c", bootstrap, root], root, {}


def _rss_monitor():
    if sys.platform == "darwin":
        # SDK sys/resource.h rusage_info_v0: UUID (2 words), followed by
        # ten uint64_t counters including resident size as the seventh.
        api = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        query = api.proc_pid_rusage
        query.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
        query.restype = ctypes.c_int

        def resident(pid):
            counters = (ctypes.c_uint64 * 12)()
            if query(pid, 0, ctypes.byref(counters)) != 0:
                raise OSError(ctypes.get_errno(), "PDF worker memory unavailable")
            return counters[8]

        return resident
    if sys.platform.startswith("linux"):
        return None  # Enforced by RLIMIT_AS in the worker before importing pypdf.
    raise OSError("PDF worker resource controls unavailable")


def _exchange(process, raw, deadline, resident):
    # One selector drives both fds so input and output cannot deadlock.
    # Do not spill the input or extracted text to a temporary file.
    source, sink = process.stdin, process.stdout
    assert source is not None and sink is not None
    os.set_blocking(source.fileno(), False)
    os.set_blocking(sink.fileno(), False)
    payload, output = memoryview(raw), bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(source, selectors.EVENT_WRITE)
        selector.register(sink, selectors.EVENT_READ)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            if resident is not None and process.poll() is None:
                try:
                    size = resident(process.pid)
                except OSError:
                    if process.poll() is None:
                        raise
                else:
                    if size > PDF_MEMORY_BYTES:
                        raise TimeoutError
            for key, _ in selector.select(min(0.05, remaining)):
                stream = key.fileobj
                if stream is source:
                    try:
                        sent = os.write(source.fileno(), payload[:65536])
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        sent = len(payload)
                    payload = payload[sent:]
                    if not payload:
                        selector.unregister(source)
                        source.close()
                else:
                    try:
                        data = os.read(sink.fileno(), min(65536, MAX_PDF_REPLY_BYTES + 1 - len(output)))
                    except BlockingIOError:
                        continue
                    if not data:
                        selector.unregister(sink)
                        sink.close()
                    else:
                        output.extend(data)
                        if len(output) > MAX_PDF_REPLY_BYTES:
                            raise TimeoutError
    result = process.wait(timeout=max(0, deadline - time.monotonic()))
    if result != 0:
        # Child CPU/memory limit, interruption, or boot/runtime failure.
        raise LiveError(_LIMIT_MESSAGE if result < 0 or result == 2 else _UNAVAILABLE_MESSAGE,
                        413 if result < 0 or result == 2 else 503)
    return json.loads(output)


def parse_pdf_isolated(raw):
    from live.reference_parser import MAX_FILE_BYTES, ParsedChunk, ParsedDocument

    if not raw.startswith(b"%PDF-"):
        return ParsedDocument("pdf", 0, [], status="failed", warning="文件不是有效的 PDF")
    if len(raw) > MAX_FILE_BYTES:
        raise LiveError("单个文档不能超过 25 MB", 413)
    if not _PDF_SLOT.acquire(blocking=False):
        raise LiveError("正在解析另一份 PDF，请稍后重试。", 429)
    process = None
    try:
        resident = _rss_monitor()
        command, cwd, env = _worker_command()
        deadline = time.monotonic() + PDF_WALL_SECONDS
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, cwd=cwd, env=env, close_fds=True)
        result = _exchange(process, raw, deadline, resident)
        if result == {"limit": True}:
            raise LiveError(_LIMIT_MESSAGE, 413)
        rows = result["chunks"]
        if result["doc_kind"] != "pdf" or not isinstance(rows, list) or len(rows) > MAX_PDF_CHUNKS:
            raise ValueError("invalid PDF worker result")
        return ParsedDocument(**{**result, "chunks": [ParsedChunk(**row) for row in rows]})
    except (TimeoutError, subprocess.TimeoutExpired):
        raise LiveError(_LIMIT_MESSAGE, 413) from None
    except (OSError, ValueError, KeyError, TypeError):
        raise LiveError(_UNAVAILABLE_MESSAGE, 503) from None
    finally:
        if process is not None:
            if process.poll() is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                process.wait()
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    stream.close()
        _PDF_SLOT.release()


def worker_main():
    # An exact fixed subprocess mode with raw stdin; no app config, meeting DB,
    # path from a client, provider key, or network service is used here.
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (PDF_CPU_SECONDS, PDF_CPU_SECONDS))
        if sys.platform.startswith("linux"):
            resource.setrlimit(resource.RLIMIT_AS, (PDF_MEMORY_BYTES, PDF_MEMORY_BYTES))
        elif sys.platform != "darwin":
            return 3
    except (OSError, ValueError):
        return 3
    try:
        from pypdf import apply_configuration, get_configuration
        from pypdf.errors import LimitReachedError

        from live.reference_parser import MAX_FILE_BYTES, parse_pdf

        configuration = get_configuration()
        # Fail closed if the installed pypdf lacks the supported controls.
        # Preserve any stronger upstream default. Never launch a decoder binary.
        framework_limits = {
            "maximum_declared_stream_length": _DECODED_STREAM_LIMIT,
            "array_based_stream_maximum_output_length": _DECODED_STREAM_LIMIT,
            "jbig2_maximum_output_length": _DECODED_STREAM_LIMIT,
            "lzw_maximum_output_length": _DECODED_STREAM_LIMIT,
            "run_length_maximum_output_length": _DECODED_STREAM_LIMIT,
            "zlib_maximum_output_length": _DECODED_STREAM_LIMIT,
            "brotli_maximum_output_length": _DECODED_STREAM_LIMIT,
            "image_maximum_buffer_size": _DECODED_STREAM_LIMIT,
            "stream_decoding_work_maximum_length": 2 * _DECODED_STREAM_LIMIT,
            "page_tree_maximum_entries": 2000,
            "page_tree_maximum_page_entries": 100_000,
        }
        framework_limits = {key: min(value, getattr(configuration, key))
                            for key, value in framework_limits.items()}
        raw = sys.stdin.buffer.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            return 2
        try:
            with apply_configuration(jbig2dec_binary=None, **framework_limits):
                reply = asdict(parse_pdf(raw))
        except LimitReachedError:
            return 2
        except LiveError as exc:
            if exc.status != 413:
                return 3
            reply = {"limit": True}
        wire = json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(wire) > MAX_PDF_REPLY_BYTES:
            return 2
        sys.stdout.buffer.write(wire)
        return 0
    except MemoryError:
        return 2
    except (AttributeError, ImportError, TypeError):
        return 3


if __name__ == "__main__":
    raise SystemExit(worker_main())
