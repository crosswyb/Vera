"""Cross-meeting selection, provenance, edit retention and deletion using synthetic records only."""

from pathlib import Path
from copy import deepcopy
import tempfile, unittest
from flask import Flask, g
from live.store import LiveStore, LiveError
from live.workbench import Workbench
from live.minutes_restore import install
from live.minutes_service import init
from live.obsidian_api import register_obsidian
from live.obsidian_render import opaque


def fact(mid, area="甲区", text="试点必须双签", fid=None):
    return {
        "id": fid or mid + "-rule",
        "kind": "principle",
        "topic": "试点放行",
        "text": text,
        "status": "stated",
        "fields": {"scope": area, "reason": "独立复核", "condition": "双方确认"},
        "source_refs": [
            {"segment_id": "seg-" + mid, "revision": 1, "quote": "合成原话" + mid}
        ],
    }


class CrossMeetingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="vera-cross-meeting-", dir="/tmp")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.store = LiveStore(root / "state" / "test.sqlite")
        self.addCleanup(self.store.close)
        self.store.seed(fixture=True)
        self.p = self.store.authenticate("fixture-owner-0")
        self.wb = Workbench(self.store, root / "outputs")
        self.docs = {}
        self.app = Flask(__name__)
        self.app.config.update(TESTING=True, WORKBENCH_SPEECH_TOKEN="synthetic-bridge")

        @self.app.before_request
        def auth():
            g.member = self.p

        @self.app.errorhandler(LiveError)
        def err(x):
            return {"error": str(x)}, x.status

        install(self.app, self.wb, init)

        def projection(actor, mid):
            return deepcopy(self.docs[mid])

        self.s = register_obsidian(self.app, self.wb, projection)
        self.addCleanup(self.s.close)
        self.c = self.app.test_client()
        self.root = root / "合成库"
        self.root.mkdir()
        (self.root / ".obsidian").mkdir()
        for k in ("人物", "归档", "会务", "权限外"):
            (self.root / k).mkdir()
        self.v = self.s.select(self.p, str(self.root))["id"]
        self.config(
            enabled=True,
            outputs=["minutes", "knowledge"],
            folder="会务",
            match_folders=["人物", "归档", "会务"],
            ack_local_visibility=True,
        )
        for mid in ("a", "b", "c", "d"):
            self.meeting(mid)

    def config(self, **v):
        return self.s.configure(self.p, self.v, {**v, "expected_epoch": self.epoch()})

    def epoch(self):
        return self.s.list(self.p)["vaults"][0]["epoch"]

    def meeting(self, mid):
        with self.store.transaction() as db:
            self.store._put(
                db,
                "wb_meeting",
                mid,
                {
                    "id": mid,
                    "project_id": self.p["project_id"],
                    "title": "试点 " + mid,
                    "state": "ended",
                    "created_at": 123.0,
                },
            )
            self.store._put(
                db,
                "wb_segment",
                mid + ":seg-" + mid,
                {"id": "seg-" + mid, "meeting_id": mid, "revision": 1},
            )
        self.docs[mid] = {
            "title": "试点 " + mid,
            "complete": True,
            "revision": 1,
            "sections": {"principle": [fact(mid)]},
        }

    def base(self, mid):
        return "/live/v2/meetings/" + mid + "/vaults/" + self.v

    def read(self, mid):
        out = self.c.get(self.base(mid) + "/knowledge")
        self.assertEqual(out.status_code, 200, out.json)
        return out.json

    def decide(self, mid, action="accept", select=None, scope=None, token=None):
        view = self.read(mid)
        i = view["items"][0]
        payload = {
            "action": action,
            "expected_revision": view["revision"],
            "decision_token": token or i["decision_token"],
        }
        if select is not None:
            payload["target_ids"] = select
        if scope is not None:
            payload["scope"] = scope
        return self.c.post(self.base(mid) + "/knowledge/" + i["id"], json=payload)

    def candidate(self, mid, key):
        o = self.c.post("/live/v2/vaults/" + self.v + "/entities", json={"query": key})
        self.assertEqual(o.status_code, 200, o.json)
        return o.json

    def local_manifest(self):
        return {
            str(f.relative_to(self.root)): f.read_bytes()
            for f in self.root.rglob("*.md")
        }

    def test_knowledge_same_fact_two_meetings_one_series_can_survive_delete(self):
        first = self.decide("a")
        self.assertEqual(first.status_code, 200, first.json)
        page_a = self.root / first.json["artifact"]["path"]
        page_a.write_text(page_a.read_text() + "\n我的手写内容。")
        retained = page_a.read_bytes()
        second = self.decide("b")
        self.assertEqual(second.status_code, 200, second.json)
        self.assertEqual(first.json["group_id"], second.json["group_id"])
        self.assertEqual(second.json["source_count"], 2)
        self.assertEqual(second.json["artifact"]["rev"], 2)
        page_b = self.root / second.json["artifact"]["path"]
        self.assertIn("试点 a", page_b.read_text())
        self.assertIn("试点 b", page_b.read_text())
        self.assertEqual(page_a.read_bytes(), retained)
        oldref = opaque(self.v, "a", "seg-a", 1, "source")
        route = "/live/v2/vaults/resolve-link"

        def resolve(mid):
            return self.c.post(
                route,
                headers={"X-ZSJH-Speech-Token": "synthetic-bridge"},
                json={
                    "meeting": opaque(self.v, mid, "meeting"),
                    "anchor": opaque(self.v, mid, "seg-" + mid, 1, "source"),
                },
            )

        self.assertEqual(resolve("a").json["segment_id"], "seg-a")
        self.assertEqual(resolve("b").json["segment_id"], "seg-b")
        before = self.local_manifest()
        self.assertEqual(self.decide("b").json["artifact"]["state"], "unchanged")
        self.assertEqual(self.local_manifest(), before)
        with self.store.transaction() as db:
            self.s.forget_meeting(db, "a", self.p["project_id"])
            db.execute("DELETE FROM records WHERE kind='wb_meeting' AND id='a'")
        groups = self.read("b")["groups"]
        self.assertEqual(len(groups), 1)
        self.assertEqual([x["meeting_id"] for x in groups[0]["sources"]], ["b"])
        self.assertEqual(self.local_manifest(), before)
        self.assertNotEqual(resolve("a").status_code, 200)
        next_ver = self.decide("b")
        self.assertEqual(next_ver.status_code, 200, next_ver.json)
        self.assertEqual(next_ver.json["artifact"]["rev"], 3)
        contents = (self.root / next_ver.json["artifact"]["path"]).read_text()
        self.assertNotIn(oldref, contents)
        self.assertIn("试点 b", contents)
        self.assertEqual(page_a.read_bytes(), retained)

    def test_conflict_and_scope_decisions_are_explicit_and_persist(self):
        self.assertEqual(self.decide("a").status_code, 200)
        self.docs["b"]["sections"]["principle"] = [fact("b", text="试点禁止双签")]
        self.assertEqual(self.decide("b").status_code, 409)
        v = self.read("b")["items"][0]
        self.assertEqual([x["relation"] for x in v["previous"]], ["conflict"])
        self.assertEqual(self.decide("b", "replace", ["other"]).status_code, 409)
        ids = [x["id"] for x in v["previous"]]
        kept = self.decide("b", "keep", ids)
        self.assertEqual(kept.status_code, 200, kept.json)
        self.assertEqual(self.read("b")["items"][0]["state"], "kept")
        self.docs["c"]["sections"]["principle"] = [
            fact("c", area="乙区", text="试点禁止双签")
        ]
        c = self.read("c")["items"][0]
        ids = [x["id"] for x in c["previous"]]
        self.assertEqual(c["previous"][0]["relation"], "different_scope")
        self.assertEqual(self.decide("c", "replace", ids).status_code, 409)
        self.assertEqual(self.decide("c", "parallel", ids).status_code, 200)
        self.assertEqual(len(self.read("a")["groups"]), 2)
        self.docs["d"]["sections"]["principle"] = [fact("d", text="期初试点另行复核")]
        d = self.read("d")["items"][0]
        ids = [x["id"] for x in d["previous"]]
        self.assertEqual(
            self.decide("d", "restrict", ids, scope="甲区").status_code, 400
        )
        self.assertEqual(
            self.decide("d", "restrict", ids, scope="甲区首次试点前 30 天").status_code,
            200,
        )
        self.assertEqual(len(self.read("b")["groups"]), 3)
        self.s.exclude(self.p, "a", self.v, True)
        self.assertNotIn(
            "a",
            [s["meeting_id"] for g in self.read("b")["groups"] for s in g["sources"]],
        )
        self.assertEqual(self.c.get(self.base("a") + "/knowledge").status_code, 403)

    def test_accept_replacement_stale_form_and_reject_are_safe(self):
        self.decide("a")
        self.docs["b"]["sections"]["principle"] = [fact("b", text="试点以一次签核为准")]
        view = self.read("b")["items"][0]
        ids = [r["id"] for r in view["previous"]]
        self.assertEqual(
            self.decide("b", "replace", ids, token="stale").status_code, 409
        )
        got = self.decide("b", "replace", ids)
        self.assertEqual(got.status_code, 200, got.json)
        self.assertEqual(self.read("a")["items"][0]["state"], "superseded")
        self.assertEqual(self.decide("a").json["state"], "superseded")
        self.assertEqual(len(self.read("c")["groups"]), 1)
        rejected = self.decide("c", "reject")
        self.assertEqual(rejected.json["state"], "rejected")
        from live.obsidian_knowledge import Knowledge

        reopened = Knowledge(self.s).list(self.p, "c", self.v)
        self.assertEqual(reopened["items"][0]["state"], "rejected")
        self.assertEqual(
            [row["body"] for row in reopened["groups"]], ["试点以一次签核为准"]
        )

    def test_moved_entity_is_not_guessed_reuse_requires_per_meeting_selection(self):
        f = self.root / "人物" / "赵.md"
        f.write_text('---\naliases: ["负责人赵"]\n---\n手写。')
        orig = f.read_bytes()
        routes = self.base("a") + "/bindings"
        hit = self.candidate("a", "负责人赵")["candidates"][0]
        bound = self.c.post(
            routes,
            json={
                "query": "负责人赵",
                "candidate": hit["candidate"],
                "scope": "reusable",
                "expected_epoch": self.epoch(),
            },
        )
        self.assertEqual(bound.status_code, 200, bound.json)
        rid = bound.json["id"]
        scope = self.c.get(self.base("b") + "/bindings").json
        self.assertFalse(scope["items"])
        self.assertEqual(scope["reusable"][0]["id"], rid)
        active = self.c.post(
            self.base("b") + "/bindings/" + rid + "/apply",
            json={"expected_epoch": self.epoch()},
        )
        self.assertTrue(active.json["active"], active.json)
        moved = self.root / "归档" / "赵.md"
        f.rename(moved)
        f.write_text('---\naliases: ["负责人赵"]\n---\n同名人。')
        self.assertFalse(self.c.get(routes).json["items"][0]["active"])
        cs = self.candidate("a", "负责人赵")["candidates"]
        self.assertEqual(len(cs), 2)

        def rebind(path):
            return self.c.post(
                routes + "/" + rid + "/rebind",
                json={
                    "query": "负责人赵",
                    "candidate": next(x for x in cs if x["path"] == path)["candidate"],
                    "confirmed": True,
                    "expected_epoch": self.epoch(),
                },
            )

        self.assertEqual(rebind("人物/赵.md").status_code, 409)
        self.assertEqual(rebind("归档/赵.md").status_code, 200)
        self.assertEqual(moved.read_bytes(), orig)
        self.assertFalse(
            self.c.get(self.base("b") + "/bindings").json["items"][0]["active"]
        )
        moved.rename(self.root / "权限外" / "赵.md")
        self.assertFalse(self.c.get(routes).json["items"][0]["active"])

    def test_history_grouped_versions_and_specific_move_without_file_write(self):
        def export(mid):
            return self.s.export(
                self.p,
                mid,
                {"vault_id": self.v, "mode": "publish", "kinds": ["minutes"]},
            )["items"][0]

        a1 = export("a")
        self.docs["a"]["title"] = "试点 a 的新纪要"
        self.docs["a"]["revision"] = 2
        a2 = export("a")
        self.assertGreater(a2["rev"], a1["rev"])
        get = self.c.get(self.base("b") + "/history?query=试点")
        self.assertEqual(len(get.json["candidates"]), 1, get.json)
        h = get.json["candidates"][0]
        self.assertEqual(h["path"], a2["path"])
        b = self.c.post(
            self.base("b") + "/history",
            json={
                "candidate": h["candidate"],
                "relation": "corrects",
                "expected_epoch": self.epoch(),
            },
        )
        self.assertEqual(b.status_code, 200, b.json)
        item = export("b")
        page = self.root / item["path"]
        self.assertIn("修正1:", page.read_text())
        moved = self.root / "归档" / "新名字.md"
        orig = self.root / a2["path"]
        raw = orig.read_bytes()
        orig.rename(moved)
        relocate = self.base("a") + "/exports/" + a2["id"] + "/relocation"
        opts = self.c.get(relocate).json
        self.assertEqual(opts["candidates"][0]["path"], "归档/新名字.md")
        payload = {
            "confirmed": True,
            "expected_epoch": opts["epoch"],
            "candidate": opts["candidates"][0]["candidate"],
        }
        duplicate = self.root / "人物" / "副本.md"
        duplicate.write_bytes(raw)
        self.assertEqual(self.c.post(relocate, json=payload).status_code, 409)
        duplicate.unlink()
        moved.write_bytes(raw + b"\nhandwritten")
        self.assertEqual(self.c.post(relocate, json=payload).status_code, 409)
        payload["confirm_edits"] = True
        ok = self.c.post(relocate, json=payload)
        self.assertEqual(ok.status_code, 200, ok.json)
        self.assertEqual(moved.read_bytes(), raw + b"\nhandwritten")
        self.assertFalse(orig.exists())
        self.s.exclude(self.p, "a", self.v, True)
        self.assertEqual(
            self.c.get(self.base("b") + "/history?query=试点").json["candidates"], []
        )
        self.assertEqual(self.c.get(self.base("b") + "/bindings").json["items"], [])

    def test_task_revision_requires_confirmed_anchor_and_never_copies_checkbox(self):
        def ver(n, actions):
            self.docs["a"].update(revision=n, sections={"actions": actions})
            item = self.s.export(
                self.p,
                "a",
                {"vault_id": self.v, "mode": "publish", "kinds": ["minutes"]},
            )["items"][0]
            return self.root / item["path"]

        first = ver(1, [{"id": "orig", "text": "首次提交"}])
        self.assertEqual(first.read_text().count("- [ ] "), 1)
        first.write_text(
            first.read_text().replace("- [ ] ", "- [x] ") + "\n手写不可变哨兵。"
        )
        first_bytes = first.read_bytes()
        maybe = ver(
            2,
            [
                {"id": "orig", "text": "拆合后待核", "requires_rebind": True},
                {"id": "unknown", "text": "无旧锚待核", "requires_rebind": True},
            ],
        ).read_text()
        self.assertEqual(maybe.count("- [ ] "), 0)
        self.assertEqual(maybe.count("工作承接待确认"), 2)
        self.assertIn("原任务位置（关系待确认）", maybe)
        third = ver(
            3,
            [
                {"id": "child", "text": "有前任", "task_anchor_fid": "orig"},
                {"id": "child2", "text": "无前任", "task_anchor_fid": "lost"},
                {"id": "new", "text": "独立新行", "requires_rebind": False},
            ],
        ).read_text()
        self.assertEqual(third.count("- [ ] "), 1)
        self.assertIn("- [ ] 独立新行", third)
        self.assertIn("经核对的原任务位置", third)
        self.assertIn("原位置不可用，请重新绑定", third)
        self.assertNotIn("[x]", third)
        self.assertEqual(first.read_bytes(), first_bytes)
        from live.obsidian_render import taskid

        first.write_text(
            first.read_text().replace(" ^" + taskid(self.v, "a", "orig"), "")
        )
        lost_bytes = first.read_bytes()
        lost = ver(
            4,
            [
                {
                    "id": "verified",
                    "text": "原框在库中被人删了",
                    "task_anchor_fid": "orig",
                },
                {"id": "orig", "text": "不许复活旧任务"},
            ],
        ).read_text()
        self.assertNotIn("- [ ] ", lost)
        self.assertNotIn("经核对的原任务位置", lost)
        self.assertIn("原位置不可用，请重新绑定", lost)
        self.assertIn("原任务块不可用，请重新绑定", lost)
        self.assertEqual(first.read_bytes(), lost_bytes)

    def test_prior_qualifier_differences_and_same_source_dedup(self):
        self.assertEqual(self.decide("a").status_code, 200)
        self.docs["b"]["sections"]["principle"][0]["fields"]["condition"] = (
            "仅在试运行期"
        )
        old = self.read("b")["items"][0]["previous"][0]
        self.assertEqual(old["relation"], "conflict")
        self.assertEqual(
            old["differences"],
            [{"field": "condition", "old": "双方确认", "new": "仅在试运行期"}],
        )
        self.docs["a"]["sections"]["principle"].append(fact("a", fid="separate-a"))
        v = self.read("a")
        i = next(x for x in v["items"] if x["id"] == "separate-a")
        out = self.c.post(
            self.base("a") + "/knowledge/" + i["id"],
            json={
                "action": "accept",
                "decision_token": i["decision_token"],
                "expected_revision": v["revision"],
            },
        )
        self.assertEqual(out.status_code, 200, out.json)
        src = self.read("b")["groups"][0]["sources"]
        self.assertEqual([(s["meeting_id"], s["count"]) for s in src], [("a", 1)])

    def test_deleted_source_is_not_recalled_from_old_notes_or_verbatim_copy(self):
        from unittest.mock import patch
        import sqlite3

        phrase = "缤纷浮标用于甲海域"
        healthy = "雪山灯塔用于乙方向"
        self.docs["a"].update(sections={"actions": [{"id": "floats", "text": phrase}]})
        old = self.s.export(
            self.p, "a", {"vault_id": self.v, "mode": "publish", "kinds": ["minutes"]}
        )["items"][0]
        self.config(read_folders=["人物", "会务"], purposes=["ask"])
        copy = self.root / "人物" / "独立.md"
        copy.write_text(phrase + "\n\n" + healthy)

        def hits(q):
            out = self.c.post(
                "/live/v2/vaults/" + self.v + "/search",
                json={"query": q, "purpose": "ask", "explicit": True},
            )
            self.assertEqual(out.status_code, 200, out.json)
            return [row["text"] for row in out.json["results"]]

        self.assertTrue(any(phrase in x for x in hits("缤纷浮标")))
        prior = self.local_manifest()
        with self.store.transaction() as db:
            self.s.forget_meeting(db, "a", self.p["project_id"])
            db.execute("DELETE FROM records WHERE kind='wb_meeting' AND id='a'")
        for fallback in (False, True):
            self.s.indexes.drop(self.v)
            from contextlib import nullcontext

            with (
                patch.object(
                    self.s.indexes,
                    "get",
                    side_effect=sqlite3.OperationalError("test fallback"),
                )
                if fallback
                else nullcontext()
            ):
                self.assertFalse(any(phrase in x for x in hits("缤纷浮标")))
                self.assertTrue(any(healthy in x for x in hits("雪山灯塔")))
        self.assertEqual(self.local_manifest(), prior)
        with self.store.read_transaction() as db:
            tombs = [
                r[0]
                for r in db.execute(
                    "SELECT data FROM records WHERE kind='wb_obsidian_suppression'"
                )
            ]
        self.assertTrue(tombs)
        self.assertTrue(
            all(
                phrase not in t and old["path"] not in t and "meeting_id" not in t
                for t in tombs
            )
        )

    def test_old_history_choice_does_not_silently_bind_after_a_new_publication(self):
        def export():
            return self.s.export(
                self.p,
                "a",
                {"vault_id": self.v, "mode": "publish", "kinds": ["minutes"]},
            )["items"][0]

        export()
        h = self.c.get(self.base("b") + "/history?query=试点").json["candidates"][0]
        self.docs["a"].update(revision=2, title="新会议标题")
        export()
        denied = self.c.post(
            self.base("b") + "/history",
            json={
                "candidate": h["candidate"],
                "expected_epoch": self.epoch(),
                "relation": "same_topic",
            },
        )
        self.assertEqual(denied.status_code, 409)

    def test_decisions_connections_and_suppression_survive_fresh_interpreter(self):
        import multiprocessing
        from threading import Barrier
        from concurrent.futures import ThreadPoolExecutor

        self.assertEqual(self.decide("a").status_code, 200)
        stable = self.local_manifest()
        self.docs["b"]["sections"]["principle"] = [fact("b", text="两侧各签一次")]
        i = self.read("b")["items"][0]
        ids = [r["id"] for r in i["previous"]]
        route = self.base("b") + "/knowledge/" + i["id"]
        sync = Barrier(2)

        def invoke(act):
            with self.app.test_client() as client:
                sync.wait(timeout=5)
                return client.post(
                    route,
                    json={
                        "action": act,
                        "expected_revision": 1,
                        "decision_token": i["decision_token"],
                        "target_ids": ids,
                    },
                ).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = list(pool.map(invoke, ["parallel", "replace"]))
        self.assertEqual(sorted(codes), [200, 409])
        self.assertEqual(self.decide("d", "reject").status_code, 200)
        view = self.read("d")
        old = self.local_manifest()
        ctx = multiprocessing.get_context("spawn")
        pipe = ctx.Queue()
        child = ctx.Process(
            target=reopen, args=(str(self.store.path), self.v, self.docs, pipe)
        )
        child.start()
        child.join(12)
        if child.is_alive():
            child.terminate()
            child.join(5)
            self.fail("read worker did not finish")
        self.assertEqual(child.exitcode, 0)
        actual = pipe.get(timeout=2)
        self.assertEqual(actual["items"][0]["state"], "rejected")
        self.assertEqual(
            sorted(r["id"] for r in actual["groups"]),
            sorted(r["id"] for r in view["groups"]),
        )
        self.assertEqual(self.local_manifest(), old)
        for k in stable:
            self.assertEqual(self.local_manifest()[k], stable[k])

    def test_entity_alias_fixture_50_unique_10_ambiguous_no_auto_binding(self):
        examples = []
        twins = []
        for kind in ["客户", "人员", "项目", "主题", "历史记录"]:
            for n in range(10):
                alias = f"{kind}的代称{n}"
                entity = f"{kind}条目{n}"
                rel = f"人物/{entity}.md"
                (self.root / rel).write_text(
                    f'---\naliases:\n  - "{alias}"\n---\n手写内容'
                )
                examples.append((alias, rel))
                if n < 2:
                    twins.append((alias, entity))
        for alias, path in examples:
            result = self.candidate("a", alias)
            self.assertEqual([c["path"] for c in result["candidates"]], [path])
        for alias, item in twins:
            (self.root / "归档" / (item + ".md")).write_text(
                f'---\naliases: ["{alias}"]\n---\n另一篇手写文章'
            )
            got = self.candidate("a", alias)
            self.assertEqual((got["ambiguous"], len(got["candidates"])), (True, 2))
        self.assertEqual(self.c.get(self.base("a") + "/bindings").json["items"], [])

    def test_four_knowledge_kinds_off_confirm_auto_and_amendments(self):
        import time
        from live.obsidian_knowledge import Knowledge

        variants = {
            "principle": {},
            "method": {"sequence": ["完成试验", "复核结果"]},
            "definition": {},
            "verification": {},
        }
        kn = Knowledge(self.s)
        for kind, fields in variants.items():
            with self.subTest(kind=kind):
                mid = "four-" + kind
                self.meeting(mid)
                f = fact(mid, text="只有完整条件才能确定此" + kind)
                f.update(kind=kind, topic=kind + " 合成口径")
                f["fields"].update(fields)
                if kind == "verification":
                    f["verified_sources"] = [
                        {
                            "url": "https://source.example/fixture",
                            "retrieved_at": "2026-12-10",
                            "read": True,
                        }
                    ]
                    f["fields"]["limitation"] = "仅限合成样本"
                self.docs[mid]["sections"] = {kind: [f]}
                self.config(
                    auto=True,
                    outputs=["knowledge"],
                    knowledge_modes={kind: "off"},
                    ack_local_visibility=True,
                )
                with self.store.transaction() as db:
                    m = self.store._get(db, "wb_meeting", mid)
                    m["created_at"] = time.time() + 1
                    self.store._put(db, "wb_meeting", mid, m)
                self.assertEqual(self.decide(mid).status_code, 403)
                self.config(
                    knowledge_modes={kind: "confirm"}, ack_local_visibility=True
                )
                original = deepcopy(f["source_refs"])
                f["source_refs"] = []
                self.assertFalse(self.read(mid)["items"][0]["eligible"])
                self.assertEqual(self.decide(mid).status_code, 409)
                f["source_refs"] = original
                v = self.read(mid)
                i = v["items"][0]
                with self.assertRaises(LiveError):
                    kn.decide(
                        self.p,
                        mid,
                        self.v,
                        i["id"],
                        {"action": "accept", "expected_revision": 1},
                        automatic=True,
                    )
                self.config(knowledge_modes={kind: "auto"}, ack_local_visibility=True)
                before = self.local_manifest()
                self.s.after_minutes(self.p, mid)
                after = self.local_manifest()
                self.assertEqual(len(after) - len(before), 1)
                self.assertEqual(self.read(mid)["items"][0]["state"], "accepted")
                self.s.after_minutes(self.p, mid)
                self.assertEqual(self.local_manifest(), after)
                # Fresh evidence for identical content is a human supplement proposal,
                # not permission to automatically issue an updated knowledge page.
                self.docs[mid]["revision"] = 2
                f["source_refs"].append({"segment_id": "extra-" + mid, "revision": 1})
                with self.store.transaction() as db:
                    self.store._put(
                        db,
                        "wb_segment",
                        mid + ":extra-" + mid,
                        {"id": "extra-" + mid, "meeting_id": mid, "revision": 1},
                    )
                self.s.after_minutes(self.p, mid)
                self.assertEqual(self.local_manifest(), after)
                sup = self.read(mid)["items"][0]
                self.assertEqual(sup["previous"][0]["relation"], "same")
                self.assertTrue(sup["previous"][0]["source_changed"])
                self.assertEqual(self.decide(mid).status_code, 200)
                self.docs[mid]["revision"] = 3
                f["text"] = "新版相反，必须再次核对"
                wrong = self.read(mid)["items"][0]
                self.assertEqual(wrong["state"], "conflict")
                no_auto = self.local_manifest()
                self.s.after_minutes(self.p, mid)
                self.assertEqual(self.local_manifest(), no_auto)
                self.assertEqual(
                    self.decide(
                        mid,
                        "replace",
                        [c["id"] for c in wrong["previous"] if c["relation"] != "same"],
                    ).status_code,
                    200,
                )
                for name, data in after.items():
                    self.assertEqual((self.root / name).read_bytes(), data)


def reopen(path, vid, docs, out):
    # Spawn rather than fork: do not inherit a live SQLite handle, index or Python service instance.
    from live.obsidian_knowledge import Knowledge
    from live.obsidian_vault import VaultService

    store = LiveStore(Path(path))
    try:
        wb = Workbench(store, Path(path).parent.parent / "outputs")
        app = Flask(__name__)
        app.config.update(TESTING=True)
        install(app, wb, init)
        owner = store.authenticate("fixture-owner-0")
        v = VaultService(wb, lambda p, mid: deepcopy(docs[mid]))
        out.put(Knowledge(v).list(owner, "d", vid))
    finally:
        store.close()
