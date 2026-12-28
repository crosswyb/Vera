"""Local per-meeting cost protection. Declared prices and provider usage are not invoices."""

import contextvars
import json
import re
import errno
import sqlite3
import threading
import time
from contextlib import contextmanager
from decimal import Decimal
from uuid import uuid4
from live.minutes_pipeline import stable
from live.minutes_restore import check_current
from live.store import LiveError, require

ACTIVE = contextvars.ContextVar("meeting_minutes_meter", default=None)
SCALE = 1_000_000
TABLES = {
    "budget": "project TEXT,mid TEXT,revision INTEGER,currency TEXT,cap INTEGER,PRIMARY KEY(project,mid)",
    "price": "project TEXT,mid TEXT,target TEXT,input INTEGER,output INTEGER,PRIMARY KEY(project,mid,target)",
    "charge": """project TEXT,mid TEXT,id TEXT,target TEXT,state TEXT,bound_in INTEGER,bound_out INTEGER,
                  used_in INTEGER,used_out INTEGER,amount INTEGER,created REAL,PRIMARY KEY(project,mid,id)""",
}


class NotDispatched(RuntimeError):
    """Raised only inside code known to run before HTTP transport handoff."""


def local_preflight(fn, *args):
    try:
        return fn(*args)
    except (sqlite3.OperationalError, OSError) as exc:
        locked = isinstance(exc, sqlite3.OperationalError) and (
            getattr(exc, "sqlite_errorcode", 0)
            in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
            or str(exc).lower() in ("database is locked", "database table is locked")
        )
        if locked or getattr(exc, "errno", None) in (errno.EBUSY, errno.EAGAIN):
            raise NotDispatched("本机资源暂时繁忙，尚未发送请求。") from exc
        raise


LOCAL_DELAYS = (2, 8)


def before_send_retry(fn, *, wait=time.sleep, delays=None):
    delays = iter(LOCAL_DELAYS) if delays is None else delays
    while True:
        try:
            return fn()
        except NotDispatched:
            delay = next(delays, None)
            if delay is None:
                raise
            wait(delay)


class BudgetPause(LiveError):
    def __init__(self, reason):
        super().__init__(reason, 409)
        self.details.update(code="minutes_cost_paused", message=reason)


def money(x):
    if x is None:
        return None
    require(
        isinstance(x, str) and re.fullmatch(r"(0|[1-9][0-9]{0,6})(\.[0-9]{1,6})?", x),
        "金额需为非负数，最多六位小数",
        400,
    )
    return int(Decimal(x) * SCALE)


def shown(x):
    return None if x is None else format(Decimal(x) / SCALE, "f")


def amount(inp, out, rate):
    if rate is None or None in rate:
        return None
    return (inp * rate[0] + out * rate[1] + SCALE - 1) // SCALE


def identity(model):
    return stable(model.profile_key())


def config(db, p, mid, target):
    r = db.execute(
        "SELECT revision,currency,cap FROM wb_minutes_budget WHERE project=? AND mid=?",
        (p, mid),
    ).fetchone()
    q = db.execute(
        "SELECT input,output FROM wb_minutes_price WHERE project=? AND mid=? AND target=?",
        (p, mid, target),
    ).fetchone()
    return (tuple(r) if r else (0, "CNY", None)), (tuple(q) if q else None)


def totals(db, p, mid):
    return tuple(
        db.execute(
            """SELECT coalesce(sum(case when state='metered' then amount else 0 end),0),
        coalesce(sum(case when state!='metered' then amount else 0 end),0),
        count(*)-count(amount),count(*) FROM wb_minutes_charge WHERE project=? AND mid=?""",
            (p, mid),
        ).fetchone()
    )


def output_cap(model):
    payload = model.payload("", "", summary=True)
    return payload[model.output_token_parameter]


def segment_estimate_stats(segments, *, draft=False):
    from live.minutes_pipeline import batches, catalog, draft_pages

    if draft:
        lengths = [len(body.encode()) for body in draft_pages(segments)]
        return len(lengths), sum(lengths)

    spans = catalog(segments)
    pages = len(list(batches(spans)))
    if not pages:
        return 0, 0
    raw = sum(len(s["text"].encode("utf8")) for s in segments if s.get("text"))
    return pages, raw


