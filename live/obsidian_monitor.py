"""One revocable, local-only index worker per service.

Darwin vnode events accelerate small changes. Descriptors are bounded independently
of note count; a periodic manifest pass covers dropped events, unwatched files and
platforms without kqueue. Neither the event handler nor this worker sends data.
"""

import collections
import os
import select
import sqlite3
import stat
import threading
import time
import weakref
from pathlib import PurePosixPath
from live.obsidian_files import VaultFS, FILE_FLAGS, components
from live.store import LiveError, require


class Signals:
    def __init__(self, listen=True):
        try:
            self.queue = (
                select.kqueue() if listen and hasattr(select, "kqueue") else None
            )
        except OSError:
            self.queue = None
        self.fds = {}

    def changed(self):
        return bool(self.queue and self.fds and self.queue.control([], 256, 0))

    def replace(self, fs, folders, paths, authorize, cap=64):
        self.clear()
        if not self.queue:
            return
        # Listen to directories first, then a capped sample of real Markdown files.
        # Directory notifications catch renames/creations; individual vnode events
        # distinguish in-place edits. Unobserved tree changes use reconciliation.
        leaves = sorted(paths)
        dirs = list(
            dict.fromkeys([*folders, *[str(PurePosixPath(f).parent) for f in leaves]])
        )[: cap // 2]
        for path, isdir in [
            *((r, True) for r in dirs),
            *((r, False) for r in leaves[: cap - len(dirs)]),
        ]:
            fd = None
            try:
                authorize()
                if isdir:
                    with fs.folder(path) as parent:
                        fd = os.dup(parent)
                else:
                    parts = components(path)
                    with fs.folder("/".join(parts[:-1])) as parent:
                        fd = os.open(
                            parts[-1],
                            getattr(os, "O_EVTONLY", FILE_FLAGS)
                            | os.O_NOFOLLOW
                            | os.O_CLOEXEC,
                            dir_fd=parent,
                        )
                    st = os.fstat(fd)
                    if not (
                        stat.S_ISREG(st.st_mode)
                        and st.st_uid == os.geteuid()
                        and st.st_dev == fs.identity[0]
                        and st.st_nlink == 1
                    ):
                        continue
                flags = (
                    select.KQ_NOTE_WRITE
                    | select.KQ_NOTE_EXTEND
                    | select.KQ_NOTE_ATTRIB
                    | select.KQ_NOTE_RENAME
                    | select.KQ_NOTE_DELETE
                )
                self.queue.control(
                    [
                        select.kevent(
                            fd,
                            filter=select.KQ_FILTER_VNODE,
                            flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                            fflags=flags,
                        )
                    ],
                    0,
                    0,
                )
                self.fds[fd] = None
                fd = None
            except OSError:
                pass  # reconciliation remains authoritative
            finally:
                if fd is not None:
                    os.close(fd)

    def clear(self):
        for fd in self.fds:
            os.close(fd)
        self.fds.clear()

    def close(self):
        self.clear()
        if self.queue:
            self.queue.close()
            self.queue = None


class IndexMonitor:
    def __init__(self, service, *, period=60, settle=0.4, poll_interval=0.20):
        self.ref = weakref.ref(service)
        self.period = period
        self.settle = settle
        self.poll_interval = poll_interval
        self.condition = threading.Condition()
        self.jobs = {}
        self.signals = {}
        self.schedule = {}
        self.thread = None
        self.closed = False
        self.generation = 0
        self._defer_until = 0.0
        self.stats = collections.Counter()

    def refresh_registrations(self, *, initial_delay=0.0):
        s = self.ref()
        if not s:
            return
        with self.condition:
            if self.closed:
                return
            grants = {}
            try:
                with s.store.read_transaction(fenced=True) as db:
                    # Determine scope only from local explicit grants. Never scan a home directory.
                    for row in db.execute("""SELECT id,json_extract(data,'$.owner'),json_extract(data,'$.project_id'),
                                                  json_extract(data,'$.epoch') FROM records WHERE kind='wb_obsidian_grant'
                                                  AND json_extract(data,'$.paused')=0 AND json_array_length(data,'$.read_folders')>0
                                                  AND json_array_length(data,'$.purposes')>0"""):
                        vid, owner, project, epoch = row
                        principal = {"id": owner, "project_id": project}
                        try:
                            s.grant(db, principal, vid)
                        except LiveError as exc:
                            if exc.status == 503:
                                # Transient OS pressure (EMFILE/ENOSPC): keep current registrations alive.
                                return
                            continue
                        grants[vid] = (principal, epoch)
            except LiveError as exc:
                if exc.status == 503:
                    # Transient OS pressure (EMFILE/ENOSPC): keep current registrations alive.
                    return
                grants = {}
            delay = max(0.0, float(initial_delay or 0.0))
            if self.jobs != grants:
                self.jobs = grants
                self._defer_until = (time.monotonic() + delay) if delay > 0.0 else 0.0
                self.generation += 1
                self.condition.notify_all()
            elif delay == 0.0 and self._defer_until > 0.0:
                self._defer_until = 0.0
                self.generation += 1
                self.condition.notify_all()
            if grants and (not self.thread or not self.thread.is_alive()):
                self.thread = threading.Thread(
                    target=self.run, name="vera-local-vault-index", daemon=True
                )
                self.thread.start()

    def cycle(self, s, vid, p, epoch, signal, budget):
        from live.obsidian_suppression import load
        from live.obsidian_vault import ART, scoped

        last_ver = None
        last_gen = None
        last_ts = 0.0
        calls_since_full = 0

        def full_authorize():
            nonlocal last_ver, last_gen, last_ts, calls_since_full
            with self.condition:
                require(
                    not self.closed and self.jobs.get(vid) == (p, epoch),
                    "索引计划已撤回",
                    403,
                )
                gen = self.generation
            ver = s.store.write_version
            with s.store.read_transaction(fenced=True) as db:
                now = s.grant(db, p, vid)
                require(
                    now["epoch"] == epoch
                    and not now["paused"]
                    and now["read_folders"]
                    and now["purposes"],
                    "正文检索许可已变化",
                    403,
                )
            last_ver = ver
            last_gen = gen
            last_ts = time.monotonic()
            calls_since_full = 0

        def authorize():
            nonlocal calls_since_full
            if (
                self.closed
                or self.generation != last_gen
                or s.store.write_version != last_ver
                or calls_since_full >= 256
                or (time.monotonic() - last_ts) >= 0.15
            ):
                full_authorize()
                return
            calls_since_full += 1

        authorize.strict = full_authorize

        full_authorize()
        with s.store.read_transaction(fenced=True) as db:
            v = s.grant(db, p, vid)
            records = scoped(db, ART, p, vid)
            denied = load(db, p, v, records)
            known = {r["path"] for r in records if r["state"] == "written"}
            lines = {h for r in records for h in r.get("line_hashes", [])}
        fs = VaultFS(v["root"], v["identity"])
        idx = s.indexes.get(vid, epoch)
        with idx.lock:
            full_authorize()
            idx.next_refresh = 0
            idx.refresh(fs, v["read_folders"], known, lines, authorize, denied)
            stamps = list(idx.stamps)
        signal.replace(fs, v["read_folders"], stamps, authorize, cap=budget)
        full_authorize()
        self.stats["scans"] += 1

    def run(self):
        generation = -1
        drained = False
        try:
            while True:
                with self.condition:
                    if self.closed or not self.jobs:
                        drained = True
                        break
                    jobs = self.jobs.copy()
                    changed = generation != self.generation
                    generation = self.generation
                    defer_until = self._defer_until
                if changed:
                    for signal in self.signals.values():
                        signal.close()
                    self.signals.clear()
                    self.schedule.clear()
                    if defer_until > time.monotonic():
                        for vid in jobs:
                            self.schedule[vid] = defer_until
                for ix, (vid, (principal, epoch)) in enumerate(jobs.items()):
                    with self.condition:
                        if self.closed or generation != self.generation:
                            break
                    signal = self.signals.get(vid)
                    if not signal:
                        signal = self.signals[vid] = Signals(listen=ix < 12)
                    now = time.monotonic()
                    try:
                        if signal.changed():
                            # First event opens a short coalescing window; a stream of writes
                            # never postpones a rebuild indefinitely.
                            self.schedule[vid] = min(
                                self.schedule.get(vid, now), now + self.settle
                            )
                            self.stats["events"] += 1
                            service = self.ref()
                            if service is not None:
                                try:
                                    entity_indexes = getattr(
                                        service, "entity_indexes", None
                                    )
                                    if entity_indexes is not None:
                                        entity_indexes.mark_dirty(vid)
                                finally:
                                    del service
                        if self.schedule.get(vid, 0) <= now:
                            service = self.ref()
                            if service is None:
                                return
                            try:
                                self.cycle(
                                    service,
                                    vid,
                                    principal,
                                    epoch,
                                    signal,
                                    min(64, 192 // min(12, len(jobs))),
                                )
                            finally:
                                del service
                            self.schedule[vid] = time.monotonic() + self.period
                    except (OSError, sqlite3.Error, LiveError) as exc:
                        signal.clear()
                        self.schedule[vid] = time.monotonic() + self.period
                        self.stats["skipped"] += 1
                        if isinstance(exc, LiveError) and exc.status != 503:
                            # A meeting delete, role change or restore can invalidate an epoch
                            # even without a settings request in this process. Drop old bodies.
                            # Keep existing registrations/indexes intact on transient 503 busy.
                            service = self.ref()
                            if service is not None:
                                try:
                                    self.refresh_registrations()
                                    if self.jobs.get(vid) != (principal, epoch):
                                        service.indexes.discard(vid, epoch)
                                        entity_indexes = getattr(
                                            service, "entity_indexes", None
                                        )
                                        if entity_indexes is not None:
                                            entity_indexes.discard(vid, epoch)
                                except (OSError, sqlite3.Error, LiveError):
                                    pass
                                finally:
                                    del service
                with self.condition:
                    if self.generation == generation and not self.closed:
                        wait_for = min(self.poll_interval, self.period)
                        if self.schedule:
                            soonest = min(self.schedule.values()) - time.monotonic()
                            if soonest > 0:
                                wait_for = min(wait_for, soonest)
                            else:
                                wait_for = 0
                        if wait_for > 0:
                            self.condition.wait(timeout=wait_for)
        finally:
            for signal in self.signals.values():
                signal.close()
            self.signals.clear()
            self.schedule.clear()
            with self.condition:
                self.thread = None
                # A grant may have resumed while a prior drained worker was exiting.
                if drained and self.jobs and not self.closed and self.ref() is not None:
                    self.thread = threading.Thread(
                        target=self.run, name="vera-local-vault-index", daemon=True
                    )
                    self.thread.start()
                self.condition.notify_all()

    def close(self):
        with self.condition:
            self.closed = True
            self.jobs = {}
            self.generation += 1
            running = self.thread
            self.condition.notify_all()
        if running and running is not threading.current_thread():
            running.join(timeout=3)
