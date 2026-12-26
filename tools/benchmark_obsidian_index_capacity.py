"""Opt-in disposable 10k x 10 KB Obsidian index capacity benchmark, zero external traffic.

Run directly with:
    VERA_OBSIDIAN_BENCHMARK=1 python tools/benchmark_obsidian_index_capacity.py
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import resource
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from live.obsidian_files import VaultFS
from live.obsidian_index import LocalIndex


@unittest.skipUnless(
    os.environ.get("VERA_OBSIDIAN_BENCHMARK") == "1",
    "explicit 100 MB / 10k synthetic fixture",
)
class VaultCapacity(unittest.TestCase):
    def test_100mb_10000_pages_100_queries(self):
        """Local index and file IO, not the full packaged app or minimum hardware."""
        with tempfile.TemporaryDirectory(
            prefix="vera-obsidian-capacity-", dir="/tmp"
        ) as tmp:
            root = Path(tmp).resolve()
            (root / ".obsidian").mkdir()
            corpus = root / "样例"
            corpus.mkdir()
            for i in range(10000):
                group = corpus / f"第{i // 200}组"
                if i % 200 == 0:
                    group.mkdir()
                question = (
                    f"区域甲{i // 200}要求试点现场复现，唯一编号 SAMPLE{i:05d}。\n"
                )
                first = question.encode()
                fill = "合成材料仅用作检索容量验证，不能当作实际会议。\n".encode() * 256
                content = (
                    first
                    + fill[: 10000 - len(first)]
                    .decode("utf-8", errors="ignore")
                    .encode()
                )
                (group / f"样例{i}.md").write_bytes(
                    content + b" " * (10000 - len(content))
                )
            idx = LocalIndex()
            self.addCleanup(idx.close)
            fs = VaultFS(root, VaultFS.identify(root))
            start = time.monotonic()
            indexed = idx.page(fs, ["样例"], {}, set(), lambda: None, "SAMPLE09999")
            cold = time.monotonic() - start
            self.assertEqual(len(indexed["results"]), 1)
            times = []
            for i in range(100):
                query = "甲" if i < 30 else f"SAMPLE{(i * 97) % 10000:05d}"
                start = time.monotonic()
                out = idx.page(fs, ["样例"], {}, set(), lambda: None, query)
                times.append(time.monotonic() - start)
                self.assertTrue(out["results"], query)
                if i < 30:
                    self.assertIsNotNone(out["next_cursor"])
            stats = {
                "scope": "in-memory index and actual APFS file IO only",
                "files": 10000,
                "bytes": 100000000,
                "cold_seconds": round(cold, 3),
                "nqueries": len(times),
                "high_frequency_single_char": 30,
                "p95_seconds": round(
                    sorted(times)[math.ceil(0.95 * len(times)) - 1], 3
                ),
                "max_s": round(max(times), 3),
                "process_maxrss": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            }
            print(json.dumps(stats))
            self.assertLessEqual(cold, 600)
            self.assertLessEqual(stats["p95_seconds"], 2)


if __name__ == "__main__":
    unittest.main()
