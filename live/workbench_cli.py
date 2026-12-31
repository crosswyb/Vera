"""One local entry point; synthetic demos work without cloud configuration."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
import json
import os
import re
import resource
import secrets
import select
import selectors
import shutil
import signal
import socket
import socketserver
import sqlite3
import stat
import sys
import threading
import time
from pathlib import Path

from dotenv import load_dotenv
from filelock import FileLock, Timeout, __version__ as filelock_version
from werkzeug.exceptions import InternalServerError
from werkzeug.serving import BaseWSGIServer, ThreadedWSGIServer, WSGIRequestHandler

from live.local_files import (
    StateDirectoryError,
    private_write,
    require_private_state_directory,
    validate_finished_memory_ask_env,
)
from live.store import GHOST_REFERENCE_TABLES, SCHEMA_USER_VERSION, LiveStore


ROOT = Path(__file__).resolve().parents[1]


class _BoundedRequestStream:
    """Content-Length-bounded wsgi.input stream enabling safe HTTP/1.1 keep-alive."""

    def __init__(self, stream, length: int):
        self._stream = stream
        self.remaining = length

    def read(self, size: int | None = -1) -> bytes:
        if self.remaining <= 0:
            return b""
        if size is None or size < 0 or size > self.remaining:
            size = self.remaining
        data = self._stream.read(size)
        self.remaining = max(0, self.remaining - len(data))
        return data

    def readline(self, size: int | None = -1) -> bytes:
        if self.remaining <= 0:
            return b""
        if size is None or size < 0 or size > self.remaining:
            size = self.remaining
        data = self._stream.readline(size)
        self.remaining = max(0, self.remaining - len(data))
        return data

    def readlines(self, hint: int | None = -1) -> list[bytes]:
        lines: list[bytes] = []
        total = 0
        while self.remaining > 0:
            line = self.readline()
            if not line:
                break
            lines.append(line)
            total += len(line)
            if hint is not None and hint > 0 and total >= hint:
                break
        return lines

    def __iter__(self):
        return self

    def __next__(self) -> bytes:
        line = self.readline()
        if not line:
            raise StopIteration
        return line


class _LoopbackWSGIRequestHandler(WSGIRequestHandler):
    """HTTP/1.1 keep-alive + TCP_NODELAY WSGI handler for loopback traffic."""

    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    keep_alive_timeout = 15.0
    request_timeout = 30.0
    keep_alive_max_requests = 1000
    _drain_timeout = 0.01
    _drain_max_bytes = 65536

    def _effective_keep_alive_timeout(self) -> float:
        override = getattr(self.server, "keep_alive_timeout", None)
        return self.keep_alive_timeout if override is None else float(override)

    def _effective_request_timeout(self) -> float:
        override = getattr(self.server, "request_timeout", None)
        return self.request_timeout if override is None else float(override)

    def handle_expect_100(self) -> bool:
        # Defer 100-continue until Content-Length framing is validated in run_wsgi().
        return True

    def handle(self) -> None:
        self.close_connection = True
        self._requests_handled = 0
        try:
            self._handle_one_loopback_request()
            while not self.close_connection:
                if (
                    self.server._closing
                    or self._requests_handled >= self.keep_alive_max_requests
                ):
                    break
                self._handle_one_loopback_request()
        except (ConnectionError, TimeoutError, socket.timeout) as exc:
            self.connection_dropped(exc)
        except OSError:
            if not self.server._closing:
                raise

    def _handle_one_loopback_request(self) -> None:
        with self.server._state_lock:
            if self.server._closing:
                self.close_connection = True
                return
            self.server._idle_sockets.add(self.connection)
        try:
            self.connection.settimeout(self._effective_keep_alive_timeout())
            self.raw_requestline = self.rfile.readline(65537)
        except (TimeoutError, socket.timeout, ConnectionError, OSError):
            self.close_connection = True
            return
        finally:
            with self.server._state_lock:
                self.server._idle_sockets.discard(self.connection)
            try:
                self.connection.settimeout(self._effective_request_timeout())
            except OSError:
                pass

        if self.server._closing:
            self.close_connection = True
            return
        if len(self.raw_requestline) > 65536:
            self.requestline = ""
            self.request_version = ""
            self.command = ""
            self.close_connection = True
            self.send_error(HTTPStatus.REQUEST_URI_TOO_LONG)
            return
        if not self.raw_requestline:
            self.close_connection = True
            return
        if not self.parse_request():
            self.close_connection = True
            return
        if self.server._closing:
            self.close_connection = True
            return
        self._requests_handled += 1
        self.run_wsgi()
        self.wfile.flush()

    def _bounded_body_stream(self) -> _BoundedRequestStream | None:
        cl_values = self.headers.get_all("Content-Length") or []
        if cl_values:
            if len(cl_values) != 1:
                raise ValueError("multiple Content-Length headers")
            raw_len = cl_values[0].strip()
            if not (raw_len.isascii() and raw_len.isdigit()):
                raise ValueError(f"invalid Content-Length: {raw_len!r}")
            length = int(raw_len)
        else:
            length = 0
        if self.headers.get("Transfer-Encoding"):
            return None
        return _BoundedRequestStream(self.rfile, length)

    def _drain_unread_before_close(self, *, max_bytes: int | None = None) -> None:
        if self.server._closing:
            return
        budget = self._drain_max_bytes if max_bytes is None else min(self._drain_max_bytes, max_bytes)
        if budget <= 0:
            return
        sock = self.connection
        try:
            self.wfile.flush()
        except OSError:
            return
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        try:
            prev_timeout = sock.gettimeout()
        except OSError:
            return
        selector = selectors.DefaultSelector()
        try:
            sock.settimeout(0.0)
            selector.register(sock, selectors.EVENT_READ)
            total = 0
            idle_timeout = self._drain_timeout
            deadline = time.monotonic() + (idle_timeout * 5.0)
            while total < budget and not self.server._closing:
                remaining_wall = deadline - time.monotonic()
                if remaining_wall <= 0:
                    break
                if not selector.select(timeout=min(idle_timeout, remaining_wall)):
                    break
                while total < budget and not self.server._closing:
                    try:
                        chunk = sock.recv(min(8192, budget - total))
                    except BlockingIOError:
                        break
                    except OSError:
                        return
                    if not chunk:
                        return
                    total += len(chunk)
        except (OSError, ValueError):
            pass
        finally:
            selector.close()
            try:
                sock.settimeout(prev_timeout)
            except OSError:
                pass

    def run_wsgi(self) -> None:
        try:
            bounded = self._bounded_body_stream()
        except ValueError:
            self.close_connection = True
            self.send_error(HTTPStatus.BAD_REQUEST, "Invalid Content-Length")
            self.wfile.flush()
            self._drain_unread_before_close()
            return

        if (
            self.headers.get("Expect", "").lower().strip(" \t") == "100-continue"
            and self.request_version >= "HTTP/1.1"
        ):
            self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            self.wfile.flush()

        self.environ = environ = self.make_environ()
        if bounded is not None:
            # Werkzeug must enforce the declared length. Marking a fixed-size
            # upload as input_terminated would let an early EOF count as success.
            environ["wsgi.input"] = bounded

        status_set: str | None = None
        headers_set: list[tuple[str, str]] | None = None
        status_sent: str | None = None
        headers_sent: list[tuple[str, str]] | None = None
        chunk_response = False
        dropped = False

        def write(data: bytes) -> None:
            nonlocal status_sent, headers_sent, chunk_response
            assert status_set is not None, "write() before start_response"
            assert headers_set is not None, "write() before start_response"
            if status_sent is None:
                self.server._begin_reply(self.connection)
                status_sent = status_set
                headers_sent = headers_set
                try:
                    code_str, msg = status_sent.split(None, 1)
                except ValueError:
                    code_str, msg = status_sent, ""
                code = int(code_str)
                self.send_response(code, msg)
                header_keys: set[str] = set()
                app_requested_close = False
                for key, value in headers_sent:
                    self.send_header(key, value)
                    low = key.lower()
                    header_keys.add(low)
                    if low == "connection" and "close" in value.lower():
                        app_requested_close = True

                bodyless = (
                    environ["REQUEST_METHOD"] == "HEAD"
                    or (100 <= code < 200)
                    or code in {204, 304}
                )
                if not ("content-length" in header_keys or bodyless) and self.protocol_version >= "HTTP/1.1":
                    chunk_response = True
                    self.send_header("Transfer-Encoding", "chunked")

                keep_alive = (
                    not self.close_connection
                    and not app_requested_close
                    and not chunk_response
                    and bounded is not None
                    and bounded.remaining == 0
                    and not self.server._closing
                    and self._requests_handled < self.keep_alive_max_requests
                    and self.server._can_keep_alive()
                )
                if keep_alive:
                    if "connection" not in header_keys:
                        self.send_header("Connection", "keep-alive")
                    if "keep-alive" not in header_keys:
                        remaining_reqs = max(1, self.keep_alive_max_requests - self._requests_handled)
                        self.send_header(
                            "Keep-Alive",
                            f"timeout={int(self._effective_keep_alive_timeout())}, max={remaining_reqs}",
                        )
                else:
                    self.close_connection = True
                    if "connection" not in header_keys:
                        self.send_header("Connection", "close")
                self.end_headers()

            assert isinstance(data, bytes), "applications must write bytes"
            if data:
                if chunk_response:
                    self.wfile.write(hex(len(data))[2:].encode())
                    self.wfile.write(b"\r\n")
                self.wfile.write(data)
                if chunk_response:
                    self.wfile.write(b"\r\n")
            self.wfile.flush()

        def start_response(status, headers, exc_info=None):
            nonlocal status_set, headers_set
            if exc_info:
                try:
                    if headers_sent:
                        raise exc_info[1].with_traceback(exc_info[2])
                finally:
                    exc_info = None
            elif headers_set:
                raise AssertionError("Headers already set")
            status_set = status
            headers_set = headers
            return write

        def execute(app) -> None:
            application_iter = app(environ, start_response)
            try:
                for data in application_iter:
                    write(data)
                if not headers_sent:
                    write(b"")
                if chunk_response:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
            finally:
                if bounded is None or bounded.remaining != 0:
                    self.close_connection = True
                if hasattr(application_iter, "close"):
                    application_iter.close()

        try:
            execute(self.server.app)
        except (ConnectionError, TimeoutError, socket.timeout) as exc:
            dropped = True
            self.close_connection = True
            self.connection_dropped(exc, environ)
        except Exception as exc:
            self.close_connection = True
            if self.server._closing and isinstance(exc, OSError):
                dropped = True
                return
            if self.server.passthrough_errors:
                raise
            try:
                if status_sent is None:
                    status_set = None
                    headers_set = None
                execute(InternalServerError())
            except Exception:
                pass
            from werkzeug.debug.tbtools import DebugTraceback

            msg = DebugTraceback(exc).render_traceback_text()
            self.server.log("error", f"Error on request:\n{msg}")
        finally:
            if status_sent is not None:
                self.server._end_reply(self.connection)
            if (
                self.close_connection
                and not dropped
                and (bounded is None or bounded.remaining > 0)
                and not self.server._closing
            ):
                self._drain_unread_before_close(
                    max_bytes=None if bounded is None else bounded.remaining
                )


class LoopbackWSGIServer(ThreadedWSGIServer):
    """Loopback-only WSGI server with HTTP/1.1 keep-alive, TCP_NODELAY, and bounded thread pool."""

    max_workers = 32
    shutdown_reply_timeout = 0.25
    desktop_parent_pid: int | None = None

    def verify_request(self, request, client_address):
        if self.desktop_parent_pid is not None and os.getppid() != self.desktop_parent_pid:
            return False
        return super().verify_request(request, client_address)

    def service_actions(self):
        super().service_actions()
        # The onedir backend is a direct child. A dead host reparents us
        # even if its numeric PID is reused. Never signal a process by PID.
        if self.desktop_parent_pid is not None and os.getppid() != self.desktop_parent_pid:
            # Same unwinding path as SIGTERM. shutdown() here would deadlock
            # waiting for the very serve_forever loop executing this hook.
            raise KeyboardInterrupt

    def __init__(self, host, port, app, handler=None, *, request_timeout=None, keep_alive_timeout=None, **kwargs):
        self._closing = False
        self._state_lock = threading.Condition(threading.Lock())
        self._keep_alive_limit = max(1, self.max_workers // 2)
        self._idle_sockets: set[socket.socket] = set()
        self._active_sockets: set[socket.socket] = set()
        self._replying_sockets: set[socket.socket] = set()
        self.request_timeout = None if request_timeout is None else float(request_timeout)
        self.keep_alive_timeout = None if keep_alive_timeout is None else float(keep_alive_timeout)
        self._pool = ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix="vera-loopback-http",
        )
        super().__init__(host, port, app, handler=handler or _LoopbackWSGIRequestHandler, **kwargs)

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port

    def _can_keep_alive(self) -> bool:
        with self._state_lock:
            return not self._closing and self._active_workers <= self._keep_alive_limit

    @property
    def _active_workers(self) -> int:
        return len(self._active_sockets)

    def _begin_reply(self, sock):
        with self._state_lock:
            if self._closing:
                # A save already in progress may only now be ready to reply.
                sock.settimeout(min(sock.gettimeout() or self.shutdown_reply_timeout, self.shutdown_reply_timeout))
            else:
                self._replying_sockets.add(sock)

    def _end_reply(self, sock):
        with self._state_lock:
            self._replying_sockets.discard(sock)
            if self._closing:
                self._state_lock.notify_all()

    def _stop_reading_requests(self) -> None:
        # A worker can be waiting for a request line, headers, or the body.
        # Leave the write side open so completed requests can still reply.
        with self._state_lock:
            self._closing = True
            sockets = [(sock, sock in self._idle_sockets) for sock in self._active_sockets]
        for sock, idle in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR if idle else socket.SHUT_RD)
            except OSError:
                pass

    def process_request(self, request, client_address):
        with self._state_lock:
            closing = self._closing
            if not closing:
                self._active_sockets.add(request)
        if closing:
            self.shutdown_request(request)
            return
        try:
            self._pool.submit(self.process_request_thread, request, client_address)
        except RuntimeError:
            with self._state_lock:
                self._active_sockets.discard(request)
            self.shutdown_request(request)

    def process_request_thread(self, request, client_address):
        try:
            if self._closing:
                return
            self.finish_request(request, client_address)
        except Exception:
            if not self._closing:
                self.handle_error(request, client_address)
        finally:
            with self._state_lock:
                self._idle_sockets.discard(request)
                self._active_sockets.discard(request)
            self.shutdown_request(request)

    def shutdown(self):
        self._stop_reading_requests()
        super().shutdown()

    def server_close(self):
        self._stop_reading_requests()
        BaseWSGIServer.server_close(self)
        # A client that stopped reading can leave sendall blocked for the
        # normal request timeout. Bound only replies, never application work.
        with self._state_lock:
            self._state_lock.wait_for(lambda: not self._replying_sockets, self.shutdown_reply_timeout)
            blocked = tuple(self._replying_sockets)
        for sock in blocked:
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass
        self._pool.shutdown(wait=True)


def make_loopback_server(port, app, **kwargs):
    return LoopbackWSGIServer("127.0.0.1", port, app, **kwargs)


def _resolve_env_path(names, default):
    for name in names:
        raw = (os.getenv(name) or "").strip()
        if raw:
            return Path(raw).expanduser()
    return default


def _ended_prunable_event_rowids(db):
    has_records = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone()
    has_events = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone()
    if not has_records or not has_events:
        return [], 0
    ended_mids = [
        r[0] for r in db.execute(
            "SELECT id FROM records WHERE kind='wb_meeting' AND json_extract(data,'$.state')='ended'"
        )
    ]
    rowids = []
    total_bytes = 0
    for mid in ended_mids:
        for rid, length in db.execute(
            """SELECT rowid, LENGTH(data) FROM events
               WHERE meeting=?
                 AND json_extract(data, '$.type') IN ('audio.level', 'coordinator.processed', 'transcript.retracted')
                 AND json_extract(data, '$.type')='audio.level'""",
            (mid,),
        ):
            rowids.append(rid)
            total_bytes += int(length or 0)
        cutoff = db.execute(
            """SELECT seq FROM events
               WHERE meeting=? AND json_extract(data,'$.type') NOT IN ('transcript.interim','audio.level')
               ORDER BY seq DESC LIMIT 1 OFFSET 39""",
            (mid,),
        ).fetchone()
        if cutoff is not None:
            for rid, length in db.execute(
                """SELECT rowid, LENGTH(data) FROM events
                   WHERE meeting=? AND seq<?
                     AND json_extract(data, '$.type') IN ('audio.level', 'coordinator.processed', 'transcript.retracted')
                     AND json_extract(data, '$.type') IN ('coordinator.processed', 'transcript.retracted')
                     AND json_extract(data, '$.type') NOT IN ('transcript.interim', 'audio.level')""",
                (mid, cutoff[0]),
            ):
                rowids.append(rid)
                total_bytes += int(length or 0)
    return rowids, total_bytes


def check_provider(config=None):
    """Explicit read-only transport check: no completion, search or transcript."""
    import requests
    from live.provider_settings import from_environment
    config = config or from_environment().model
    endpoint, key = config.base_url, config.api_key
    if not config.configured:
        return {"state": "not_configured"}
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.get(endpoint + "/models", headers={"Authorization": "Bearer " + key} if key else {},
                             timeout=(5, 10), stream=True, allow_redirects=False) as response:
                return {"state": "connected" if response.status_code == 200 else "http_error", "http_status": response.status_code}
    except requests.RequestException as exc:
        import traceback
        causes, current = [], exc
        for _ in range(5):
            if current is None:
                break
            causes.append({"kind": type(current).__name__, "frames": [{"file": Path(frame.filename).name, "function": frame.name, "line": frame.lineno} for frame in traceback.extract_tb(current.__traceback__)]})
            current = current.__cause__ or current.__context__
        # A models GET carries no private request body. Remove the credential
        # defensively and keep diagnostics local; never return response content.
        return {"state": "transport_error", "error_kind": type(exc).__name__, "detail": str(exc).replace(key, "[redacted]")[:500], "causes": causes}


def maintain_local_material_index(database, *, dry_run=False):
    """Take the runtime lock before the explicit, offline CLI maintenance."""
    from live.reference_index_maintenance import maintain_locked

    database = Path(database)
    if not database.is_file():
        raise SystemExit("找不到工作区数据库。")
    require_private_state_directory(database.parent)
    lock = FileLock(str(database) + ".workbench-runtime.lock", timeout=0)
    try:
        with lock:
            return maintain_locked(database, dry_run=dry_run)
    except Timeout:
        raise SystemExit("Vera 正在运行，请退出应用后再清理资料索引。") from None


def attachment_index_maintenance_enabled(state_dir, *, desktop, synthetic_network):
    # Ask the OS account, not the overridable HOME of an isolated App or CLI.
    # Nonstandard workspaces remain manual, including the disconnected QA app.
    import sys

    if (sys.platform != "darwin" or not desktop or synthetic_network
            or any(os.environ.get(key) for key in ("VERA_WORKBENCH_STATE_DIR", "ZSJH_WORKBENCH_STATE_DIR"))):
        return False
    try:
        import pwd
        import stat

        account_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        normal_state = account_home / "Library/Application Support/ZSJH/Workbench"
        if Path(state_dir) != normal_state or normal_state.resolve() != normal_state:
            return False
        database = normal_state / "workbench.sqlite3"
        info = database.lstat()
        return (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                and not any((normal_state / ("workbench.sqlite3" + suffix)).is_symlink()
                            for suffix in ("-wal", "-shm")))
    except (KeyError, OSError, RuntimeError):
        return False


def compact_database(database, *, dry_run=False):
    """Safely prune historical transcript.interim events and reclaim SQLite space offline."""
    database = Path(database)
    if not database.exists():
        raise SystemExit("找不到工作区数据库。")
    require_private_state_directory(database.parent)
    lock = FileLock(str(database) + ".workbench-runtime.lock", timeout=0)
    schema_lock = FileLock(str(database) + ".schema.lock", timeout=0)
    try:
        lock.acquire()
        schema_lock.acquire()
    except Timeout as exc:
        if lock.is_locked:
            lock.release()
        raise SystemExit("Vera 正在运行，请先退出应用后再执行数据库清理。") from exc
    try:
        def total_size():
            return sum(
                p.stat().st_size
                for suffix in ("", "-wal", "-shm")
                if (p := Path(str(database) + suffix)).exists()
            )

        LiveStore.close_for_path(database)
        before_bytes = total_size()
        db = sqlite3.connect(database, timeout=10)
        try:
            db.execute("PRAGMA busy_timeout=10000")
            user_version = int(db.execute("PRAGMA user_version").fetchone()[0] or 0)
            if user_version > SCHEMA_USER_VERSION:
                raise SystemExit(
                    f"数据库版本较新（user_version={user_version} > {SCHEMA_USER_VERSION}），"
                    "请使用对应新版 Vera 执行数据库清理。"
                )
            interim_rows, interim_bytes = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(LENGTH(data)), 0) FROM events WHERE json_extract(data,'$.type')='transcript.interim'"
            ).fetchone()
            ended_rowids, ended_event_bytes = _ended_prunable_event_rowids(db)
            existing_tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            ghost_tables = [t for t in GHOST_REFERENCE_TABLES if t in existing_tables]
            cold_source_rows = db.execute(
                "SELECT COUNT(*) FROM records WHERE kind='wb_question_source_text'"
            ).fetchone()[0] if "records" in existing_tables else 0
            inline_source_questions = db.execute(
                "SELECT COUNT(*) FROM records WHERE kind='wb_question' AND instr(data, '\"sources\"') > 0 AND instr(data, '\"text\"') > 0"
            ).fetchone()[0] if "records" in existing_tables else 0
            inline_summary_meetings = db.execute(
                "SELECT COUNT(*) FROM records WHERE kind='wb_meeting' AND json_type(data, '$.summary.result') IS NOT NULL"
            ).fetchone()[0] if "records" in existing_tables else 0
            if dry_run:
                return {
                    "dry_run": True,
                    "database": str(database),
                    "interim_rows": int(interim_rows),
                    "interim_bytes": int(interim_bytes),
                    "ended_operational_event_rows": len(ended_rowids),
                    "ended_operational_event_bytes": int(ended_event_bytes),
                    "ghost_tables": ghost_tables,
                    "cold_source_rows": int(cold_source_rows),
                    "inline_source_question_candidates": int(inline_source_questions),
                    "inline_summary_meetings": int(inline_summary_meetings),
                    "before_bytes": before_bytes,
                }
            free_bytes = shutil.disk_usage(database.parent).free
            if free_bytes < before_bytes * 1.5:
                raise SystemExit("磁盘可用空间不足（需要至少 1.5 倍数据库大小），已取消清理。")
            db.execute("BEGIN IMMEDIATE")
            if user_version < SCHEMA_USER_VERSION:
                migration = LiveStore.run_storage_migration_v2(db)
            else:
                migration = {
                    "dropped_ghost_tables": [],
                    "backfilled_meta_rows": 0,
                    "migrated_cold_sources": 0,
                    "migrated_summaries": 0,
                    "skipped_current_schema": True,
                }
            if "wb_segment_fts" in {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}:
                LiveStore.sync_dirty_segment_fts(db)
                LiveStore.optimize_segment_fts(db)
            db.commit()
            deleted_interim_rows = 0
            while True:
                db.execute("BEGIN IMMEDIATE")
                cur = db.execute(
                    """DELETE FROM events WHERE rowid IN (
                           SELECT rowid FROM events WHERE json_extract(data,'$.type')='transcript.interim' LIMIT 10000
                       )"""
                )
                db.commit()
                if cur.rowcount <= 0:
                    break
                deleted_interim_rows += cur.rowcount
            deleted_ended_op_rows = 0
            for offset in range(0, len(ended_rowids), 5000):
                chunk = ended_rowids[offset:offset + 5000]
                placeholders = ",".join("?" for _ in chunk)
                db.execute("BEGIN IMMEDIATE")
                cur = db.execute(f"DELETE FROM events WHERE rowid IN ({placeholders})", chunk)
                db.commit()
                deleted_ended_op_rows += max(0, cur.rowcount)
            deleted_rows = deleted_interim_rows + deleted_ended_op_rows
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            db.execute("VACUUM")
        finally:
            db.close()
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(database) + suffix)
            if p.exists():
                p.chmod(0o600)
        after_bytes = total_size()
        return {
            "dry_run": False,
            "database": str(database),
            "deleted_rows": deleted_rows,
            "deleted_interim_rows": deleted_interim_rows,
            "deleted_ended_operational_rows": deleted_ended_op_rows,
            "migration": migration,
            "before_bytes": before_bytes,
            "after_bytes": after_bytes,
            "reclaimed_bytes": max(0, before_bytes - after_bytes),
        }
    finally:
        if schema_lock.is_locked:
            schema_lock.release()
        if lock.is_locked:
            lock.release()


def _existing_speaker_cleanup_config(args, database):
    # Narrow maintenance mode for the exact prior speaker QA workspace layout,
    # never reinterpret another installation's profile/paths as trusted roots.
    workspace = args.state_dir.parent
    match = re.fullmatch(r"vera-speaker-app-qa-([A-Za-z0-9-]{5,64})", workspace.name)
    if not match or workspace.parent != Path("/private/tmp") or args.state_dir.name != "state":
        raise StateDirectoryError("仅能清理原先隔离工作区中的发言人资料。")
    if args.output_root != workspace / "meetings":
        raise StateDirectoryError("发言人清理须使用原隔离工作区。")
    try:
        for folder in (workspace, args.state_dir, args.output_root):
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise OSError("untrusted workspace")
        marker = workspace / ".vera-speaker-qa-v1"
        with os.fdopen(os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o600 or not re.fullmatch(rb"[0-9a-f]{40}\n", stream.read(42))):
                raise OSError("untrusted marker")
        info = database.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1 or info.st_mode & 0o077:
            raise OSError("untrusted database")
    except OSError as exc:
        raise StateDirectoryError("无法核对原隔离工作区；未读取或清理发言人资料。") from exc
    suffix = match.group(1)
    return {"WORKBENCH_SPEAKER_AUTHORITY_ROOT": workspace.with_name("vera-speaker-authority-qa-" + suffix),
            "WORKBENCH_SPEAKER_BACKUP_ROOT": workspace,
            "WORKBENCH_SPEAKER_READING_ROOT": workspace.with_name("vera-speaker-reading-qa-" + suffix),
            "WORKBENCH_SPEAKER_CLEANUP_TOKEN": secrets.token_urlsafe(32),
            "WORKBENCH_SETTINGS_PATH": None,
            "WORKBENCH_CAPABILITIES": {"audio_enabled": False, "model_enabled": False, "search_enabled": False,
                                       "live_asr_refinement": False, "memory_live_enrichment": False,
                                       "memory_learning_quality_trial": False, "claim_audit_enabled": False,
                                       "minutes_v2": False}}


def _raise_nofile_limit(target=4096):
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        hard_cap = 10240 if hard == resource.RLIM_INFINITY else min(hard, 10240)
        desired = min(max(soft, target), hard_cap)
        if desired > soft:
            resource.setrlimit(resource.RLIMIT_NOFILE, (desired, hard))
            return desired
        return soft
    except (OSError, ValueError):
        return None


def _minutes_authority_config(database):
    from live.minutes_restore import default_authority_roots, default_backup_root

    env_authority = (os.getenv("VERA_MINUTES_AUTHORITY_ROOT") or "").strip()
    if env_authority:
        # Keep raw path so SpeakerRestoreFence._location_is_independent rejects symlinks.
        authority = Path(env_authority).expanduser()
        backup = default_backup_root(database)
    else:
        authority, backup = default_authority_roots(database)
    return {
        "WORKBENCH_MINUTES_AUTHORITY_ROOT": authority,
        "WORKBENCH_MINUTES_BACKUP_ROOT": backup,
    }


_speaker_wake_lock = threading.Lock()


def _wake_speaker_local():
    # After ready, only these atomic wake lines use the private desktop pipe.
    # Serialize the writable check with the write. If the reader has fallen
    # behind, its pending wakes already tell it to fetch the whole queue.
    with _speaker_wake_lock:
        fd = sys.stdout.fileno()
        poller = select.poll()
        poller.register(fd, select.POLLOUT)
        if poller.poll(0):
            os.write(fd, b'{"type":"speaker_local_wake"}\n')


def _main():
    _raise_nofile_limit()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["init", "serve", "doctor", "compact", "maintain-local-materials"])
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=_resolve_env_path(("VERA_WORKBENCH_STATE_DIR", "ZSJH_WORKBENCH_STATE_DIR"), ROOT / ".zsjh/workbench-pilot"),
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=_resolve_env_path(("VERA_WORKBENCH_OUTPUT_ROOT", "ZSJH_WORKBENCH_OUTPUT_ROOT"), Path.home() / "Documents/ZSJH/Meetings"),
    )
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env.live")
    parser.add_argument("--port", type=int, default=8767, help="0 selects a free loopback port")
    parser.add_argument("--synthetic-network", action="store_true", help="Explicit finite synthetic model/search probe, using the persisted 6/10 request ceilings")
    parser.add_argument("--audio", action="store_true", help="Allow authenticated local AudioCore events; does not itself start capture")
    parser.add_argument("--desktop", action="store_true", help="Private parent-process handshake on stdout; never use as an ordinary log")
    parser.add_argument("--existing-speaker-cleanup", action="store_true",
                        help="Resume only removal of previously managed speaker data from a dedicated local workspace")
    parser.add_argument("--check-provider", action="store_true", help="With doctor only: read-only configured /models connectivity check; no model/search calls")
    parser.add_argument("--dry-run", action="store_true", help="With compact or maintain-local-materials: report pending maintenance without modifying the database")
    args = parser.parse_args()
    if args.existing_speaker_cleanup and (args.command != "serve" or not args.desktop
                                          or args.audio or args.synthetic_network):
        parser.error("--existing-speaker-cleanup requires local desktop serve without audio/network options")
    if args.check_provider and args.command != "doctor":
        parser.error("--check-provider requires doctor")
    if args.dry_run and args.command not in {"compact", "maintain-local-materials"}:
        parser.error("--dry-run requires a maintenance command")
    validate_finished_memory_ask_env(os.environ)
    if args.command == "maintain-local-materials":
        database = args.state_dir.expanduser() / "workbench.sqlite3"
        print(json.dumps(maintain_local_material_index(database, dry_run=args.dry_run), ensure_ascii=False))
        return
    selected_state_dir = args.state_dir.expanduser()
    if not args.existing_speaker_cleanup:
        selected_state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    elif selected_state_dir.is_symlink() or selected_state_dir.absolute() != selected_state_dir.resolve():
        raise StateDirectoryError("发言人清理须使用原隔离工作区。")
    require_private_state_directory(selected_state_dir)
    args.state_dir = selected_state_dir.resolve()
    if not args.existing_speaker_cleanup:
        if "VERA_MINUTES_V2" in os.environ and not os.environ["VERA_MINUTES_V2"].strip():
            os.environ.pop("VERA_MINUTES_V2", None)
        load_dotenv(args.env_file, override=False)
    validate_finished_memory_ask_env(os.environ)
    os.environ["ZSJH_LIVE_MODEL_USAGE_DB"] = str(args.state_dir / "model-usage.sqlite3")
    os.environ["ZSJH_WB_SEARCH_USAGE_DB"] = str(args.state_dir / "search-usage.sqlite3")
    os.environ.setdefault("ZSJH_LIVE_MODEL_REQUEST_LIMIT", "6")
    os.environ.setdefault("ZSJH_WB_SEARCH_REQUEST_LIMIT", "unlimited" if args.desktop else "10")
    if args.synthetic_network:
        os.environ["ZSJH_WB_MODEL_APPROVED"] = "true"
        os.environ["ZSJH_WB_SEARCH_APPROVED"] = "true"
    if args.audio:
        os.environ["ZSJH_WB_AUDIO_APPROVED"] = "true"
    if args.desktop:
        # Desktop daily use has no request ceiling; explicit env limits still win.
        os.environ.setdefault("ZSJH_WB_MODEL_REQUEST_LIMIT", "unlimited")
    credentials_path = args.state_dir / "credentials.json"
    database = args.state_dir / "workbench.sqlite3"
    if args.command == "init":
        if credentials_path.exists():
            raise SystemExit("已有工作区保留。使用现有凭据，或指定新的 --state-dir。")
        private_write(credentials_path, json.dumps(LiveStore(database).seed(title="ZSJH 独立合成试验", synthetic=True), ensure_ascii=False, indent=2))
        print("Created private workspace:", credentials_path)
        return
    if not credentials_path.exists():
        raise SystemExit("先运行 init 创建独立工作区。")
    if args.command == "compact":
        print(json.dumps(compact_database(database, dry_run=args.dry_run), ensure_ascii=False))
        return
    local_cleanup = _existing_speaker_cleanup_config(args, database) if args.existing_speaker_cleanup else {}
    parent_pid = os.getppid() if args.command == "serve" and args.desktop else None
    desktop_lock = None
    if parent_pid is not None:
        if parent_pid <= 1:
            return
        # Wait for the previous desktop service to drain before create_app
        # can touch this workspace. Maintenance stays strictly fail-fast.
        desktop_lock = FileLock(str(database) + ".workbench-runtime.lock")
        # Allow a slow in-flight save to finish, leaving the bulk of the
        # native host's 45 s handshake deadline for normal initialization.
        deadline = time.monotonic() + 12
        while True:
            try:
                desktop_lock.acquire(timeout=0 if local_cleanup else 0.2)
                break
            except Timeout as exc:
                if local_cleanup:
                    raise StateDirectoryError("请先退出占用同一隔离工作区的应用，再进入只清理模式。") from exc
                if os.getppid() != parent_pid:
                    return
                if time.monotonic() >= deadline:
                    raise
    try:
        if parent_pid is None or os.getppid() == parent_pid:
            _run_workspace(args, selected_state_dir, local_cleanup, desktop_lock, parent_pid)
    finally:
        if desktop_lock is not None:
            desktop_lock.release(force=True)


def _run_workspace(args, selected_state_dir, local_cleanup, desktop_lock, parent_pid):
    from live_api import create_app
    database = args.state_dir / "workbench.sqlite3"
    credentials_path = args.state_dir / "credentials.json"
    speech_token = secrets.token_urlsafe(32) if args.desktop and not args.existing_speaker_cleanup else None
    speaker_local_token = secrets.token_urlsafe(32) if args.desktop and not args.existing_speaker_cleanup else None
    app = create_app(database, {"WORKBENCH_ROOT": args.output_root,
                              "WORKBENCH_SETTINGS_PATH": args.state_dir / "providers.json",
                              "WORKBENCH_SPEECH_TOKEN": speech_token,
                              "WORKBENCH_SPEAKER_LOCAL_TOKEN": speaker_local_token,
                              **_minutes_authority_config(database),
                              **local_cleanup})
    wb = app.extensions["workbench"]
    if args.command == "doctor":
        import certifi
        import ssl
        ssl.create_default_context(cafile=certifi.where())
        with wb.store.transaction() as db:
            storage = wb.store._get(db, "wb_storage", "default")
        result = {"capabilities": wb.capabilities, **storage, "credentials_path": str(credentials_path)}
        result["tls_context"] = "ready"
        result["filelock_version"] = filelock_version
        if args.check_provider:
            result["provider_connection"] = check_provider(wb.provider_settings.current.model)
        print(json.dumps(result, ensure_ascii=False))
        return
    from live.workbench_runtime import WorkbenchRuntime
    if parent_pid is not None and os.getppid() != parent_pid:
        return
    startup_index_maintenance = attachment_index_maintenance_enabled(
        selected_state_dir, desktop=args.desktop, synthetic_network=args.synthetic_network,
    )
    runtime = None
    if local_cleanup:
        wb.speaker_cleanup.recover()
    else:
        runtime = WorkbenchRuntime.configured(wb)
        if desktop_lock is not None:
            # Re-enter the same FileLock on the main thread. The outer
            # acquisition covers startup failures and the entire shutdown.
            runtime.lock = desktop_lock
        runtime.start(maintain_attachment_index=startup_index_maintenance)
    server = None
    delivery_started = False
    try:
        if parent_pid is not None and os.getppid() != parent_pid:
            return
        server = make_loopback_server(args.port, app)
        server.desktop_parent_pid = parent_pid
        if runtime is not None:
            app.extensions["feishu_worker"].start()
            delivery_started = True
        if args.desktop:
            credentials = json.loads(credentials_path.read_text())
            # The OS may reuse the port after exit. Only boot-local aliases go to
            # WebKit and the native client, and the store still checks revocation.
            aliases = {}
            ready = {"type": "ready", "port": server.server_port, "speech_token": speech_token}
            for role in ("owner", "agent"):
                member = next(m for m in credentials["members"] if m["role"] == role)
                token = secrets.token_urlsafe(32)
                aliases[token] = member["token"]
                ready[role + "_token"] = token
            app.extensions["desktop_credentials"] = aliases
            if speaker_local_token:
                ready["speaker_local_token"] = speaker_local_token
                ready["speaker_local_wake"] = True
            if local_cleanup:
                ready["speaker_cleanup_token"] = local_cleanup["WORKBENCH_SPEAKER_CLEANUP_TOKEN"]
            print(json.dumps(ready), flush=True)
            if speaker_local_token:
                wb.speaker_local.on_work_available = _wake_speaker_local
        else:
            print(f"Workbench: http://127.0.0.1:{server.server_port}/workbench", flush=True)
            print("成员访问码保存在私有 credentials.json；不会输出到日志。", flush=True)

        def stop(_signum, _frame):
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, stop)
        if parent_pid is None:
            server.serve_forever()
        else:
            server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        if speaker_local_token:
            wb.speaker_local.on_work_available = None
        if server is not None:
            server.server_close()
        if delivery_started:
            app.extensions["feishu_worker"].close()
        if runtime is not None:
            runtime.close()


def main():
    try:
        _main()
    except StateDirectoryError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(os.EX_CONFIG) from None
    except ValueError as exc:
        if "VERA_DISABLE_FINISHED_MEMORY_ASK" in str(exc):
            print(f"ValueError: {exc}", file=sys.stderr)
            raise SystemExit(2) from None
        raise


if __name__ == "__main__":
    main()
