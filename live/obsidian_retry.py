"""Durable *local* retries of already-authorized automatic writes; never a cloud queue."""

import errno
import json
import sqlite3
import threading
import time

from live.obsidian_render import opaque
from live.store import LiveError

KIND = "wb_obsidian_retry"
DELAYS = (5, 30, 120)


def transient(exc):
    return isinstance(exc, OSError) and exc.errno in (
        errno.EAGAIN,
        errno.EWOULDBLOCK,
        errno.EBUSY,
    )


def identity(p, mid, vid, kind, item, epoch):
    return opaque(
        "local-retry", p["project_id"], p["id"], mid, vid, kind, item or "", epoch
    )


def schedule(svc, p, mid, vid, kind, item, epoch, exc, *, now=None, document_token=None):
    if not transient(exc):
        return
    with svc.store.transaction() as db:
        _, v = svc._scope(db, p, mid, vid, kind, True, document=document_token is not None)
        if v["epoch"] != epoch:
            return
        rid = identity(p, mid, vid, kind, item, epoch)
        if db.execute(
            "SELECT 1 FROM records WHERE kind=? AND id=?", (KIND, rid)
        ).fetchone():
            return
        when = time.time() if now is None else now
        svc.store._put(
            db,
            KIND,
            rid,
            {
                "id": rid,
                "project_id": p["project_id"],
                "owner": p["id"],
                "meeting_id": mid,
                "vault_id": vid,
                "epoch": epoch,
                "kind": kind,
                "item": item,
                **({"document_token": document_token} if document_token else {}),
                "attempts": 0,
                "due": when + DELAYS[0],
                "state": "waiting",
            },
        )


def pending(svc, p, mid, vid, kind, item, epoch):
    with svc.store.read_transaction(fenced=True) as db:
        return (
            db.execute(
                "SELECT 1 FROM records WHERE kind=? AND id=?",
                (KIND, identity(p, mid, vid, kind, item, epoch)),
            ).fetchone()
            is not None
        )


def clear(svc, p, mid, vid, kind, item, epoch):
    with svc.store.transaction() as db:
        db.execute(
            "DELETE FROM records WHERE kind=? AND id=?",
            (KIND, identity(p, mid, vid, kind, item, epoch)),
        )


def step(svc, *, now=None):
    when = time.time() if now is None else now
    # Fast read-only check avoids acquiring a BEGIN IMMEDIATE write lock every 2s while idle.
    with svc.store.read_transaction(fenced=True) as db:
        has_due = db.execute(
            """SELECT 1 FROM records WHERE kind=? AND json_extract(data,'$.state')='waiting'
                AND json_extract(data,'$.due')<=? LIMIT 1""",
            (KIND, when),
        ).fetchone()
    if not has_due:
        return False
    with svc.store.transaction() as db:
        row = db.execute(
            """SELECT data FROM records WHERE kind=? AND json_extract(data,'$.state')='waiting'
                AND json_extract(data,'$.due')<=?
                ORDER BY json_extract(data,'$.due'),
                         CASE json_extract(data,'$.kind') WHEN 'minutes' THEN 0 ELSE 1 END,
                         id LIMIT 1""",
            (KIND, when),
        ).fetchone()
        if not row:
            return False
        r = json.loads(row[0])
        p = {"id": r["owner"], "project_id": r["project_id"]}
        rid, mid, vid, kind, item = (
            r["id"],
            r["meeting_id"],
            r["vault_id"],
            r["kind"],
            r["item"],
        )
        try:
            document = item == "draft" and kind in ("minutes", "transcript")
            _, v = svc._scope(db, p, mid, vid, kind, True, document=document)
            if v["epoch"] != r["epoch"]:
                raise LiveError("scope changed", 403)
            if kind in ("minutes", "transcript") and not document and svc._has_draft(db, p, mid):
                raise LiveError("已有当前正文，旧自动发布已失效。", 409)
        except LiveError as exc:
            if exc.status == 503:
                # A busy authority check says nothing about revocation. Keep
                # the job untouched until scope can be checked again.
                raise
            db.execute("DELETE FROM records WHERE kind=? AND id=?", (KIND, rid))
            return True
        r["attempts"] += 1
        # Save the consumed attempt and next boundary *before* releasing the
        # transaction. A restart never replays an uncounted write at full speed.
        r.update(
            state="manual" if r["attempts"] >= len(DELAYS) else "waiting",
            due=when + DELAYS[r["attempts"]] if r["attempts"] < len(DELAYS) else None,
        )
        svc.store._put(db, KIND, rid, r)
    try:
        if kind == "audio":
            # audio.write revalidates source identity, scope and epoch at each boundary.
            svc.audio.write(
                p, mid, vid, item, "publish", True, expected_epoch=r["epoch"]
            )
        else:
            note = svc._current(p, mid, kind, item, v)
            if document and (not r.get("document_token") or note.get("document_manual")
                             or note.get("document_token") != r["document_token"]):
                clear(svc, p, mid, vid, kind, item, r["epoch"])
                return True
            svc._export_one(
                p,
                mid,
                vid,
                kind,
                note,
                item,
                "publish",
                True,
                expected_epoch=r["epoch"],
            )
    except (LiveError, OSError) as err:
        if isinstance(err, LiveError) and err.status == 503:
            return True  # The bounded retry schedule was already committed.
        if not transient(err):
            with svc.store.transaction() as db:
                if db.execute(
                    "SELECT 1 FROM records WHERE kind=? AND id=?", (KIND, rid)
                ).fetchone():
                    r.update(state="manual", due=None)
                    svc.store._put(db, KIND, rid, r)
    else:
        clear(svc, p, mid, vid, kind, item, r["epoch"])
    return True


def start_if_enabled(runtime):
    svc = getattr(runtime.wb, "obsidian", None)
    if svc is None or not runtime.wb.capabilities.get("minutes_v2"):
        return

    def loop():
        while not runtime.stop_event.wait(2):
            if runtime.wb.capabilities.get("minutes_v2"):
                try:
                    step(svc)
                except (LiveError, OSError, sqlite3.OperationalError):
                    continue

    t = threading.Thread(target=loop, daemon=True, name="wb-local-vault-retry")
    t.start()
    return t
