"""Persistent request accounting, with an optional request ceiling."""

import json
import os
import sqlite3
import threading
import time
from pathlib import Path


class ModelBudgetExhausted(RuntimeError):
    """The local request ceiling prevented dispatch."""


class ModelBudget:
    @staticmethod
    def parse_limit(value):
        if isinstance(value, str) and value.strip().lower() == "unlimited":
            return None
        limit = int(value)
        if limit < 0:
            raise ValueError("request limit must be non-negative or unlimited")
        return limit

    def __init__(self, path=None, limit=None):
        self.path = Path(path or os.getenv("ZSJH_LIVE_MODEL_USAGE_DB", ".zsjh/live-model-usage.sqlite3"))
        self.limit = self.parse_limit(limit if limit is not None else os.getenv("ZSJH_LIVE_MODEL_REQUEST_LIMIT", "6"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = None
        with self._lock:
            db = self._conn()
            db.execute("CREATE TABLE IF NOT EXISTS requests(id INTEGER PRIMARY KEY, created REAL, usage TEXT)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_requests_created ON requests(created)")
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                p.chmod(0o600)

    def _conn(self):
        if self._db is None:
            db = sqlite3.connect(self.path, timeout=10, isolation_level=None, check_same_thread=False)
            try:
                db.execute("PRAGMA busy_timeout=10000")
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=NORMAL")
            except BaseException:
                db.close()
                raise
            self._db = db
        return self._db

    def close(self):
        with self._lock:
            db, self._db = self._db, None
        if db is not None:
            try:
                db.close()
            except sqlite3.Error:
                pass

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def reserve(self):
        with self._lock:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                if self.limit is not None and db.execute("SELECT COUNT(*) FROM requests").fetchone()[0] >= self.limit:
                    db.execute("ROLLBACK")
                    raise ModelBudgetExhausted("model request limit reached")
                rid = db.execute("INSERT INTO requests(created) VALUES(?)", (time.time(),)).lastrowid
                db.execute("COMMIT")
                return rid
            except BaseException:
                try:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                except sqlite3.Error:
                    try:
                        db.close()
                    except sqlite3.Error:
                        pass
                    self._db = None
                raise

    def record(self, request_id, usage):
        with self._lock:
            db = self._conn()
            db.execute("UPDATE requests SET usage=? WHERE id=?", (json.dumps(usage), request_id))

    def release_unused(self, request_id):
        with self._lock:
            db = self._conn()
            db.execute("DELETE FROM requests WHERE id=? AND usage IS NULL", (request_id,))
