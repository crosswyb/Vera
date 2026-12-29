"""Native picker hands a path only to the backend; the browser sees owner-scoped handles."""

import json
import re
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from live.obsidian_knowledge import Knowledge

from flask import Blueprint, g, jsonify, request

from live.obsidian_files import frontmatter_vera_id
from live.obsidian_query import VaultQuery
from live.obsidian_render import opaque
from live.obsidian_vault import ART, EXCLUDE, GRANT, VaultService, artifact_allowed, public, scoped
from live.store import (
    LiveError,
    WB_OBS_ART_MTOK_WHERE,
    WB_OBS_ART_XMID_WHERE,
    require,
)


def register_obsidian(app, wb, project_minutes):
    service = wb.obsidian = VaultService(wb, project_minutes)
    query = VaultQuery(service)
    api = Blueprint("obsidian_vault", __name__, url_prefix="/live/v2")

    @api.before_request
    def owner_only():
        require(
            request.remote_addr in ("127.0.0.1", "::1"), "个人库只允许本机访问", 403
        )
        require(g.member.get("role") == "owner", "仅所有者可操作个人笔记库", 403)

    @api.errorhandler(OSError)
    def filesystem_error(err):
        # An exception may contain a private absolute path. Never copy it into a response or logger.
        return jsonify(error="本机库无法安全访问，请检查位置、磁盘及权限后重试。"), 409

    def data(required=(), allowed=()):
        value = request.get_json(silent=True)
        require(
            isinstance(value, dict)
            and set(required) <= value.keys() <= set(required) | set(allowed),
            "操作参数无效",
            400,
        )
        return value

    def native():
        secret = app.config.get("WORKBENCH_SPEECH_TOKEN")
        given = request.headers.get("X-ZSJH-Speech-Token", "")
        require(
            request.remote_addr in ("127.0.0.1", "::1")
            and isinstance(secret, str)
            and secret
            and secrets.compare_digest(given.encode(), secret.encode()),
            "仅允许本机原生桌面操作",
            403,
        )

    def visible_record(r):
        out = {
            k: r[k]
            for k in (
                "id",
                "vault_id",
                "kind",
                "path",
                "rev",
                "state",
                "clock",
                "source_revision",
            )
        }
        if r["kind"] == "minutes":
            out["reading_version"] = r.get("reading_version", 0)
            if r.get("draft"):
                out["draft"] = True
        out["blocks"] = [
            entry["block"]
            for entry in r.get("anchors", {}).values()
            if entry.get("path") == r["path"]
        ]
        return out

    @api.get("/vaults")
    def list_vaults():
        return jsonify(service.list(g.member, request.args.get("meeting_id")))

    @api.post("/vaults/native-select")
    def select():
        native()
        val = data(["path"], ["reconnect"])
        if "reconnect" in val:
            require(isinstance(val["reconnect"], str), "重连确认无效", 400)
        result = service.select(g.member, val["path"], reconnect=val.get("reconnect"))
        if "reconnect" in result:
            return jsonify(result)
        return jsonify(vault=result)

    @api.put("/vaults/<vid>")
    def configure(vid):
        return jsonify(
            vault=service.configure(g.member, vid, request.get_json(silent=True))
        )

    @api.post("/vaults/<vid>/templates")
    def copy_template(vid):
        from live.obsidian_templates import named

        return jsonify(named(service, g.member, vid, data(["expected_epoch", "name"])))

    @api.put("/vaults/<vid>/templates/<tid>")
    def choose_template(vid, tid):
        from live.obsidian_templates import named

        return jsonify(named(service, g.member, vid, data(["expected_epoch"]), tid))

    @api.delete("/vaults/<vid>")
    def disconnect(vid):
        return jsonify(
            service.configure(g.member, vid, data(["expected_epoch"]), disconnect=True)
        )

    @api.put("/meetings/<mid>/vaults/<vid>/exclude")
    def exclude(mid, vid):
        val = data(["excluded"])
        return jsonify(service.exclude(g.member, mid, vid, val["excluded"]))

    @api.post("/meetings/<mid>/exports")
    def publish(mid):
        return jsonify(
            service.export_request(
                g.member, mid, data(["vault_id", "mode"], ["kinds", "receipt", "draft_revision", "expected_epoch"])
            )
        )

    @api.get("/meetings/<mid>/exports")
    def jobs(mid):
        from live.minutes_service import read_draft
        from live.obsidian_retry import KIND as RETRY

        with wb.store.read_transaction(fenced=True) as db:
            service.owner(db, g.member)
            m = wb._meeting(db, g.member, mid)
            rows, retries, documents = [], [], []
            if m["state"] != "ended":
                return jsonify(items=rows, retries=retries, documents=documents)
            grants = [v for v in scoped(db, GRANT, g.member) if v["enabled"] and not v["paused"]]
            excluded = {r["vault_id"] for r in scoped(db, EXCLUDE, g.member, meeting_id=mid)
                        if r["excluded"]}
            draft = (read_draft(wb, db, m, g.member["id"])
                     if service._has_draft(db, g.member, mid) else None)
            for v in grants:
                vid = v["id"]
                if vid in excluded:
                    if "minutes" in v["outputs"]:
                        documents.append({"vault_id": vid, "state": "excluded"})
                    continue

                history = [r for r in scoped(db, ART, g.member, vid, meeting_id=mid) if artifact_allowed(v, r)]
                pending = [r for r in scoped(db, RETRY, g.member, vid, meeting_id=mid)
                           if artifact_allowed(v, r) and r["epoch"] == v["epoch"]]
                rows.extend(visible_record(r) for r in history)
                retries.extend({k: r.get(k) for k in ("id", "vault_id", "kind", "state", "attempts", "due")}
                               for r in pending)
                if "minutes" in v["outputs"]:
                    documents.append(service.document_status(g.member, mid, v, history, pending, draft))
        return jsonify(items=rows, retries=retries, documents=documents)

    @api.get("/meetings/<mid>/exports/<jid>")
    def job(mid, jid):
        with wb.store.read_transaction(fenced=True) as db:
            service.owner(db, g.member)
            wb._meeting(db, g.member, mid)
            record = wb.store._get(db, ART, jid)
            require(
                record["meeting_id"] == mid
                and record["owner"] == g.member["id"]
                and record["project_id"] == g.member["project_id"],
                "导出记录不存在",
                404,
            )
            service._scope(db, g.member, mid, record["vault_id"], record["kind"], False,
                           document=bool(record.get("draft") or record.get("document_token")))
            return jsonify(visible_record(record))

    @api.post("/vaults/<vid>/search")
    def lookup(vid):
        val = data(["query", "purpose", "explicit"], ["cursor"])
        return jsonify(
            query.search(
                g.member,
                vid,
                val["query"],
                val["purpose"],
                val["explicit"],
                cursor=val.get("cursor", 0),
            )
        )

    @api.post("/meetings/<mid>/vaults/<vid>/model-preview")
    def model_preview(mid, vid):
        return jsonify(
            service.shares.preview(
                g.member, mid, vid, data(["selection", "purpose", "question"])
            )
        )

    @api.post("/meetings/<mid>/vaults/<vid>/model-send")
    def model_send(mid, vid):
        return jsonify(
            service.shares.send(g.member, mid, vid, data(["ticket", "consent"]))
        )

    @api.post("/vaults/<vid>/entities")
    def entities(vid):
        return jsonify(query.entities(g.member, vid, data(["query"])["query"]))

    @api.get("/meetings/<mid>/vaults/<vid>/bindings")
    def get_bindings(mid, vid):
        from live.obsidian_relations import bindings

        return jsonify(bindings(service, g.member, mid, vid))

    @api.get("/meetings/<mid>/vaults/<vid>/history")
    def history_candidates(mid, vid):
        from live.obsidian_relations import history

        out = history(service, g.member, mid, vid, request.args.get("query"))
        for i in out["candidates"]:
            i.pop("source")
            i.pop("artifact")
        return jsonify(out)

    @api.post("/meetings/<mid>/vaults/<vid>/history")
    def history_select(mid, vid):
        from live.obsidian_relations import bind_history

        return jsonify(
            bind_history(
                service,
                g.member,
                mid,
                vid,
                data(["candidate", "expected_epoch", "relation"]),
            )
        )

    @api.post("/meetings/<mid>/vaults/<vid>/bindings/<rid>/rebind")
    def binding_moved(mid, vid, rid):
        from live.obsidian_relations import move_binding

        return jsonify(
            move_binding(
                service,
                g.member,
                mid,
                vid,
                rid,
                data(["query", "candidate", "expected_epoch", "confirmed"]),
                query,
            )
        )

    @api.post("/meetings/<mid>/vaults/<vid>/bindings/<rid>/apply")
    def binding_apply(mid, vid, rid):
        from live.obsidian_relations import apply

        return jsonify(
            apply(
                service,
                g.member,
                mid,
                vid,
                rid,
                data(["expected_epoch"])["expected_epoch"],
            )
        )

    @api.route(
        "/meetings/<mid>/vaults/<vid>/exports/<aid>/relocation", methods=["GET", "POST"]
    )
    def relocation(mid, vid, aid):
        from live.obsidian_relations import moved_note

        inp = (
            data(["expected_epoch", "confirmed", "candidate"], ["confirm_edits"])
            if request.method == "POST"
            else None
        )
        return jsonify(moved_note(service, g.member, mid, vid, aid, inp))

    @api.post("/meetings/<mid>/vaults/<vid>/bindings")
    def bind(mid, vid):
        return jsonify(
            query.bind(
                g.member,
                mid,
                vid,
                data(["query", "candidate", "expected_epoch"], ["scope"]),
            )
        )

    @api.delete("/meetings/<mid>/vaults/<vid>/bindings/<rid>")
    def unbind(mid, vid, rid):
        return jsonify(query.unbind(g.member, mid, vid, rid))

    @api.get("/meetings/<mid>/vaults/<vid>/knowledge")
    def knowledge(mid, vid):
        return jsonify(Knowledge(service).list(g.member, mid, vid))

    @api.post("/meetings/<mid>/vaults/<vid>/knowledge/<kid>")
    def decide(mid, vid, kid):
        return jsonify(
            Knowledge(service).decide(
                g.member,
                mid,
                vid,
                kid,
                data(
                    ["action", "expected_revision"],
                    ["decision_token", "scope", "target_ids"],
                ),
            )
        )

    @api.put("/vaults/<vid>/verified-id")
    def bind_unique_id(vid):
        val = data(["expected_epoch", "artifact_id", "uri", "confirmed_exact_page"])
        require(
            val["confirmed_exact_page"] is True
            and isinstance(val["uri"], str)
            and len(val["uri"]) < 8192,
            "请确认复制的是此库内这份已发布文件的链接",
            400,
        )
        uri = urlsplit(val["uri"])
        params = parse_qs(uri.query, strict_parsing=True)
        require(
            uri.scheme == "obsidian"
            and uri.netloc == "open"
            and not uri.path
            and not uri.fragment
            and set(params) == {"vault", "file"}
            and all(len(x) == 1 for x in params.values())
            and re.fullmatch(r"[a-fA-F0-9]{16}", params["vault"][0]),
            "需要实际稳定库 ID 的 Obsidian 文件链接",
            400,
        )
        with wb.store.transaction() as db:
            v = service.grant(db, g.member, vid)
            require(
                type(val["expected_epoch"]) is int
                and v["epoch"] == val["expected_epoch"],
                "连接已变更，请重新打开设置",
                409,
            )
            r = wb.store._get(db, ART, val["artifact_id"])
            require(
                r["vault_id"] == vid
                and r["owner"] == g.member["id"]
                and r["project_id"] == g.member["project_id"]
                and r["state"] == "written"
                and artifact_allowed(v, r),
                "导出不存在或授权已关闭",
                404,
            )
            service._scope(db, g.member, r["meeting_id"], vid, r["kind"], False,
                           document=bool(r.get("draft") or r.get("document_token")))
            require(
                params["file"][0] in (r["path"], r["path"].removesuffix(".md")),
                "链接不对应这份已知文件",
                409,
            )
            _, content = service._file_state(v, r)
            require(
                frontmatter_vera_id(content) == r["id"],
                "当前文件身份无法验证",
                409,
            )
            v["verified_vault_id"] = params["vault"][0].lower()
            v["epoch"] += 1
            from live.obsidian_vault import GRANT

            wb.store._put(db, GRANT, vid, v)
        service.indexes.drop(vid)
        service.shares.forget(vid)
        service.index_monitor.refresh_registrations()
        return jsonify(vault=public(v))

    @api.post("/vaults/resolve-link")
    def resolve():
        native()
        val = data(["meeting", "anchor"])
        require(
            all(
                isinstance(val[k], str) and re.fullmatch(r"[a-z0-9]{1,64}", val[k])
                for k in val
            ),
            "不是有效的会议定位链接",
            400,
        )
        with wb.store.read_transaction(fenced=True) as db:
            service.owner(db, g.member)
            from live.obsidian_relations import accessible

            anchor = val["anchor"]
            meeting_token = val["meeting"]
            project_id = g.member["project_id"]
            owner_id = g.member["id"]
            seen = set()

            def try_resolve(row_id, raw_data):
                if row_id in seen:
                    return None
                seen.add(row_id)
                r = json.loads(raw_data)
                if r["state"] != "written":
                    return None
                source = r.get("sources", {}).get(anchor)
                target = (
                    source.get("source_mid", r["meeting_id"])
                    if source
                    else r["meeting_id"]
                )
                if opaque(r["vault_id"], target, "meeting") != meeting_token or (
                    not source and anchor != "current"
                ):
                    return None
                try:
                    _, v = service._scope(
                        db, g.member, r["meeting_id"], r["vault_id"], r["kind"], False,
                        document=bool(r.get("draft") or r.get("document_token")),
                    )
                    for origin in r.get("knowledge_sources", []):
                        accessible(service, db, g.member, origin, v)
                    m = accessible(service, db, g.member, target, v)
                except LiveError:
                    return None
                if anchor == "current":
                    return {"meeting_id": m["id"]}
                if source:
                    sid = source["segment_id"]
                    raw = db.execute(
                        "SELECT data FROM records WHERE kind='wb_segment' AND id=?",
                        (m["id"] + ":" + sid,),
                    ).fetchone()
                    if raw:
                        s = json.loads(raw[0])
                        if (
                            s.get("meeting_id") == m["id"]
                            and not s.get("retracted")
                            and not s.get("transcript_disputed")
                            and s.get("revision") == source["revision"]
                        ):
                            return {
                                "meeting_id": m["id"],
                                "segment_id": sid,
                                "revision": source["revision"],
                            }
                return None

            # SQLite versions differ on matching escaped JSON object keys
            # in path lookups. try_resolve always verifies the decoded key.
            anchor_filter = (
                " AND ((instr(data,?)>0 AND json_type(data,'$.sources.'||?) IS NOT NULL)"
                r" OR instr(data,'\u')>0)"
            )
            if anchor == "current":
                primary_rows = db.execute(
                    f"SELECT id, data FROM records WHERE {WB_OBS_ART_MTOK_WHERE}"
                    " AND json_extract(data,'$.project_id')=?"
                    " AND json_extract(data,'$.owner')=?"
                    " AND json_extract(data,'$.meeting_token')=?",
                    (project_id, owner_id, meeting_token),
                )
            else:
                primary_rows = db.execute(
                    f"SELECT id, data FROM records WHERE {WB_OBS_ART_MTOK_WHERE}"
                    " AND json_extract(data,'$.project_id')=?"
                    " AND json_extract(data,'$.owner')=?"
                    " AND json_extract(data,'$.meeting_token')=?"
                    + anchor_filter,
                    (project_id, owner_id, meeting_token, anchor, anchor),
                )
            for row_id, raw_data in primary_rows:
                resolved = try_resolve(row_id, raw_data)
                if resolved is not None:
                    return jsonify(resolved)

            if anchor == "current":
                fallback_rows = db.execute(
                    f"SELECT id, data FROM records WHERE {WB_OBS_ART_XMID_WHERE}"
                    " AND json_extract(data,'$.project_id')=?"
                    " AND json_extract(data,'$.owner')=?"
                    " AND (json_extract(data,'$.meeting_token') IS NULL"
                    "      OR json_type(data,'$.sources.'||?) IS NOT NULL)",
                    (project_id, owner_id, anchor),
                )
            else:
                fallback_rows = db.execute(
                    f"SELECT id, data FROM records WHERE {WB_OBS_ART_XMID_WHERE}"
                    " AND json_extract(data,'$.project_id')=?"
                    " AND json_extract(data,'$.owner')=?"
                    + anchor_filter,
                    (project_id, owner_id, anchor, anchor),
                )
            for row_id, raw_data in fallback_rows:
                resolved = try_resolve(row_id, raw_data)
                if resolved is not None:
                    return jsonify(resolved)
            raise LiveError("原版本或原话已失效，不能定位", 404)

    @api.post("/vaults/<vid>/open-target")
    def open_target(vid):
        native()
        val = data(["artifact_id"], ["block_id"])
        require(
            isinstance(val["artifact_id"], str)
            and re.fullmatch(r"[a-z0-9]{30}", val["artifact_id"]),
            "文件标识无效",
            400,
        )
        with wb.store.read_transaction(fenced=True) as db:
            v = service.grant(db, g.member, vid)
            r = wb.store._get(db, ART, val["artifact_id"])
            require(
                r["vault_id"] == vid
                and r["owner"] == g.member["id"]
                and r["state"] == "written",
                "导出不存在",
                404,
            )
            _, v = service._scope(db, g.member, r["meeting_id"], vid, r["kind"], False,
                                  document=bool(r.get("draft") or r.get("document_token")))
            from live.obsidian_relations import accessible

            for origin in r.get("knowledge_sources", []):
                accessible(service, db, g.member, origin, v)
            require(
                v["enabled"] and not v["paused"] and r["kind"] in v["outputs"],
                "此类别已停用",
                403,
            )
            require(r["kind"] != "audio", "音轨请在本机库手动打开，不会自动播放", 409)
            _, content = service._file_state(v, r)
            result = {"path": str(Path(v["root"]) / r["path"])}
            if val.get("block_id"):
                block = val["block_id"]
                require(
                    isinstance(block, str)
                    and re.fullmatch(r"[A-Za-z0-9-]{1,96}", block)
                    and block in visible_record(r)["blocks"],
                    "此块不在已授权文件中",
                    404,
                )
                require(
                    v.get("verified_vault_id")
                    and len(
                        re.findall(
                            rb"(?:^|\s)\^" + block.encode() + rb"\s*$", content, re.M
                        )
                    )
                    == 1,
                    "尚未绑定唯一库 ID 或块已改变，不能宣称直达",
                    409,
                )
                result.update(
                    vault=v["verified_vault_id"], file=r["path"] + "#^" + block
                )
            return jsonify(result)

    app.register_blueprint(api)
    import weakref

    prior = getattr(wb.store, "_obsidian_shutdown", None)
    if prior is not None:
        close = prior()
        if close is not None:
            close()
    wb.store._obsidian_shutdown = weakref.WeakMethod(service.close)
    weakref.finalize(app, service.index_monitor.close)
    service.index_monitor.refresh_registrations(
        initial_delay=0.0 if app.config.get("TESTING") else 2.0
    )
    return service
