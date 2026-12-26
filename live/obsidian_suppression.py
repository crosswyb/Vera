"""Origin revocations for copied vault material. No note body, title, path or meeting ID is stored in tombstones."""

from dataclasses import dataclass
import hashlib
import html
import json
import re
import secrets
from types import MappingProxyType
import unicodedata
from live.obsidian_files import frontmatter_all_vera_ids
from live.store import (
    JSON_IDENTIFIER_CANDIDATE,
    LiveStore,
    WB_OBS_ART_KNOW_SOURCES_WHERE,
    safe_json_instr_needle,
)

NEG = "wb_obsidian_suppression"
NEG_SALT = "wb_obsidian_suppression_salt"
NEG_ORIGIN = "wb_obsidian_origin"


def _owner_salt_record(db, project, owner, *, create=False):
    key = f"{project}:{owner}"
    row = db.execute(
        "SELECT data FROM records WHERE kind=? AND id=?", (NEG_SALT, key)
    ).fetchone()
    if row:
        return json.loads(row[0])
    if not create:
        return None
    rec = {
        "project_id": project,
        "owner": owner,
        "salt": secrets.token_hex(32),
        "legacy_salts": [],
    }
    LiveStore._put(db, NEG_SALT, key, rec)
    return rec


def _owner_salt(db, project, owner, *, create=False):
    rec = _owner_salt_record(db, project, owner, create=create)
    return rec.get("salt", "") if rec else ""


def _owner_all_salts(db, project, owner):
    rec = _owner_salt_record(db, project, owner, create=False)
    if not rec:
        return []
    return [s for s in [rec.get("salt", ""), *rec.get("legacy_salts", [])] if s]


def archive_on_disconnect(db, v):
    """Preserve legacy vault salt and opaque exported origin hashes before deleting vault/ART rows."""
    from live.obsidian_vault import ART

    project, owner, vid = v["project_id"], v["owner"], v["id"]
    legacy_salt = v.get("suppression_salt")
    if legacy_salt:
        rec = _owner_salt_record(db, project, owner, create=True)
        legacy = list(rec.get("legacy_salts", []))
        if legacy_salt != rec.get("salt") and legacy_salt not in legacy:
            legacy.append(legacy_salt)
            rec["legacy_salts"] = legacy
            LiveStore._put(db, NEG_SALT, f"{project}:{owner}", rec)

    rows = db.execute(
        "SELECT data FROM records WHERE kind=? AND json_extract(data,'$.project_id')=? "
        "AND json_extract(data,'$.owner')=? AND json_extract(data,'$.vault_id')=?",
        (ART, project, owner, vid),
    ).fetchall()
    by_meeting = {}
    for row in rows:
        r = json.loads(row[0])
        for origin_mid in {r["meeting_id"], *r.get("knowledge_sources", [])}:
            bucket = by_meeting.setdefault(origin_mid, {"page_ids": set(), "line_hashes": set()})
            bucket["page_ids"].add(r["id"])
            bucket["line_hashes"].update(r.get("line_hashes", []))
    for origin_mid, bucket in by_meeting.items():
        key = f"{project}:{owner}:{origin_mid}"
        existing = db.execute(
            "SELECT data FROM records WHERE kind=? AND id=?", (NEG_ORIGIN, key)
        ).fetchone()
        if existing:
            prev = json.loads(existing[0])
            bucket["page_ids"].update(prev.get("page_ids", []))
            bucket["line_hashes"].update(prev.get("line_hashes", []))
        LiveStore._put(
            db,
            NEG_ORIGIN,
            key,
            {
                "project_id": project,
                "owner": owner,
                "meeting_id": origin_mid,
                "page_ids": sorted(bucket["page_ids"]),
                "line_hashes": sorted(bucket["line_hashes"]),
            },
        )


_LINE_PREFIX_RE = re.compile(r"^\s*(?:[-*>]\s*|\[[ x]\]\s*|引文[：:]\s*)+")
_LINE_WIKILINK_RE = re.compile(r"\s*(?:·\s*)?\[\[.*?\]\]\s*$")
_LINE_BLOCK_RE = re.compile(r"\s+\^[\w-]+\s*$")
_EMPTY_FROZENSET = frozenset()
_EMPTY_CURR = MappingProxyType({})


