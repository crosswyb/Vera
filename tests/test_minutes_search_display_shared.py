"""F8 regression tests for /live/v2/meetings/<mid>/minutes/search under display_shared."""

import io
import json
import tempfile
import unittest
from pathlib import Path

from live.minutes_pipeline import ScanPage, generate
from live.workbench_contracts import NewMeeting, Utterance
from tests.workbench_search_fixture import create_app


class MinutesSearchDisplaySharedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="vera-min-srch-ds-")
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
        self.addCleanup(self.wb.store.close)
        self.addCleanup(self.wb.meeting_ask.close)
        seed = self.wb.store.seed(fixture=True)
        self.owner, self.member, _, self.agent = [
            self.wb.store.authenticate(m["token"]) for m in seed["members"]
        ]
        self.mid = self.wb.create(
            self.owner,
            NewMeeting(title="星桥内部评审会", data_scope="synthetic"),
        )["id"]
        self.wb.utterance(
            self.owner,
            self.mid,
            Utterance(
                segment_id="s1",
                text="请核对机密造价底表，下周完成生产网关切换方案。",
            ),
        )
        self.wb.control(self.owner, self.mid, "end")
        self.client = self.app.test_client()
        self.base = f"/live/v2/meetings/{self.mid}"
        self.owner_h = {"Authorization": "Bearer fixture-owner-0", "Origin": "http://localhost"}

        # Attach local reference material + personal note + verified minutes containing both a `material` fact and a `decision` fact
        r_att = self.client.post(
            f"{self.base}/references",
            headers=self.owner_h,
            data={"file": (io.BytesIO("机密造价底表附件原文".encode("utf-8")), "机密造价底表_v1.txt")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_att.status_code, 201)

        r_note = self.client.put(
            f"{self.base}/personal-notes/note-priv",
            headers=self.owner_h,
            json={"expected_revision": 0, "text": "主持人私密手记：机密造价底表保留空间"},
        )
        self.assertIn(r_note.status_code, (200, 201))

        work = self.wb.summary_work(self.agent)
        self.assertIsNotNone(work)

        def model(system, data, contract, validate, **kw):
            src_mat = {"span": 1, "quote": "请核对机密造价底表"}
            src_dec = {"span": 1, "quote": "下周完成生产网关切换方案。"}
            if contract is ScanPage:
                return validate(
                    contract.model_validate(
                        {
                            "coverage": [1],
                            "claims": [
                                {
                                    "kind": "material",
                                    "text": "机密造价底表",
                                    "state": "stated",
                                    "topic": "资料",
                                    "refs": [src_mat],
                                    "fields": [],
                                },
                                {
                                    "kind": "decision",
                                    "text": "下周完成生产网关切换方案",
                                    "state": "stated",
                                    "topic": "网关",
                                    "refs": [src_dec],
                                    "fields": [],
                                },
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
                                "supported_text": "机密造价底表",
                                "supported_fields": [],
                                "verified_state": "stated",
                                "evidence": [src_mat],
                                "emphasis": False,
                            },
                            {
                                "candidate": 2,
                                "disposition": "retain",
                                "supported_text": "下周完成生产网关切换方案",
                                "supported_fields": [],
                                "verified_state": "stated",
                                "evidence": [src_dec],
                                "emphasis": True,
                            },
                        ]
                    }
                )
            )

        result = generate(model, work)
        self.wb.finish_summary(self.agent, work, result)

    def test_minutes_search_strips_materials_and_personal_and_isolates_etag_under_display_shared(self):
        # 1) Normal private owner mode (display_shared=0): `material` fact hits normally; personal note never hits
        r_norm = self.client.get(f"{self.base}/minutes/search?q=机密造价底表", headers=self.owner_h)
        self.assertEqual(r_norm.status_code, 200)
        self.assertEqual(r_norm.json["title"], "星桥内部评审会")
        self.assertEqual(r_norm.json["total"], 1)
        self.assertEqual(r_norm.json["items"][0]["kind"], "material")
        etag_norm = r_norm.headers.get("ETag")
        self.assertTrue(etag_norm)

        # Same mode + If-None-Match returns 304
        r_norm_304 = self.client.get(
            f"{self.base}/minutes/search?q=机密造价底表",
            headers={**self.owner_h, "If-None-Match": etag_norm},
        )
        self.assertEqual(r_norm_304.status_code, 304)

        # 2) Query param `?display_shared=1` with `If-None-Match: etag_norm` MUST NOT return 304,
        #    and MUST strip both `materials` and `personal` items + redact title + mark read_only=True!
        r_shared_qp = self.client.get(
            f"{self.base}/minutes/search?q=机密造价底表&display_shared=1",
            headers={**self.owner_h, "If-None-Match": etag_norm},
        )
        self.assertEqual(r_shared_qp.status_code, 200)
        etag_shared = r_shared_qp.headers.get("ETag")
        self.assertTrue(etag_shared)
        self.assertNotEqual(etag_shared, etag_norm)
        self.assertEqual(r_shared_qp.json["title"], "当前会议（共享展示）")
        self.assertTrue(r_shared_qp.json["display_shared"])
        self.assertTrue(r_shared_qp.json["read_only"])
        self.assertEqual(r_shared_qp.json["total"], 0)
        self.assertEqual(r_shared_qp.json["items"], [])
        self.assertNotIn("机密造价底表", json.dumps(r_shared_qp.json, ensure_ascii=False))
        self.assertNotIn("私密手记", json.dumps(r_shared_qp.json, ensure_ascii=False))

        # Public decision remains searchable under display_shared=1 (with redacted meeting title)
        r_pub_shared = self.client.get(
            f"{self.base}/minutes/search?q=生产网关切换&display_shared=1",
            headers=self.owner_h,
        )
        self.assertEqual(r_pub_shared.status_code, 200)
        self.assertEqual(r_pub_shared.json["title"], "当前会议（共享展示）")
        self.assertEqual(r_pub_shared.json["total"], 1)
        self.assertEqual(r_pub_shared.json["items"][0]["kind"], "decision")

        # 3) Persisted `meeting.display_shared=True` via POST /display-shared blocks `materials` even WITHOUT `?display_shared=1`!
        r_toggle_on = self.client.post(
            f"{self.base}/display-shared",
            headers=self.owner_h,
            json={"display_shared": True},
        )
        self.assertEqual(r_toggle_on.status_code, 200)

        r_persisted_shared = self.client.get(
            f"{self.base}/minutes/search?q=机密造价底表",
            headers={**self.owner_h, "If-None-Match": etag_norm},
        )
        self.assertEqual(r_persisted_shared.status_code, 200)
        self.assertEqual(r_persisted_shared.json["title"], "当前会议（共享展示）")
        self.assertEqual(r_persisted_shared.json["total"], 0)
        self.assertEqual(r_persisted_shared.json["items"], [])

        # 4) Switching back `POST /display-shared` `{display_shared: False}` (`display_shared=0`) restores `materials` hits
        #    and does NOT match the shared ETag!
        r_toggle_off = self.client.post(
            f"{self.base}/display-shared",
            headers=self.owner_h,
            json={"display_shared": False},
        )
        self.assertEqual(r_toggle_off.status_code, 200)

        r_restored = self.client.get(
            f"{self.base}/minutes/search?q=机密造价底表&display_shared=0",
            headers={**self.owner_h, "If-None-Match": etag_shared},
        )
        self.assertEqual(r_restored.status_code, 200)
        self.assertEqual(r_restored.json["title"], "星桥内部评审会")
        self.assertFalse(r_restored.json["read_only"])
        self.assertEqual(r_restored.json["total"], 1)
        self.assertEqual(r_restored.json["items"][0]["kind"], "material")


if __name__ == "__main__":
    unittest.main()
