"""Short-lived local delivery facts after deletion. Never an outbox; no send path."""

import json
import sqlite3
import time
from contextlib import nullcontext

from live.store import encode, require

RECEIPT = 'wb_feishu_deleted_receipt'
RETENTION = 7 * 24 * 3600


def fence_deleted_meeting(db, mid, pid):
    """Replace jobs inside the first meeting-deletion transaction, before file I/O."""
    jobs = db.execute("""SELECT id,data FROM records WHERE kind='wb_feishu_job'
                          AND json_extract(data,'$.meeting_id')=?
                          AND json_extract(data,'$.project_id')=?""", (mid, pid)).fetchall()
    now = time.time()
    for jid, data in jobs:
        job = json.loads(data)
        stage, state = job.get('stage'), job.get('state')
        # A running legacy worker did not mark handoff separately: never call it cancelled.
        in_flight = state == 'running' and job.get('handoff', True)
        unknown = state == 'unknown' or in_flight
        statuses = dict(document='stopped', message='stopped')
        if stage in statuses:
            if state == 'sent' or unknown:
                statuses[stage] = 'unknown'  # "sent" alone does not establish a verified legacy receipt.
            elif state == 'failed':
                statuses[stage] = 'failed'
        else:
            statuses.update(document='unknown', message='unknown')
        if job.get('receipt_hash'):
            statuses['document'] = 'received'
        elif job.get('url') or job.get('remote_id') or stage == 'message':
            statuses['document'] = 'unknown'
        if isinstance(job.get('message_id'), str) and job['message_id'].startswith('om_') and len(job['message_id']) > 3:
            statuses['message'] = 'received'
        receipt = dict(id=jid, project_id=pid, **statuses, deleted_at=now, expires_at=now + RETENTION)
        if unknown and job.get('lease'):
            receipt['lease'] = job['lease']
        db.execute('INSERT INTO records VALUES(?,?,?)', (RECEIPT, jid, encode(receipt)))
        db.execute("DELETE FROM records WHERE kind='wb_feishu_job' AND id=?", (jid,))


def finish_detached(db, job, update):
    # A cleared/expired receipt is not re-created. A matched lease authorizes only
    # a status change for the original stage; never persist the returned body, URL or IDs.
    row = db.execute('SELECT data FROM records WHERE kind=? AND id=?', (RECEIPT, job['id'])).fetchone()
    if not row:
        return
    receipt = json.loads(row[0])
    if (receipt['expires_at'] <= time.time() or receipt['project_id'] != job['project_id']
            or not job.get('lease') or receipt.get('lease') != job['lease']):
        return
    stage = job['stage']
    verified = update.get('receipt_hash') if stage == 'document' else update.get('message_id')
    status = {'unknown': 'unknown', 'failed': 'failed', 'cancelled': 'stopped'}.get(update['state'], 'unknown')
    receipt[stage] = 'received' if verified else status
    receipt.pop('lease', None)
    db.execute('UPDATE records SET data=? WHERE kind=? AND id=?', (encode(receipt), RECEIPT, job['id']))


_EXPIRED = """WHERE kind='wb_feishu_deleted_receipt'
                AND json_extract(data,'$.expires_at') IS NOT NULL
                AND json_extract(data,'$.expires_at')<=?"""


def _expiry_query(db, sql, *, indexed=True):
    params = (time.time(),)
    if indexed:
        try:
            return db.execute(sql.format(index="INDEXED BY idx_feishu_receipt_exp"), params)
        except sqlite3.OperationalError as exc:
            # A restored store may have a partial index with an older predicate.
            # Do not mask unrelated database failures or modify the user's index.
            if str(exc).lower() not in ("no such index: idx_feishu_receipt_exp", "no query solution"):
                raise
    return db.execute(sql.format(index=""), params)


def has_expired_receipts(db, *, indexed):
    sql = "SELECT 1 FROM records {index} " + _EXPIRED + " LIMIT 1"
    return _expiry_query(db, sql, indexed=indexed).fetchone() is not None


def expire(db):
    _expiry_query(db, "DELETE FROM records {index} " + _EXPIRED)


def list_receipts(store, principal, *, db=None):
    with store.read_transaction() if db is None else nullcontext(db) as db:
        pid = principal['project_id']
        store._acl(db, principal, pid, {'owner'})
        rows = db.execute(
            """SELECT data FROM records
               WHERE kind='wb_feishu_deleted_receipt'
                 AND json_extract(data,'$.project_id')=?
                 AND +json_extract(data,'$.expires_at')>?
               ORDER BY json_extract(data,'$.deleted_at') DESC, id""",
            (pid, time.time()),
        )
        fields = ('id', 'document', 'message', 'deleted_at', 'expires_at', 'closed_at')
        result = []
        for (data,) in rows:
            receipt = json.loads(data)
            result.append({key: receipt[key] for key in fields if key in receipt})
        return result


def manage_receipt(store, principal, jid, *, clear):
    with store.transaction() as db:
        pid = principal['project_id']
        store._acl(db, principal, pid, {'owner'})
        receipt = store._get(db, RECEIPT, jid)
        require(receipt['project_id'] == pid and receipt['expires_at'] > time.time(), '找不到此凭条', 404)
        if clear:
            db.execute('DELETE FROM records WHERE kind=? AND id=?', (RECEIPT, jid))
        elif 'closed_at' not in receipt:
            receipt['closed_at'] = time.time()  # manual review is not a remote receipt
            store._put(db, RECEIPT, jid, receipt)