def normalized(line):
    if not line.isascii():
        line = unicodedata.normalize("NFKC", line)
    return line.casefold().strip()


def _line_hashes_from_norm(raw, raw_hash=None):
    if not raw:
        return ()
    h_raw = (
        raw_hash
        if raw_hash is not None
        else hashlib.sha256(raw.encode()).hexdigest()
    )
    still = html.unescape(raw) if "&" in raw else raw
    still = _LINE_PREFIX_RE.sub("", still)
    if "[[" in still:
        still = _LINE_WIKILINK_RE.sub("", still)
    if "^" in still:
        still = _LINE_BLOCK_RE.sub("", still)
    still = still.strip()
    if not still or still == raw:
        return (h_raw,)
    return (h_raw, hashlib.sha256(still.encode()).hexdigest())


def line_hashes(line):
    return set(_line_hashes_from_norm(normalized(line)))


def masked(key, kind, value):
    return hashlib.sha256((key + "\0" + kind + "\0" + value).encode()).hexdigest()


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class Denials:
    keys: tuple[str, ...]
    tokens: frozenset[str]
    curr: MappingProxyType
    _curr_line: frozenset[str]
    _line_prefixes: tuple[bytes, ...]

    def __init__(self, v_or_keys, tokens, curr):
        if isinstance(v_or_keys, dict):
            keys = (v_or_keys.get("suppression_salt", ""),)
        else:
            keys = tuple(v_or_keys)
        keys = tuple(k for k in keys if k)
        current = (
            MappingProxyType({k: frozenset(val) for k, val in curr.items()})
            if curr
            else _EMPTY_CURR
        )
        object.__setattr__(self, "keys", keys)
        object.__setattr__(self, "tokens", frozenset(tokens))
        object.__setattr__(self, "curr", current)
        object.__setattr__(self, "_curr_line", current.get("line", _EMPTY_FROZENSET))
        object.__setattr__(self, "_line_prefixes", tuple((k + "\0line\0").encode() for k in keys))

    def has(self, kind, value):
        return value in self.curr.get(kind, _EMPTY_FROZENSET) or bool(
            self.tokens
            and any(masked(k, kind, value) in self.tokens for k in self.keys)
        )

    def page(self, data):
        if not self.tokens and not self.curr:
            return False
        vids = frontmatter_all_vera_ids(data)
        return any(self.has("page", vid) for vid in vids)

    def line(self, text, *, norm=None, raw_hash=None):
        if not self.tokens and not self.curr:
            return False
        raw = normalized(text) if norm is None else norm
        hashes = _line_hashes_from_norm(raw, raw_hash)
        if not hashes:
            return False
        curr_line = self._curr_line
        tokens = self.tokens
        prefixes = self._line_prefixes
        for h in hashes:
            if h in curr_line:
                return True
            if tokens and prefixes:
                hb = h.encode()
                for pref in prefixes:
                    if hashlib.sha256(pref + hb).hexdigest() in tokens:
                        return True
        return False


def load(db, p, v, known):
    from live.obsidian_vault import scoped, EXCLUDE

    # Load all owner+project suppression tombstones regardless of vault_id so
    # disconnecting and reconnecting the same vault cannot resurrect deleted meetings.
    neg_rows = [
        json.loads(row[0])
        for row in db.execute(
            "SELECT data FROM records WHERE kind=? AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner')=?",
            (NEG, p["project_id"], p["id"]),
        )
    ]
    tokens = {h for r in neg_rows for h in r.get("tokens", [])}
    excluded = {
        r["meeting_id"] for r in scoped(db, EXCLUDE, p, v["id"]) if r.get("excluded")
    }
    # Read only authorization metadata, not historical/private meeting records.
    origins = {
        mid for a in known for mid in [a["meeting_id"], *a.get("knowledge_sources", [])]
    }
    if origins:
        accessible = {
            r[0]
            for r in db.execute(
                "SELECT id FROM records WHERE kind='wb_meeting' AND id IN (SELECT value FROM json_each(?)) AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.state')='ended'",
                (json.dumps(sorted(origins)), p["project_id"]),
            )
        }
        excluded.update(origins - accessible)
    current = {}
    if excluded:
        denied = [
            r
            for r in known
            if excluded.intersection({r["meeting_id"], *r.get("knowledge_sources", [])})
        ]
        if denied:
            current = {
                "page": {r["id"] for r in denied},
                "line": {h for r in denied for h in r.get("line_hashes", [])},
            }
    keys = list(
        dict.fromkeys(
            [
                *_owner_all_salts(db, p["project_id"], p["id"]),
                *(k for k in (v.get("suppression_salt"),) if k),
            ]
        )
    )
    return Denials(keys, tokens, current)