def estimate_from_stats(pages, raw, model, rate, *, draft=False):
    if rate is None or None in rate or not pages:
        return None
    # Queue planning only. The exact request (including schema/correction prompt) is
    # serialized again at transport handoff. Reconciliation can require extra calls.
    passes = 1 if draft else 2
    return amount(passes * (raw + pages * 2048), passes * pages * output_cap(model), rate)


def estimate(segments, model, rate):
    if rate is None or None in rate:
        return None
    pages, raw = segment_estimate_stats(segments)
    return estimate_from_stats(pages, raw, model, rate)


def status(db, m, model, segments=(), *, estimate_stats=None):
    draft = m.get("summary", {}).get("minutes_mode") == "draft"
    p, mid = m["project_id"], m["id"]
    (rev, curr, cap), rate = config(db, p, mid, identity(model))
    metered, held, unpriced, n = totals(db, p, mid)
    if rate is None or None in rate:
        est = None
    elif estimate_stats is not None:
        pages, raw = estimate_stats() if callable(estimate_stats) else estimate_stats
        est = estimate_from_stats(pages, raw, model, rate, draft=draft)
    else:
        segs = segments() if callable(segments) else segments
        est = estimate_from_stats(*segment_estimate_stats(segs, draft=draft), model, rate, draft=draft)
    reason = None
    if cap is not None:
        if not rate or None in rate:
            reason = "当前模型价目不完整，已暂停；请补充每百万输入和输出 token 的价格。"
        elif unpriced:
            reason = "早先请求仍有未定价用量；请先核对原模型价格，或明确取消上限。"
        elif metered + held >= cap:
            reason = "本场费用已达上限；未知用量仍占用预留额度。"
        elif est is not None and not n and metered + held + est > cap:
            reason = "本场初始扫描估价超过上限，尚未发送。"
    return {
        "revision": rev,
        "currency": curr,
        "limit": shown(cap),
        "input_per_million": shown(rate[0]) if rate else None,
        "output_per_million": shown(rate[1]) if rate else None,
        "model": model.name,
        "usage_cost": shown(metered),
        "uncertain_hold": shown(held),
        "unpriced_calls": unpriced,
        "attempts": n,
        "estimate": shown(est),
        "paused_reason": reason,
        "cost_basis": "仅按你录入的价格与服务返回用量核算；不是供应商账单。未返回用量按预留上限占位。",
    }


def configure(db, m, model, body):
    p, mid = m["project_id"], m["id"]
    target = identity(model)
    require(
        isinstance(body, dict)
        and set(body)
        == {
            "expected_revision",
            "currency",
            "limit",
            "input_per_million",
            "output_per_million",
        },
        "预算配置不完整",
        400,
    )
    (rev, curr, _), _ = config(db, p, mid, target)
    require(
        type(body["expected_revision"]) is int and body["expected_revision"] == rev,
        "预算已变更，请刷新",
        409,
    )
    currency = body["currency"]
    require(currency in ("CNY", "USD"), "请选择币种", 400)
    limit, ip, op = (
        money(body[k]) for k in ("limit", "input_per_million", "output_per_million")
    )
    require(
        currency == curr
        or not db.execute(
            "SELECT 1 FROM wb_minutes_charge WHERE project=? AND mid=? AND amount IS NOT NULL LIMIT 1",
            (p, mid),
        ).fetchone(),
        "本场已有按原币种计量的请求，不能混合币种",
        409,
    )
    if currency != curr:
        db.execute("DELETE FROM wb_minutes_price WHERE project=? AND mid=?", (p, mid))
    db.execute(
        "INSERT INTO wb_minutes_budget VALUES(?,?,?,?,?) ON CONFLICT(project,mid) DO UPDATE SET revision=excluded.revision,currency=excluded.currency,cap=excluded.cap",
        (p, mid, rev + 1, currency, limit),
    )
    db.execute(
        "INSERT INTO wb_minutes_price VALUES(?,?,?,?,?) ON CONFLICT(project,mid,target) DO UPDATE SET input=excluded.input,output=excluded.output",
        (p, mid, target, ip, op),
    )
    if ip is not None and op is not None:
        for rid, bi, bo, ui, uo in db.execute(
            """SELECT id,bound_in,bound_out,used_in,used_out FROM wb_minutes_charge
                    WHERE project=? AND mid=? AND target=? AND amount IS NULL""",
            (p, mid, target),
        ).fetchall():
            exact = ui is not None and uo is not None
            db.execute(
                "UPDATE wb_minutes_charge SET amount=?, state=? WHERE project=? AND mid=? AND id=?",
                (
                    amount(ui if exact else bi, uo if exact else bo, (ip, op)),
                    "metered" if exact else "held",
                    p,
                    mid,
                    rid,
                ),
            )
    return status(db, m, model)


