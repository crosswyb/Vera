import tempfile
import unittest
from pathlib import Path
from live.minutes_pipeline import generate, ScanPage
from live.store import LiveError
from live.workbench_contracts import NewMeeting, Utterance
from tests.workbench_search_fixture import create_app


class MinutesServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.app = create_app(
            self.root / "state.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {
                    "model_enabled": True,
                    "search_enabled": False,
                    "minutes_v2": True,
                },
            },
        )
        self.wb = self.app.extensions["workbench"]
        seed = self.wb.store.seed(fixture=True)
        self.owner, self.member, _, self.agent = [
            self.wb.store.authenticate(m["token"]) for m in seed["members"]
        ]
        self.mid = self.wb.create(
            self.owner, NewMeeting(title="合成", data_scope="synthetic")
        )["id"]
        self.wb.utterance(
            self.owner,
            self.mid,
            Utterance(text="你牵头，下周交方案。", segment_id="s1"),
        )
        self.wb.control(self.owner, self.mid, "end")
        self.client = self.app.test_client()
        self.base = "/live/v2/meetings/" + self.mid
        self.h = {"Authorization": "Bearer fixture-owner-0"}
        self.mh = {"Authorization": "Bearer fixture-member-1"}

    def build(self):
        work = self.wb.summary_work(self.agent)
        self.assertIsNotNone(work)
        self.assertTrue(work.get("minutes_v2_requested"))

        def model(system, data, contract, validate, **kw):
            src = {"span": 1, "quote": "你牵头，下周交方案。"}
            if contract is ScanPage:
                return validate(
                    contract.model_validate(
                        {
                            "coverage": [1],
                            "claims": [
                                {
                                    "kind": "action",
                                    "text": "下周交方案",
                                    "state": "assigned",
                                    "topic": "方案",
                                    "refs": [src],
                                    "fields": [
                                        {
                                            "field": "deliverable",
                                            "value": "交方案",
                                            "refs": [src],
                                        },
                                        {
                                            "field": "due",
                                            "value": "下周",
                                            "refs": [src],
                                        },
                                    ],
                                }
                            ],
                        }
                    )
                )
            return validate(
                contract.model_validate(
                    {
                        "verdicts": [
                            {
                                "candidate": 1,
                                "disposition": "retain",
                                "supported_text": "交方案",
                                "supported_fields": ["deliverable", "due"],
                                "verified_state": "assigned",
                                "evidence": [src],
                                "emphasis": True,
                            }
                        ]
                    }
                )
            )

        result = generate(model, work)
        self.wb.finish_summary(self.agent, work, result)
        return work

    def get(self, path):
        resp = self.client.get(self.base + path, headers=self.h)
        self.assertEqual(resp.status_code, 200, resp.data)
        return resp.json

    def test_automatic_completion_readers_private_notes_and_revision(self):
        self.build()
        obj = self.get("/minutes?section=actions")
        self.assertTrue(obj["complete"])
        self.assertEqual(1, obj["total"])
        self.assertEqual(obj["items"][0]["text"], "交方案")
        fid = obj["items"][0]["id"]
        result = self.client.put(
            self.base + "/personal-notes/n1",
            headers=self.h,
            json={"text": "仅本人手记", "expected_revision": 0},
        )
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(
            self.client.put(
                self.base + "/personal-notes/n1",
                headers=self.h,
                json={"text": "覆盖", "expected_revision": 0},
            ).status_code,
            409,
        )
        self.assertEqual(self.get("/personal-notes")["notes"][0]["text"], "仅本人手记")
        self.assertEqual(
            self.client.get(self.base + "/personal-notes", headers=self.mh).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(self.base + "/personal-brief", headers=self.mh).status_code,
            403,
        )
        edit = {
            "action": "confirm",
            "key": "one",
            "expected_revision": obj["revision"],
            "fact_id": fid,
            "field": "lead",
            "value": "本人",
        }
        for _ in range(2):
            r = self.client.post(
                self.base + "/minutes/events", json=edit, headers=self.h
            )
            self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.get("/minutes?section=actions&filter=mine")["total"], 1)
        brief = self.get("/personal-brief")
        self.assertTrue(brief["sections"]["actions"])
        self.assertNotIn("仅本人手记", str(brief))
        self.assertEqual(
            self.client.post(
                self.base + "/minutes/events",
                json={**edit, "key": "two"},
                headers=self.h,
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(
                self.base + "/minutes/events",
                headers=self.h,
                json={
                    "action": "undo",
                    "key": "undo",
                    "expected_revision": brief["revision"],
                    "target_event": "one",
                },
            ).status_code,
            200,
        )
        self.assertEqual(self.get("/minutes?section=actions&filter=mine")["total"], 0)
        doc = self.wb.meeting_file(self.owner, self.mid, "summary")
        self.assertIn("全部工作", doc["content"])
        self.assertIn("负责人待确认", doc["content"])
        self.assertNotIn("仅本人手记", doc["content"])
        self.assertTrue(self.get("/personal-notes")["notes"][0]["text"])

    def test_restart_and_deletion_leave_no_materials(self):
        self.build()
        path = self.root / "state.sqlite3"
        app = create_app(
            path,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {"minutes_v2": True},
            },
        )
        result = app.test_client().get(
            self.base + "/minutes?section=actions", headers=self.h
        )
        self.assertTrue(result.json["complete"])
        self.client.put(
            self.base + "/personal-notes/n",
            headers=self.h,
            json={"text": "私记", "expected_revision": 0},
        )
        self.wb.delete_meeting(self.owner, self.mid, self.mid)
        self.assertNotEqual(
            200, self.client.get(self.base + "/minutes", headers=self.h).status_code
        )
        with self.wb.store.read_transaction() as db:
            for table in ("fact", "edit", "head", "note", "run", "page"):
                self.assertEqual(
                    0,
                    db.execute(
                        "SELECT count(*) FROM wb_minutes_" + table + " WHERE mid=?",
                        (self.mid,),
                    ).fetchone()[0],
                )

    def test_revoke_before_commit_does_not_publish(self):
        w = self.wb.summary_work(self.agent)
        self.assertTrue(w)
        self.wb.permissions(
            self.owner,
            self.mid,
            __import__(
                "live.workbench_contracts", fromlist=["MeetingPermissions"]
            ).MeetingPermissions(),
        )
        with self.assertRaises(LiveError):
            self.wb.finish_summary(
                self.agent,
                w,
                {
                    "minutes_v2": True,
                    "facts": [],
                    "coverage": {"expected": 1, "review": 1, "extract": 1},
                },
            )
        self.assertFalse(self.get("/minutes")["complete"])

    def test_personal_note_tombstone_private_and_unsent(self):
        path = self.base + "/personal-notes/temporary"
        self.assertEqual(
            200,
            self.client.put(
                path,
                headers=self.h,
                json={"text": "稍后删除的合成手记", "expected_revision": 0},
            ).status_code,
        )
        self.assertEqual(
            403,
            self.client.delete(
                path, headers=self.mh, json={"expected_revision": 1}
            ).status_code,
        )
        self.assertEqual(
            409,
            self.client.delete(
                path, headers=self.h, json={"expected_revision": 0}
            ).status_code,
        )
        self.assertEqual(
            200,
            self.client.delete(
                path, headers=self.h, json={"expected_revision": 1}
            ).status_code,
        )
        self.assertFalse(self.get("/personal-notes")["notes"])
        for rev in (0, 1, 2):
            self.assertEqual(
                409,
                self.client.put(
                    path,
                    headers=self.h,
                    json={"text": "过期草稿", "expected_revision": rev},
                ).status_code,
            )

    def test_sqlite_backup_replaced_after_note_deletion_is_quarantined(self):
        import sqlite3

        self.build()
        path = self.base + "/personal-notes/temporary"
        self.client.put(
            path,
            headers=self.h,
            json={"text": "已撤回的合成手记", "expected_revision": 0},
        )
        stable = self.root / "state.sqlite3"
        historical = self.root / "saved.sqlite3"
        with sqlite3.connect(stable) as cur, sqlite3.connect(historical) as dst:
            cur.backup(dst)
        self.assertEqual(
            200,
            self.client.delete(
                path, headers=self.h, json={"expected_revision": 1}
            ).status_code,
        )
        self.wb.store.close()
        with sqlite3.connect(historical) as old, sqlite3.connect(stable) as current:
            old.backup(current)
        app = create_app(
            stable,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {"minutes_v2": True},
            },
        )
        response = app.test_client().get(self.base + "/personal-notes", headers=self.h)
        self.assertEqual(409, response.status_code, response.data)
        self.assertNotIn("已撤回的合成手记", str(response.json))

    def test_source_edit_must_name_exact_source_index(self):
        self.build()
        obj = self.get("/minutes?section=actions")
        fid = obj["items"][0]["id"]
        ev = {
            "key": "a1",
            "action": "confirm",
            "expected_revision": obj["revision"],
            "fact_id": fid,
            "field": "speaker",
            "value": "本人",
        }
        self.assertEqual(
            400,
            self.client.post(
                self.base + "/minutes/events", headers=self.h, json=ev
            ).status_code,
        )
        self.assertEqual(
            400,
            self.client.post(
                self.base + "/minutes/events",
                headers=self.h,
                json={**ev, "source_index": 2},
            ).status_code,
        )
        self.assertEqual(
            200,
            self.client.post(
                self.base + "/minutes/events",
                headers=self.h,
                json={**ev, "source_index": 0},
            ).status_code,
        )
        self.assertEqual(0, self.get("/minutes?section=actions&filter=mine")["total"])
        self.assertEqual(
            "本人",
            self.get("/minutes?section=actions")["items"][0]["source_refs"][0][
                "confirmed_speaker"
            ],
        )

    def test_cross_section_local_search_deduplicated_and_no_private_note(self):
        self.build()
        self.client.put(
            self.base + "/personal-notes/n",
            headers=self.h,
            json={"text": "独一私记", "expected_revision": 0},
        )
        matched = self.client.get(
            self.base + "/minutes/search", headers=self.h, query_string={"q": "下周"}
        )
        self.assertEqual(200, matched.status_code, matched.data)
        self.assertEqual(1, matched.json["total"])
        self.assertTrue(matched.json["items"][0]["display_text"])
        self.assertEqual(
            0,
            self.client.get(
                self.base + "/minutes/search",
                headers=self.h,
                query_string={"q": "独一私记"},
            ).json["total"],
        )

    def test_generation_rollback_keeps_current_revision_read_only(self):
        self.build()
        other = create_app(
            self.root / "state.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_CAPABILITIES": {"minutes_v2": False},
            },
        )
        response = other.test_client().get(
            self.base + "/minutes?section=actions", headers=self.h
        )
        self.assertEqual(200, response.status_code, response.data)
        self.assertTrue(response.json["read_only"])
        self.assertEqual(1, response.json["total"])
        self.assertEqual(
            404,
            other.test_client()
            .post(self.base + "/minutes/runs", headers=self.h, json={})
            .status_code,
        )
        with self.assertRaises(LiveError):
            other.extensions["workbench"].retry_summary(
                self.owner, self.mid, regenerate=True
            )

    def test_regeneration_carries_then_undoes_owner_confirmation(self):
        self.build()
        first = self.get("/minutes?section=actions")
        fid = first["items"][0]["id"]
        edit = {
            "key": "assign",
            "action": "confirm",
            "expected_revision": first["revision"],
            "fact_id": fid,
            "field": "lead",
            "value": "本人",
        }
        self.assertEqual(
            200,
            self.client.post(
                self.base + "/minutes/events", json=edit, headers=self.h
            ).status_code,
        )
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True)
        self.build()
        second = self.get("/minutes?section=actions&filter=mine")
        self.assertEqual(1, second["total"])
        same = second["items"][0]
        self.assertEqual(fid, same["id"])
        target = same["revisions"][-1]["id"]
        self.assertNotEqual("assign", target)
        res = self.client.post(
            self.base + "/minutes/events",
            headers=self.h,
            json={
                "action": "undo",
                "key": "undo-second",
                "expected_revision": second["revision"],
                "target_event": target,
            },
        )
        self.assertEqual(200, res.status_code, res.data)
        self.wb.retry_summary(self.owner, self.mid, regenerate=True, v2=True)
        self.build()
        self.assertEqual(0, self.get("/minutes?section=actions&filter=mine")["total"])

    def test_local_attachment_preview_is_separate_from_shareable_projection(self):
        from io import BytesIO

        self.build()
        sent = self.client.post(
            self.base + "/references",
            headers=self.h,
            data={"file": (BytesIO("合成片段只在阅读器显示".encode()), "本机纸条.txt")},
        )
        self.assertEqual(201, sent.status_code, sent.data)
        loc = self.get("/minutes?section=materials")["items"][-1]["document_locator"]
        path = "/references/" + loc["doc_id"] + "/chunks/" + loc["chunk_id"]
        self.assertIn("合成片段", str(self.get(path)))
        self.assertNotIn(
            "本机纸条",
            str(
                self.client.get(
                    self.base + "/minutes?section=materials", headers=self.mh
                ).json
            ),
        )
        self.assertNotEqual(
            200, self.client.get(self.base + path, headers=self.mh).status_code
        )
        self.assertEqual(0, self.get("/minutes/search?q=本机纸条")["total"])
        self.assertNotIn(
            "本机纸条", self.wb.meeting_file(self.owner, self.mid, "summary")["content"]
        )
        self.assertEqual(
            200,
            self.client.delete(
                self.base + "/references/" + loc["doc_id"], headers=self.h, json={}
            ).status_code,
        )
        self.assertNotEqual(
            200, self.client.get(self.base + path, headers=self.h).status_code
        )
        self.assertNotIn("本机纸条", str(self.get("/minutes?section=materials")))