def preserve(db, mid, project):
    from live.obsidian_vault import ART, GRANT

    mid_needle = safe_json_instr_needle(mid)
    ks_instr = JSON_IDENTIFIER_CANDIDATE if mid_needle is not None else ""
    params = [
        ART,
        mid,
        project,
        project,
        *([mid_needle] if mid_needle is not None else []),
        mid,
    ]
    # Use UNION ALL + Python dedup by record id so SQLite's MERGE (UNION)
    # sort-order heuristic never derails either branch off its target index.
    rows = db.execute(
        "SELECT id, data FROM records WHERE kind=? AND json_extract(data,'$.meeting_id')=? "
        "AND json_extract(data,'$.project_id')=? "
        "UNION ALL "
        f"SELECT id, data FROM records WHERE {WB_OBS_ART_KNOW_SOURCES_WHERE} "
        f"AND json_extract(data,'$.project_id')=?{ks_instr} "
        "AND EXISTS (SELECT 1 FROM json_each(records.data,'$.knowledge_sources') WHERE value=?)",
        params,
    ).fetchall()
    grouped = {}
    seen = set()
    for row_id, raw in rows:
        if row_id in seen:
            continue
        seen.add(row_id)
        r = json.loads(raw)
        grouped.setdefault(r["vault_id"], []).append(r)
    bumped_vaults = set()
    for vid, items in grouped.items():
        grant = db.execute(
            "SELECT data FROM records WHERE kind=? AND id=?", (GRANT, vid)
        ).fetchone()
        v = json.loads(grant[0]) if grant else None
        owner = v["owner"] if v else items[0].get("owner")
        if not owner:
            continue
        salt = _owner_salt(db, project, owner, create=True)
        for r in items:
            tokens = {masked(salt, "page", r["id"])}
            tokens.update(masked(salt, "line", h) for h in r.get("line_hashes", []))
            key = masked(salt, "tombstone", r["id"])
            LiveStore._put(
                db,
                NEG,
                key,
                {
                    "project_id": project,
                    "owner": owner,
                    "tokens": sorted(tokens),
                },
            )
        if v is not None:
            v["epoch"] += 1
            LiveStore._put(db, GRANT, vid, v)
            bumped_vaults.add(vid)

    # Also mint tombstones for meetings whose vaults were disconnected prior to meeting deletion.
    origin_rows = db.execute(
        "SELECT id, data FROM records WHERE kind=? AND json_extract(data,'$.project_id')=? "
        "AND json_extract(data,'$.meeting_id')=?",
        (NEG_ORIGIN, project, mid),
    ).fetchall()
    affected_owners = set()
    for row_id, raw in origin_rows:
        orig = json.loads(raw)
        owner = orig.get("owner")
        if not owner:
            continue
        affected_owners.add(owner)
        salt = _owner_salt(db, project, owner, create=True)
        line_tokens = [masked(salt, "line", h) for h in orig.get("line_hashes", [])]
        for pid in orig.get("page_ids", []):
            tokens = sorted({masked(salt, "page", pid), *line_tokens})
            key = masked(salt, "tombstone", pid)
            LiveStore._put(
                db,
                NEG,
                key,
                {
                    "project_id": project,
                    "owner": owner,
                    "tokens": tokens,
                },
            )
        db.execute("DELETE FROM records WHERE kind=? AND id=?", (NEG_ORIGIN, row_id))
    if affected_owners:
        # Bump active vault epochs for affected owners so any reconnected live FTS5
        # index evicts deleted-meeting tokens from RAM immediately.
        for g_id, g_raw in db.execute(
            "SELECT id, data FROM records WHERE kind=? AND json_extract(data,'$.project_id')=?",
            (GRANT, project),
        ).fetchall():
            if g_id in bumped_vaults:
                continue
            gv = json.loads(g_raw)
            if gv.get("owner") in affected_owners:
                gv["epoch"] += 1
                LiveStore._put(db, GRANT, g_id, gv)
                bumped_vaults.add(g_id)