@contextmanager
def use(meter):
    token = ACTIVE.set(meter)
    try:
        yield
    finally:
        ACTIVE.reset(token)


class Meter:
    def __init__(self, wb, actor, work, *, on_unsent=None):
        self.on_unsent = on_unsent
        self.reconnects = threading.Semaphore(6)
        self.wb, self.actor, self.work = wb, actor, work
        self.p, self.mid = work["meeting"]["project_id"], work["meeting"]["id"]
        self._lock = threading.Lock()

    def reserve(self, model, payload):
        # No request body, key, prompt, file path, or URL goes in the cost ledger.
        bound_in = len(json.dumps(payload, ensure_ascii=False).encode("utf8")) + 256
        bound_out = payload[model.output_token_parameter]
        p, mid = self.p, self.mid
        with self._lock, self.wb.store.transaction() as db:
            check_current(self.wb.store, db)
            m = self.wb._meeting(db, self.actor, mid, True)
            self.wb.store._acl(db, self.actor, p, {"agent"})
            require(
                m.get("summary", {}).get("lease_id") == self.work["lease_id"]
                and m.get("summary", {}).get("state") == "running",
                "本场生成已中止",
                409,
            )
            actual = self.wb.provider_settings.current.model
            require(identity(model) == identity(actual), "模型已改变，请重新授权", 409)
            (_rev, _currency, cap), rate = config(db, p, mid, identity(model))
            value = amount(bound_in, bound_out, rate)
            used, held, unknown, _ = totals(db, p, mid)
            if cap is not None and (
                value is None or unknown or used + held + value > cap
            ):
                raise BudgetPause(
                    "本次请求的预留费用超过本场剩余额度或价格未知，已暂停；未发送本次请求，已完成的片段保留。"
                )
            rid = uuid4().hex
            db.execute(
                "INSERT INTO wb_minutes_charge VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    p,
                    mid,
                    rid,
                    identity(model),
                    "held",
                    bound_in,
                    bound_out,
                    None,
                    None,
                    value,
                    time.time(),
                ),
            )
            return rid, rate

    def unused(self, ticket, *, require_held=False):
        with self._lock, self.wb.store.transaction() as db:
            check_current(self.wb.store, db)
            released = db.execute(
                "DELETE FROM wb_minutes_charge WHERE project=? AND mid=? AND id=? AND state='held'",
                (self.p, self.mid, ticket[0]),
            )
            if require_held:
                require(released.rowcount == 1, "本次费用预留已变化，已停止重试", 409)

    def settle(self, ticket, usage):
        u, v = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if not (
            type(u) is int and type(v) is int and 0 <= u < 2**31 and 0 <= v < 2**31
        ):
            return
        with self._lock, self.wb.store.transaction() as db:
            check_current(self.wb.store, db)
            # Deletion during flight never recreates a charge or a meeting.
            db.execute(
                "UPDATE wb_minutes_charge SET state='metered',used_in=?,used_out=?,amount=? WHERE project=? AND mid=? AND id=?",
                (u, v, amount(u, v, ticket[1]), self.p, self.mid, ticket[0]),
            )
