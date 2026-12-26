"""FTS is only a prefilter for the literal, case-insensitive meeting search."""

import json
import tempfile
import unittest
from pathlib import Path

from live.store import LiveStore
from live.workbench import Workbench


class MeetingLiteralFTSTests(unittest.TestCase):
    def test_global_rare_query_preserves_literal_prefixes_and_pagination(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = LiveStore(root / "state.sqlite3")
        self.addCleanup(store.close)
        wb = Workbench(store, root / "meetings")
        owner = store.seed(fixture=True)["members"][0]
        # The target is long enough for FTS. The other meeting puts the
        # database just beyond the former four-times-size cutoff.
        samples = ["讨论 cafe\u0301 成本"] * 23 + [
            "预算-A\u0301 清单", "环境 B2B\u0307", "版本 12\u20e3", "处理 ＧＰＵ 配额",
            "供应商 café 价格", "协议 21 版本", "量子城项目", "试算 %_\\文档",
        ]

        def row(mid, i):
            sid = f"s{i:04d}"
            text = samples[i] if i < len(samples) else "例行更新"
            payload = {"segment_id": sid, "meeting_id": mid, "revision": 1,
                       "type": "transcript.final", "event_seq": i, "text": text}
            return "wb_segment", f"{mid}:{sid}", json.dumps(payload, ensure_ascii=False)

        with store.transaction() as db:
            for mid, count in (("target", 3001), ("other", 9004)):
                store._put(db, "wb_meeting", mid, {
                    "id": mid, "project_id": owner["project_id"], "title": mid,
                    "state": "ended", "data_scope": "synthetic", "created_at": 1770000000,
                    "permissions": {}, "recordings": [],
                })
                db.executemany("INSERT INTO records VALUES(?,?,?)", (row(mid, i) for i in range(count)))
        store.flush_dirty_segment_fts()
        for query in ("讨论 CAFE", "预算-A", "环境 B2B", "版本 12", "处理 ＧＰＵ", "供应商 café",
                      "协议 21", "量子城", "%_\\", "讨论 Cafeteria"):
            with self.subTest(query=query):
                with store.read_transaction() as db:
                    expected = [r[0] for r in db.execute(
                        """SELECT json_extract(data,'$.segment_id') FROM records
                           WHERE kind='wb_segment' AND id>='target:' AND id<'target;'
                             AND json_extract(data,'$.type')='transcript.final'
                             AND instr(lower(json_extract(data,'$.text')),lower(?))>0
                           ORDER BY json_extract(data,'$.event_seq') DESC""", (query,),
                    )]
                for offset in (0, 20):
                    result = wb.search_meeting(owner, "target", query, segment_offset=offset)
                    self.assertEqual(result["segment_total"], len(expected))
                    self.assertEqual([s["segment_id"] for s in result["segments"]], expected[offset:offset + 20])
                    self.assertEqual(result["more_segments"], len(expected) > offset + 20)
