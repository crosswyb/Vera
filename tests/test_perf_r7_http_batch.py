"""50WH Round-7 PR #1 comprehensive regression, parity, security & 4-harsh-condition tests.

Covers all 6 optimizations in R7-PR-1:
1. live_api.py: Packaged /static/* Cache-Control + bounded pre-gzip cache
2. live_api.py: Bounded ETag _GzipResponseCache with exact byte verification
3. live/minutes_service.py + live/meeting_archive.py + live/workbench_api.py:
   Singleflight make_projection + ETag 304 on GET /files/summary
4. live/meeting_ask.py + live/meeting_ask_evidence.py:
   Batched wb_segment lookup & shared context in get_session
5. live/claim_audit.py + live/speaker_audit_binding.py + live/workbench.py + live/workbench_api.py:
   Batched wb_segment + range-scan bindings + ETag 304 on GET /claim-audit
6. live/claim_audit.py:
   Bounded concurrent discovery across MAX_WINDOWS=4 with contextvars, cancellation, deterministic merge

100% synthetic anonymized fixtures; never touches real user directories or keychains.
"""
from __future__ import annotations

import contextvars
import copy
import gzip
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from flask import Response

import live_api
from live.claim_audit import (
    CLAIM_AUDIT_RECORD,
    DISCOVERY_MAX_WORKERS,
    build_audit_windows,
    hydrate_claim_audit_document,
    run_claim_audit_pipeline,
)
from live.failure_diagnostics import RequestOutcomeUnknown
from live.meeting_ask import SESSION_KIND, TURN_KIND
from live.minutes_service import _MinutesQueryCache, init as minutes_init, make_projection, snapshot
from live.model_budget import ModelBudgetExhausted
from live.model_transport import ModelHTTPError
from live.speaker_audit_binding import AuditBindingRequest, SpeakerAuditBinding, neutral_audit_projection
from live.artifact_writer import digest
from live.store import LiveError, encode
from live import summary_revision_export as rev_export
from live.workbench_contracts import NewMeeting, TranscriptCorrection, Utterance
from live_api import _GzipResponseCache, _StaticGzipCache
from tests.workbench_search_fixture import create_app
from tests import test_speaker_confirmed_evidence as spk_harness


def _count_read_sql(store, fn):
    count = 0
    orig_read = store.read_transaction

    class _TracingCtx:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            db = self._inner.__enter__()
            self._db = db

            def _trace(_sql):
                nonlocal count
                count += 1

            db.set_trace_callback(_trace)
            return db

        def __exit__(self, *exc):
            self._db.set_trace_callback(None)
            return self._inner.__exit__(*exc)

    with patch.object(store, "read_transaction", side_effect=lambda *a, **kw: _TracingCtx(orig_read(*a, **kw))):
        res = fn()
    return res, count


def _seed_v2_minutes(wb, owner, mid, *, seg_count=40, fact_count=12):
    for i in range(seg_count):
        wb.utterance(
            owner,
            mid,
            Utterance(
                segment_id=f"ms-{i:04d}",
                text=f"第{i}条合成发言：我来负责完成星桥网关模块{i}压测与报告交付。",
            ),
        )
    wb.control(owner, mid, "end")
    with wb.store.transaction() as db:
        minutes_init(db)
        m = wb.store._get(db, "wb_meeting", mid)
        segs, _, cur_digest = snapshot(wb, db, m)
        run_id = "run-r7-1"
        pid = m["project_id"]
        db.execute(
            "INSERT INTO wb_minutes_run VALUES(?,?,?,?,?,?)",
            (pid, mid, run_id, cur_digest, encode({"complete": True, "segments": len(segs)}), time.time()),
        )
        for i in range(fact_count):
            seg = segs[i % len(segs)]
            fact = {
                "id": f"f-{i:04d}",
                "kind": "action" if i % 2 == 0 else "decision",
                "topic": f"议题{i}",
                "text": f"完成星桥网关模块{i}压测验收",
                "status": "stated",
                "emphasized": i < 3,
                "mentions": 1,
                "fields": {"deliverable": f"模块{i}"},
                "roles": {},
                "field_sources": {},
                "source_refs": [{
                    "segment_id": seg["id"],
                    "revision": seg["revision"],
                    "start": 0,
                    "end": len(seg["text"]),
                    "quote": seg["text"],
                    "source": seg.get("source", "microphone"),
                    "start_ms": seg.get("audio_start_ms", 0),
                    "end_ms": seg.get("audio_end_ms", 1000),
                    "relation": "direct",
                    "epoch": seg.get("capture_epoch", "ep1"),
                    "disputed": False,
                }],
            }
            db.execute(
                "INSERT INTO wb_minutes_fact VALUES(?,?,?,?,?,?)",
                (pid, mid, run_id, fact["id"], i, encode(fact)),
            )
        db.execute(
            "INSERT INTO wb_minutes_head VALUES(?,?,?,?) "
            "ON CONFLICT(project,mid) DO UPDATE SET run=excluded.run,rev=excluded.rev",
            (pid, mid, run_id, 1),
        )
        m.setdefault("base_files", {})["minutes_v2"] = {"state": "saved", "path": "03-会议纪要-阅读版.md"}
        m.setdefault("summary", {})["state"] = "completed"
        wb.store._put(db, "wb_meeting", mid, m)
    return segs


class Opt1StaticCacheAndPreGzipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.static_dir = self.root / "static"
        (self.static_dir / "app" / "chunks").mkdir(parents=True)
        (self.static_dir / "app" / "assets").mkdir(parents=True)
        (self.static_dir / "assets").mkdir(parents=True)
        self.js_text = ("export const synth = '星桥网关前端合成测试包';\n" * 400).encode("utf-8")
        self.css_text = (".panel { color: #0d48ce; padding: 12px; }\n" * 300).encode("utf-8")
        self.chunk_text = ("export function chunkFn(){ return 'hashed-chunk'; }\n" * 200).encode("utf-8")
        self.svg_text = ("<svg xmlns='http://www.w3.org/2000/svg'><rect width='10' height='10'/></svg>\n" * 80).encode("utf-8")
        self.png_bytes = b"\x89PNG\r\n\x1a\n" + (b"\x00\x01\x02\x03" * 800)
        self.woff2_bytes = b"wOF2" + (b"\xaa\xbb\xcc\xdd" * 800)

        (self.static_dir / "app" / "workbench.js").write_bytes(self.js_text)
        (self.static_dir / "app" / "workbench.css").write_bytes(self.css_text)
        (self.static_dir / "app" / "chunks" / "runtime-B2njjvUO.js").write_bytes(self.chunk_text)
        (self.static_dir / "app" / "assets" / "logo-deadbeef.svg").write_bytes(self.svg_text)
        (self.static_dir / "app" / "assets" / "font-a1b2c3d4.woff2").write_bytes(self.woff2_bytes)
        (self.static_dir / "assets" / "banner-20261226.svg").write_bytes(self.svg_text)
        (self.static_dir / "vera-icon.png").write_bytes(self.png_bytes)

        # Outside file + symlink escape attempt
        self.secret_file = self.root / "secret_outside.txt"
        self.secret_file.write_text("TOP_SECRET_SYNTH_DATA" * 200, encoding="utf-8")
        (self.static_dir / "escape_link.txt").symlink_to(self.secret_file)

        self.app = create_app(self.root / "state.sqlite3", {
            "TESTING": True,
            "WORKBENCH_ROOT": self.root / "meetings",
        })
        self.app.static_folder = str(self.static_dir)
        self.wb = self.app.extensions["workbench"]
        seed = self.wb.store.seed(fixture=True)
        self.owner_h = {"Authorization": f"Bearer {seed['members'][0]['token']}"}
        self.client = self.app.test_client()

    def test_cache_control_tiers_pre_gzip_304_head_range_and_invalidation(self):
        # 1. Hashed chunk gets immutable + gzip + Vary + weak ETag
        r_chunk = self.client.get("/static/app/chunks/runtime-B2njjvUO.js", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r_chunk.status_code, 200)
        self.assertEqual(r_chunk.headers.get("Cache-Control"), "public, max-age=31536000, immutable")
        self.assertEqual(r_chunk.headers.get("Content-Encoding"), "gzip")
        self.assertIn("Accept-Encoding", r_chunk.headers.get("Vary", ""))
        self.assertTrue(r_chunk.headers.get("ETag", "").startswith('W/"st:'))
        self.assertEqual(gzip.decompress(r_chunk.data), self.chunk_text)

        # Hashed SVG in /static/app/assets/ gets immutable + gzip
        r_svg = self.client.get("/static/app/assets/logo-deadbeef.svg", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r_svg.status_code, 200)
        self.assertEqual(r_svg.headers.get("Cache-Control"), "public, max-age=31536000, immutable")
        self.assertEqual(r_svg.headers.get("Content-Encoding"), "gzip")
        self.assertEqual(gzip.decompress(r_svg.data), self.svg_text)

        # Unhashed top-level /static/assets/ file MUST NOT falsely get immutable!
        r_top_asset = self.client.get("/static/assets/banner-20261226.svg", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r_top_asset.status_code, 200)
        self.assertEqual(r_top_asset.headers.get("Cache-Control"), "public, max-age=0, must-revalidate")
        self.assertEqual(gzip.decompress(r_top_asset.data), self.svg_text)

        # Already-compressed .woff2 and .png MUST NOT be gzipped
        with self.client.get("/static/app/assets/font-a1b2c3d4.woff2", headers={"Accept-Encoding": "gzip"}) as r_woff2:
            self.assertEqual(r_woff2.status_code, 200)
            self.assertEqual(r_woff2.headers.get("Cache-Control"), "public, max-age=31536000, immutable")
            self.assertNotIn("Content-Encoding", r_woff2.headers)
            self.assertEqual(r_woff2.data, self.woff2_bytes)

        with self.client.get("/static/vera-icon.png", headers={"Accept-Encoding": "gzip"}) as r_png:
            self.assertEqual(r_png.status_code, 200)
            self.assertEqual(r_png.headers.get("Cache-Control"), "public, max-age=0, must-revalidate")
            self.assertNotIn("Content-Encoding", r_png.headers)
            self.assertEqual(r_png.data, self.png_bytes)

        # 2. Non-hashed workbench.js gets must-revalidate, caches pre-gzip once (0 re-compress on warm hit)
        compress_calls = 0
        orig_compress = live_api.gzip.compress

        def counted_compress(*a, **kw):
            nonlocal compress_calls
            compress_calls += 1
            return orig_compress(*a, **kw)

        with patch.object(live_api.gzip, "compress", side_effect=counted_compress):
            r_js1 = self.client.get("/static/app/workbench.js", headers={"Accept-Encoding": "gzip"})
            r_js2 = self.client.get("/static/app/workbench.js", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(compress_calls, 1)
        self.assertEqual(r_js1.headers.get("Cache-Control"), "public, max-age=0, must-revalidate")
        self.assertEqual(r_js1.data, r_js2.data)
        self.assertEqual(gzip.decompress(r_js1.data), self.js_text)
        weak_etag = r_js1.headers["ETag"]
        last_mod = r_js1.headers["Last-Modified"]

        # 3. 304 Not Modified via weak ETag, strong ETag, and If-Modified-Since
        for hdrs in (
            {"Accept-Encoding": "gzip", "If-None-Match": weak_etag},
            {"Accept-Encoding": "gzip", "If-None-Match": weak_etag[2:]},
            {"Accept-Encoding": "gzip", "If-Modified-Since": last_mod},
        ):
            r304 = self.client.get("/static/app/workbench.js", headers=hdrs)
            self.assertEqual(r304.status_code, 304, hdrs)
            self.assertEqual(len(r304.data), 0)
            self.assertEqual(r304.headers.get("Cache-Control"), "public, max-age=0, must-revalidate")

        # 4. HEAD request must NOT gzip and must return 304 on If-None-Match
        with self.client.head("/static/app/workbench.js", headers={"Accept-Encoding": "gzip"}) as r_head:
            self.assertEqual(r_head.status_code, 200)
            self.assertNotIn("Content-Encoding", r_head.headers)
            self.assertEqual(len(r_head.data), 0)
        r_head_304 = self.client.head(
            "/static/app/workbench.js",
            headers={"Accept-Encoding": "gzip", "If-None-Match": weak_etag},
        )
        self.assertEqual(r_head_304.status_code, 304)

        # 5. Range request MUST NOT be broken by pre-gzip cache (206 Partial Content)
        with self.client.get(
            "/static/app/workbench.js",
            headers={"Accept-Encoding": "gzip", "Range": "bytes=0-63"},
        ) as r_range:
            self.assertEqual(r_range.status_code, 206)
            self.assertNotIn("Content-Encoding", r_range.headers)
            self.assertEqual(r_range.data, self.js_text[:64])

        # 6. File upgrade on disk immediately busts ETag and pre-gzip cache
        updated_js = ("export const synth = 'v2升级版前端包';\n" * 420).encode("utf-8")
        js_path = self.static_dir / "app" / "workbench.js"
        js_path.write_bytes(updated_js)
        r_upgraded = self.client.get(
            "/static/app/workbench.js",
            headers={"Accept-Encoding": "gzip", "If-None-Match": weak_etag},
        )
        self.assertEqual(r_upgraded.status_code, 200)
        self.assertEqual(gzip.decompress(r_upgraded.data), updated_js)
        self.assertNotEqual(r_upgraded.headers["ETag"], weak_etag)

    def test_security_no_store_on_non_static_and_traversal_blocked(self):
        # Dynamic / HTML / API / 404 routes MUST strictly keep Cache-Control: no-store
        for path, hdrs in (
            ("/", {}),
            ("/workbench", {}),
            ("/health", {}),
            ("/live/v2/home", self.owner_h),
            ("/static/does-not-exist.js", {}),
        ):
            r = self.client.get(path, headers=hdrs)
            self.assertEqual(r.headers.get("Cache-Control"), "no-store", f"path={path} status={r.status_code}")

        # Path traversal & symlink escape MUST return 404 with no-store
        for bad_path in (
            "/static/../secret_outside.txt",
            "/static/%2e%2e/secret_outside.txt",
            "/static/escape_link.txt",
            "/static/app",
        ):
            r = self.client.get(bad_path, headers={"Accept-Encoding": "gzip"})
            self.assertEqual(r.status_code, 404, bad_path)
            self.assertEqual(r.headers.get("Cache-Control"), "no-store", bad_path)
            self.assertNotIn(b"TOP_SECRET_SYNTH_DATA", r.data)

    def test_static_range_with_if_range_etag_match_and_mismatch(self):
        # P1 regression: HEAD ETag must match If-Range in Werkzeug make_conditional -> 206 Partial Content
        with self.client.head("/static/app/workbench.js") as r_head:
            self.assertEqual(r_head.status_code, 200)
            strong_etag = r_head.headers.get("ETag", "")
            self.assertTrue(strong_etag.startswith('"st:'), strong_etag)

        with self.client.get(
            "/static/app/workbench.js",
            headers={"Range": "bytes=0-15", "If-Range": strong_etag},
        ) as r_match:
            self.assertEqual(r_match.status_code, 206)
            self.assertEqual(r_match.data, self.js_text[:16])
            self.assertEqual(r_match.headers.get("ETag"), strong_etag)
            self.assertEqual(r_match.headers.get("Content-Range"), f"bytes 0-15/{len(self.js_text)}")
            self.assertNotIn("Content-Encoding", r_match.headers)

        # Mismatched If-Range MUST return full 200 OK with the strong ETag
        with self.client.get(
            "/static/app/workbench.js",
            headers={"Range": "bytes=0-15", "If-Range": '"st:deadbeef:0:0"'},
        ) as r_miss:
            self.assertEqual(r_miss.status_code, 200)
            self.assertEqual(r_miss.data, self.js_text)
            self.assertEqual(r_miss.headers.get("ETag"), strong_etag)

        # Out-of-bounds Range returns 416 without leaking open file handle
        with self.client.get(
            "/static/app/workbench.js",
            headers={"Range": "bytes=99999999-"},
        ) as r_416:
            self.assertEqual(r_416.status_code, 416)
            self.assertEqual(r_416.headers.get("Cache-Control"), "no-store")

    def test_static_weak_if_range_never_splices_identity_bytes_into_gzip(self):
        url = "/static/app/workbench.js"
        compressed = self.client.get(url, headers={"Accept-Encoding": "gzip"})
        weak = compressed.headers["ETag"]
        self.assertTrue(weak.startswith("W/"))
        with self.client.get(url, headers={"Range": "bytes=0-15", "If-Range": weak}) as response:
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("Content-Range", response.headers)
            self.assertEqual(response.data, self.js_text)

    def test_static_same_size_in_place_refresh_preserving_mtime(self):
        url = "/static/app/workbench.js"
        headers = {"Accept-Encoding": "gzip"}
        old = self.client.get(url, headers=headers)
        path = self.static_dir / "app" / "workbench.js"
        before = path.stat()
        updated = self.js_text.replace(b"const", b"CONST")
        path.write_bytes(updated)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        response = self.client.get(url, headers={**headers, "If-None-Match": old.headers["ETag"]})
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.headers["ETag"], old.headers["ETag"])
        self.assertEqual(gzip.decompress(response.data), updated)

    def test_static_gzip_cache_bounded_memory_under_thrash(self):
        # Harsh condition: constrained device memory ceiling under cache thrash
        cache = _StaticGzipCache(maxsize=8, max_bytes=4096)
        for i in range(50):
            cache.put((f"/static/f-{i}.js", i, 1000, i), b"x" * 700)
            self.assertLessEqual(cache.entry_count, 8)
            self.assertLessEqual(cache.total_bytes, 4096)
        # Single entry > max_bytes is never stored
        cache.put(("/static/huge.js", 1, 99999, 1), b"z" * 5000)
        self.assertLessEqual(cache.total_bytes, 4096)


class Opt2GzipResponseCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.app = create_app(root / "state.sqlite3", {
            "TESTING": True,
            "WORKBENCH_ROOT": root / "meetings",
        })
        self.body_v1 = json.dumps({"v": 1, "rows": ["星桥网关压测样本数据" * 20] * 120}, ensure_ascii=False).encode("utf-8")
        # Same length as body_v1, different bytes (adversarial ETag collision!)
        self.body_v1_tampered = bytearray(self.body_v1)
        idx = self.body_v1_tampered.find(b'"v": 1')
        self.body_v1_tampered[idx + 5] = ord("2")
        self.body_v1_tampered = bytes(self.body_v1_tampered)
        assert len(self.body_v1_tampered) == len(self.body_v1)

        self.mode = {"which": "ref"}

        @self.app.get("/_test_gzip_cache")
        def _test_gzip_cache():
            which = self.mode["which"]
            if which == "ref":
                raw = self.body_v1
            elif which == "copy":
                raw = bytes(bytearray(self.body_v1))
                assert raw is not self.body_v1
            else:
                raw = self.body_v1_tampered
            resp = Response(raw, mimetype="application/json")
            resp.headers["ETag"] = '"synth-etag-fixed"'
            return resp

        self.client = self.app.test_client()

    def test_identity_hit_digest_hit_and_adversarial_etag_collision_miss(self):
        compress_calls = 0
        orig_compress = live_api.gzip.compress

        def counted_compress(*a, **kw):
            nonlocal compress_calls
            compress_calls += 1
            return orig_compress(*a, **kw)

        with patch.object(live_api.gzip, "compress", side_effect=counted_compress):
            # 1. Cold miss
            self.mode["which"] = "ref"
            r1 = self.client.get("/_test_gzip_cache", headers={"Accept-Encoding": "gzip"})
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.headers.get("Content-Encoding"), "gzip")
            self.assertEqual(r1.headers.get("ETag"), 'W/"synth-etag-fixed"')
            self.assertEqual(r1.headers.get("Cache-Control"), "no-store")
            self.assertIn("Accept-Encoding", r1.headers.get("Vary", ""))
            self.assertEqual(gzip.decompress(r1.data), self.body_v1)
            self.assertEqual(compress_calls, 1)

            # 2. Warm O(1) identity hit (same bytes object)
            r2 = self.client.get("/_test_gzip_cache", headers={"Accept-Encoding": "gzip"})
            self.assertEqual(compress_calls, 1)
            self.assertEqual(gzip.decompress(r2.data), self.body_v1)

            # 3. Warm digest hit (fresh bytes object with identical content)
            self.mode["which"] = "copy"
            r3 = self.client.get("/_test_gzip_cache", headers={"Accept-Encoding": "gzip"})
            self.assertEqual(compress_calls, 1)
            self.assertEqual(gzip.decompress(r3.data), self.body_v1)

            # 4. Adversarial ETag collision: SAME ETag + SAME byte length + DIFFERENT bytes!
            # MUST miss cache and NEVER serve stale body_v1!
            self.mode["which"] = "tampered"
            r4 = self.client.get("/_test_gzip_cache", headers={"Accept-Encoding": "gzip"})
            self.assertEqual(compress_calls, 2)
            self.assertEqual(gzip.decompress(r4.data), self.body_v1_tampered)
            self.assertEqual(json.loads(gzip.decompress(r4.data))["v"], 2)

    def test_gzip_response_cache_16mib_ceiling_under_2mib_payload_thrash(self):
        # Harsh condition: huge 2 MiB JSON payloads + constrained device memory ceiling (<= 16 MiB)
        cache = _GzipResponseCache(maxsize=32, max_bytes=16 * 1024 * 1024)
        for i in range(45):
            # 2 MiB synthetic payload per entry
            payload = (f'{{"idx":{i},"pad":"' + ("星桥网关压测" * 110_000) + '"}').encode("utf-8")
            self.assertGreater(len(payload), 1_900_000)
            gz = cache.get_or_compress(f'"etag-{i}"', payload, compresslevel=1)
            self.assertEqual(gzip.decompress(gz), payload)
            self.assertLessEqual(cache.entry_count, 32)
            self.assertLessEqual(cache.total_bytes, 16 * 1024 * 1024)


class Opt3SingleflightMinutesAndSummaryEtagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.app = create_app(self.root / "state.sqlite3", {
            "TESTING": True,
            "WORKBENCH_ROOT": self.root / "meetings",
            "WORKBENCH_CAPABILITIES": {"minutes_v2": True, "model_enabled": True},
        })
        self.wb = self.app.extensions["workbench"]
        seed = self.wb.store.seed(fixture=True)
        self.owner = self.wb.store.authenticate(seed["members"][0]["token"])
        self.member = self.wb.store.authenticate(seed["members"][1]["token"])
        self.owner_h = {"Authorization": f"Bearer {seed['members'][0]['token']}"}
        self.member_h = {"Authorization": f"Bearer {seed['members'][1]['token']}"}
        self.client = self.app.test_client()

    def test_concurrent_singleflight_both_orders_and_local_speaker_privacy_parity(self):
        import live.minutes_service as ms

        m = self.wb.create(self.owner, NewMeeting(title="单飞与隐私隔离压测会议", data_scope="synthetic"))
        mid = m["id"]
        segs = _seed_v2_minutes(self.wb, self.owner, mid, seg_count=30, fact_count=10)

        # 1. Concurrent cold /minutes (True) + /files/summary (False) runs 1 build regardless of arrival order
        for delay_target in ("summary", "minutes"):
            cache = getattr(self.wb.store, "_minutes_query_cache", None)
            if cache:
                cache.clear()
            build_calls = 0
            orig_build = ms._build_projection_from_parts

            def slow_build(*a, **kw):
                nonlocal build_calls
                build_calls += 1
                time.sleep(0.03)
                return orig_build(*a, **kw)

            def call_minutes():
                if delay_target == "minutes":
                    time.sleep(0.01)
                return self.app.test_client().get(
                    f"/live/v2/meetings/{mid}/minutes?section=focus",
                    headers=self.owner_h,
                    environ_base={"REMOTE_ADDR": "127.0.0.1"},
                )

            def call_summary():
                if delay_target == "summary":
                    time.sleep(0.01)
                return self.app.test_client().get(
                    f"/live/v2/meetings/{mid}/files/summary",
                    headers=self.owner_h,
                )

            with patch.object(ms, "_build_projection_from_parts", side_effect=slow_build):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    f1, f2 = pool.submit(call_minutes), pool.submit(call_summary)
                    r1, r2 = f1.result(), f2.result()
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(build_calls, 1, f"expected 1 singleflight build when {delay_target} delayed")

        # 2. Local speaker privacy parity: when confirmed local speakers exist (including self-acceptance!),
        #    include_local_speakers=True shows them, include_local_speakers=False MUST NOT leak them,
        #    and mutating returned dicts never pollutes cache!
        fake_speakers = {(segs[0]["id"], segs[0]["revision"]): "测试内部姓名甲"}
        cache = getattr(self.wb.store, "_minutes_query_cache", None)
        if cache:
            cache.clear()
        with patch.object(ms, "_confirmed_segment_speakers", return_value=fake_speakers):
            with self.wb.store.read_transaction(fenced=True) as db:
                mrow = self.wb.store._get(db, "wb_meeting", mid)
                proj_true = make_projection(self.wb, db, mrow, self.owner["id"], include_local_speakers=True)
                proj_false_cached = make_projection(self.wb, db, mrow, self.owner["id"], include_local_speakers=False)
                # Mutate returned dicts aggressively
                proj_true_copy = copy.deepcopy(proj_true)
                proj_true["title"] = "MUTATED_BY_CALLER"
                proj_true.pop("sections")

            # Compare cached False projection against a completely cold False projection
            if cache:
                cache.clear()
            with self.wb.store.read_transaction(fenced=True) as db:
                mrow = self.wb.store._get(db, "wb_meeting", mid)
                proj_false_cold = make_projection(self.wb, db, mrow, self.owner["id"], include_local_speakers=False)

        self.assertIn("测试内部姓名甲", json.dumps(proj_true_copy, ensure_ascii=False))
        self.assertNotIn("测试内部姓名甲", json.dumps(proj_false_cached, ensure_ascii=False))
        self.assertEqual(proj_false_cached, proj_false_cold)

    def test_singleflight_error_propagates_without_poisoning_cache(self):
        # Harsh condition: mid-flight failure propagates cleanly without poisoning cache
        import live.minutes_service as ms

        m = self.wb.create(self.owner, NewMeeting(title="单飞失败不投毒测试", data_scope="synthetic"))
        mid = m["id"]
        _seed_v2_minutes(self.wb, self.owner, mid, seg_count=10, fact_count=4)
        cache = getattr(self.wb.store, "_minutes_query_cache", None)
        if cache:
            cache.clear()

        entered = threading.Event()
        release = threading.Event()

        def failing_build(*a, **kw):
            entered.set()
            release.wait(timeout=2.0)
            raise RuntimeError("simulated transient projection failure")

        def run_proj(wait_for_entry=False):
            if wait_for_entry:
                entered.wait(timeout=2.0)
                time.sleep(0.01)
                release.set()
            with self.wb.store.read_transaction(fenced=True) as db:
                mrow = self.wb.store._get(db, "wb_meeting", mid)
                return make_projection(self.wb, db, mrow, self.owner["id"])

        with patch.object(ms, "_build_projection_from_parts", side_effect=failing_build):
            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(run_proj, False)
                f2 = pool.submit(run_proj, True)
                with self.assertRaises(RuntimeError):
                    f1.result()
                with self.assertRaises(RuntimeError):
                    f2.result()

        # Cache must NOT be poisoned: next call succeeds cleanly!
        with self.wb.store.read_transaction(fenced=True) as db:
            mrow = self.wb.store._get(db, "wb_meeting", mid)
            ok = make_projection(self.wb, db, mrow, self.owner["id"])
        self.assertEqual(ok["meeting_id"], mid)
        self.assertEqual(len(ok["sections"]["actions"]), 2)

    def test_inflight_summary_is_scoped_to_meeting_account_and_snapshot(self):
        import live.minutes_service as ms

        other = self.wb.store.seed(synthetic=True)
        other_headers = {"Authorization": "Bearer " + other["members"][0]["token"]}
        titles = ("合成会议甲", "合成会议乙")
        meetings = []
        for title in titles:
            mid = self.wb.create(self.owner, NewMeeting(title=title, data_scope="synthetic"))["id"]
            seg = _seed_v2_minutes(self.wb, self.owner, mid, seg_count=2, fact_count=2)[0]
            meetings.append((mid, seg))
        (first, seg), (second, same_id) = meetings
        self.assertEqual(seg["id"], same_id["id"])
        first_url = f"/live/v2/meetings/{first}/files/summary"
        second_url = f"/live/v2/meetings/{second}/files/summary"
        started, release = threading.Event(), threading.Event()
        compute = ms._compute_projection_core

        def pause_first(*args, **kwargs):
            if not started.is_set():
                started.set()
                self.assertTrue(release.wait(5.0))
            return compute(*args, **kwargs)

        with patch.object(ms, "_compute_projection_core", side_effect=pause_first), \
                ThreadPoolExecutor(max_workers=1) as pool:
            old = pool.submit(self.app.test_client().get, first_url, headers=self.owner_h)
            try:
                self.assertTrue(started.wait(3.0))
                other_meeting = self.client.get(second_url, headers=self.owner_h)
                self.assertIn(titles[1], other_meeting.get_json()["content"])
                self.assertNotIn(titles[0], other_meeting.get_json()["content"])
                other_headers["If-None-Match"] = other_meeting.headers["ETag"]
                self.assertEqual(self.client.get(second_url, headers=other_headers).status_code, 403)
                self.wb.correct_transcript(self.owner, first, seg["id"], TranscriptCorrection(
                    expected_revision=seg["revision"], text="合成会议甲修订后的内容。"))
                current = self.client.get(first_url, headers=self.owner_h)
                self.assertTrue(current.get_json()["basis_stale"])
                self.assertIn(titles[0], current.get_json()["content"])
            finally:
                release.set()
            previous = old.result(timeout=3)
        self.assertFalse(previous.get_json()["basis_stale"])
        self.assertNotIn("ETag", previous.headers)
        self.assertEqual(self.client.get(first_url, headers=self.owner_h).get_json(), current.get_json())

    def test_shared_summary_does_not_inherit_a_local_speaker_error(self):
        import live.minutes_service as ms

        mid = self.wb.create(self.owner, NewMeeting(title="本机姓名与共享纪要", data_scope="synthetic"))["id"]
        _seed_v2_minutes(self.wb, self.owner, mid, seg_count=2, fact_count=2)
        entered, joined = threading.Event(), threading.Event()
        flight_type = ms._ProjectionFlight

        def new_flight(*args, **kwargs):
            flight = flight_type(*args, **kwargs)
            wait = flight.event.wait

            def signal_waiter():
                joined.set()
                return wait(timeout=3.0)

            flight.event.wait = signal_waiter
            return flight

        def local_unavailable(*args, **kwargs):
            entered.set()
            self.assertTrue(joined.wait(3.0))
            raise LiveError("本机人物归属临时不可用", 409)

        base = f"/live/v2/meetings/{mid}"
        with patch.object(ms, "_ProjectionFlight", side_effect=new_flight), \
                patch.object(ms, "_confirmed_segment_speakers", side_effect=local_unavailable), \
                ThreadPoolExecutor(max_workers=1) as pool:
            owner_read = pool.submit(self.app.test_client().get, base + "/minutes?section=actions", headers=self.owner_h)
            self.assertTrue(entered.wait(3.0))
            shared = self.client.get(base + "/files/summary", headers=self.owner_h)
            self.assertEqual(owner_read.result(timeout=3).status_code, 409)
        self.assertTrue(joined.is_set())
        self.assertEqual(shared.status_code, 200)
        self.assertIn("content", shared.get_json())

    def test_local_speaker_service_change_refreshes_minutes_without_changing_shared_preview(self):
        import live.minutes_service as ms

        mid = self.wb.create(self.owner, NewMeeting(title="合成会议", data_scope="synthetic"))["id"]
        seg = _seed_v2_minutes(self.wb, self.owner, mid, seg_count=2, fact_count=2)[0]
        base = f"/live/v2/meetings/{mid}"
        url = base + "/minutes?section=actions"
        local_name = "合成本机人物"

        def local_names(*args, wb, **kwargs):
            return {(seg["id"], seg["revision"]): local_name} if wb.speaker_attribution is not None else {}

        with patch.object(self.wb, "speaker_attribution", object(), create=True), \
                patch.object(ms, "_confirmed_segment_speakers", side_effect=local_names):
            before = self.client.get(url, headers=self.owner_h)
            self.assertIn(local_name, json.dumps(before.get_json(), ensure_ascii=False))
            tag = before.headers["ETag"]
            shared = self.client.get(base + "/files/summary", headers=self.owner_h)
            self.assertNotIn(local_name, shared.get_json()["content"])
            self.wb.speaker_attribution = None
            after = self.client.get(url, headers={**self.owner_h, "If-None-Match": tag})
            self.assertEqual(after.status_code, 200)
            self.assertNotIn(local_name, json.dumps(after.get_json(), ensure_ascii=False))
            self.assertEqual(shared.get_json(), self.client.get(base + "/files/summary", headers=self.owner_h).get_json())

    def test_files_summary_etag_304_invalidation_security_and_legacy_disk_edit(self):
        # Part A: V2 summary ETag 304 + auth/fence/mutation invalidation
        m = self.wb.create(self.owner, NewMeeting(title="纪要文件ETag验证会议", data_scope="synthetic"))
        mid = m["id"]
        segs = _seed_v2_minutes(self.wb, self.owner, mid, seg_count=10, fact_count=4)

        r1 = self.client.get(f"/live/v2/meetings/{mid}/files/summary", headers={**self.owner_h, "Accept-Encoding": "gzip"})
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.headers.get("Cache-Control"), "no-store")
        etag1 = r1.headers.get("ETag")
        self.assertTrue(etag1)

        # 304 with matching ETag (including weak W/ variant)
        r304 = self.client.get(
            f"/live/v2/meetings/{mid}/files/summary",
            headers={**self.owner_h, "If-None-Match": etag1},
        )
        self.assertEqual(r304.status_code, 304)
        self.assertEqual(r304.headers.get("Cache-Control"), "no-store")
        self.assertEqual(len(r304.data), 0)

        # Security: unauthenticated MUST get 401 (NEVER 304!)
        r_unauth = self.client.get(f"/live/v2/meetings/{mid}/files/summary", headers={"If-None-Match": etag1})
        self.assertEqual(r_unauth.status_code, 401)

        # Non-owner member using owner's ETag MUST get 200 model_only (NEVER owner's 304!)
        r_member = self.client.get(
            f"/live/v2/meetings/{mid}/files/summary",
            headers={**self.member_h, "If-None-Match": etag1},
        )
        self.assertEqual(r_member.status_code, 200)
        self.assertEqual(r_member.get_json()["state"], "model_only")

        # Mutation (transcript edit) invalidates ETag immediately
        self.wb.correct_transcript(
            self.owner,
            mid,
            segs[0]["id"],
            TranscriptCorrection(expected_revision=segs[0]["revision"], text="修订后的新原话内容。"),
        )
        r_after_edit = self.client.get(
            f"/live/v2/meetings/{mid}/files/summary",
            headers={**self.owner_h, "If-None-Match": etag1},
        )
        self.assertEqual(r_after_edit.status_code, 200)
        self.assertTrue(r_after_edit.get_json()["basis_stale"])
        etag2 = r_after_edit.headers.get("ETag")
        self.assertNotEqual(etag2, etag1)

        # MinutesFence rollback tamper MUST fail closed 409 even with matching If-None-Match!
        fence = self.wb.store._minutes_restore_fence
        witness_file = fence.authority / fence.file_name
        orig_witness = witness_file.read_bytes()
        witness_file.write_bytes(("b" * 64 + "\n").encode("ascii"))
        try:
            r_tampered = self.client.get(
                f"/live/v2/meetings/{mid}/files/summary",
                headers={**self.owner_h, "If-None-Match": etag2},
            )
            self.assertEqual(r_tampered.status_code, 409)
        finally:
            witness_file.write_bytes(orig_witness)

        # Part B: Legacy non-V2 summary invalidates on external disk modification!
        m_leg = self.wb.create(self.owner, NewMeeting(title="旧版纪要磁盘失效测试", data_scope="synthetic"))
        mid_leg = m_leg["id"]
        self.wb.utterance(self.owner, mid_leg, Utterance(segment_id="ls-1", text="常规合成讨论记录。"))
        self.wb.control(self.owner, mid_leg, "end")
        self.wb.archive_meeting(mid_leg)

        r_l1 = self.client.get(f"/live/v2/meetings/{mid_leg}/files/summary", headers=self.owner_h)
        self.assertEqual(r_l1.status_code, 200)
        l_etag = r_l1.headers.get("ETag")
        self.assertTrue(l_etag)
        l_path = Path(r_l1.get_json()["path"])

        r_l304 = self.client.get(
            f"/live/v2/meetings/{mid_leg}/files/summary",
            headers={**self.owner_h, "If-None-Match": l_etag},
        )
        self.assertEqual(r_l304.status_code, 304)

        # Externally edit file on disk without touching SQLite
        l_path.write_text(l_path.read_text(encoding="utf-8") + "\n外部手动补充说明。\n", encoding="utf-8")
        r_l_ext = self.client.get(
            f"/live/v2/meetings/{mid_leg}/files/summary",
            headers={**self.owner_h, "If-None-Match": l_etag},
        )
        self.assertEqual(r_l_ext.status_code, 200)
        self.assertIn("外部手动补充说明", r_l_ext.get_json()["content"])

    def test_minutes_query_cache_observe_versions_no_wv_regression_and_probe_reconnect(self):
        # P1 regression: stale entry_wv < _last_wv must not regress _last_wv,
        # and probe_dv=None -> reconnect dv=1 must invalidate cached buckets.
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        probe_state = {"dv": 5}

        class _FakeStore:
            _version_probe_lock = threading.Lock()

            def _read_probe_data_version(self):
                return probe_state["dv"]

        store = _FakeStore()
        cache = _MinutesQueryCache()

        # 1. Establish baseline at entry_wv=10, probe_dv=5
        ep0 = cache.observe_versions(store, conn, entry_wv=10)
        cache.put("projection", ("k", 10, ep0), {"v": "fresh-10"})

        # Stale concurrent reader arrives with entry_wv=9 (even with differing probe_dv!)
        probe_state["dv"] = 99
        ep_stale = cache.observe_versions(store, conn, entry_wv=9)
        self.assertEqual(ep_stale, ep0)
        self.assertEqual(cache._last_wv, 10)
        self.assertEqual(cache._last_probe_dv, 5)
        self.assertIsNotNone(cache.get("projection", ("k", 10, ep0)))

        # Subsequent external commit at entry_wv=10 (probe_dv=6 != 5) MUST bump epoch and clear cache!
        probe_state["dv"] = 6
        ep1 = cache.observe_versions(store, conn, entry_wv=10)
        self.assertEqual(ep1, ep0 + 1)
        self.assertIsNone(cache.get("projection", ("k", 10, ep0)))

        # 2. probe_dv=None failure -> reconnect returning dv=1 (same as pre-failure dv=1) MUST invalidate!
        probe_state["dv"] = 1
        ep_init = cache.observe_versions(store, conn, entry_wv=11)
        cache.put("projection", ("k", 11, ep_init), {"v": "before-disconnect"})

        probe_state["dv"] = None
        ep_fail = cache.observe_versions(store, conn, entry_wv=11)
        self.assertEqual(ep_fail, ep_init + 1)
        self.assertIsNone(cache._last_probe_dv)
        self.assertIsNone(cache.get("projection", ("k", 11, ep_init)))
        cache.put("projection", ("k", 11, ep_fail), {"v": "during-disconnect"})

        # Fresh probe connection starts at PRAGMA data_version == 1 after an external commit!
        probe_state["dv"] = 1
        ep_reconn = cache.observe_versions(store, conn, entry_wv=11)
        self.assertEqual(ep_reconn, ep_fail + 1)
        self.assertEqual(cache._last_probe_dv, 1)
        self.assertIsNone(cache.get("projection", ("k", 11, ep_fail)))

        # Steady-state follow-up at dv=1 hits cache without bumping epoch again
        cache.put("projection", ("k", 11, ep_reconn), {"v": "after-reconnect"})
        self.assertEqual(cache.observe_versions(store, conn, entry_wv=11), ep_reconn)
        self.assertEqual(cache.get("projection", ("k", 11, ep_reconn)), {"v": "after-reconnect"})

    def test_files_summary_pending_revision_fallback_survives_symlinked_output_root(self):
        # P1 regression: pending revision receipt must fall back to 200 DB content (and 304 on ETag)
        # even when output_root was moved/replaced by a symlink (where writer_for would raise 409).
        m = self.wb.create(self.owner, NewMeeting(title="待导出修订目录迁移兜底会议", data_scope="synthetic"))
        mid = m["id"]
        self.wb.utterance(self.owner, mid, Utterance(segment_id="pr-1", text="合成待导出纪要发言：星桥版本按计划推进。"))
        self.wb.control(self.owner, mid, "end")
        self.wb.archive_meeting(mid)

        with self.wb.store.transaction() as db:
            mr = self.wb.store._get(db, "wb_meeting", mid)
            mr["summary"] = {
                "state": "completed",
                "has_result": True,
                "result": {
                    "overview": "星桥网关压测方案已确认（合成测试）。",
                    "decisions": [{"text": "采用星桥网关二期配置", "source_refs": []}],
                    "actions": [],
                    "open_questions": [],
                    "risks": [],
                },
            }
            visible = self.wb._visible_summary(db, mr)
            mr["summary"]["visible_hash"] = digest(visible)
            self.wb.store._put(db, "wb_meeting", mid, mr)
            self.wb.store._put(db, rev_export.RECORD, mid, {
                "stage": mr["directory"] + "/.03-会议纪要.tmp",
                "hash": digest(visible),
                "created_at": time.time(),
            })

        # Replace meetings output_root with a symlink to a moved location -> writer_for(m) raises 409!
        orig_root = self.root / "meetings"
        moved_root = self.root / "meetings_moved"
        shutil.move(str(orig_root), str(moved_root))
        orig_root.symlink_to(moved_root)

        with self.wb.store.read_transaction() as db:
            mr_chk = self.wb.store._get(db, "wb_meeting", mid)
            with self.assertRaises(LiveError) as ctx:
                self.wb.writer_for(mr_chk)
            self.assertEqual(ctx.exception.status, 409)

        # Owner gets 200 DB fallback + ETag, and 304 on repeat ETag (NOT 409!)
        r_own = self.client.get(f"/live/v2/meetings/{mid}/files/summary", headers=self.owner_h)
        self.assertEqual(r_own.status_code, 200, r_own.get_data(as_text=True))
        body = r_own.get_json()
        self.assertEqual(body["state"], "unavailable")
        self.assertIn("星桥网关压测方案已确认", body["content"])
        self.assertEqual(body["saved_content"], body["content"])
        etag_own = r_own.headers.get("ETag")
        self.assertTrue(etag_own)

        r_own_304 = self.client.get(
            f"/live/v2/meetings/{mid}/files/summary",
            headers={**self.owner_h, "If-None-Match": etag_own},
        )
        self.assertEqual(r_own_304.status_code, 304)

        # Non-owner gets 200 model_only (NOT 409 and NOT owner's 304!)
        r_mem = self.client.get(
            f"/live/v2/meetings/{mid}/files/summary",
            headers={**self.member_h, "If-None-Match": etag_own},
        )
        self.assertEqual(r_mem.status_code, 200)
        self.assertEqual(r_mem.get_json()["state"], "model_only")

        # Non-ended meeting state with pending receipt must still enforce 409
        with self.wb.store.transaction() as db:
            mr2 = self.wb.store._get(db, "wb_meeting", mid)
            mr2["state"] = "cleaning"
            self.wb.store._put(db, "wb_meeting", mid, mr2)
        r_cleaning = self.client.get(
            f"/live/v2/meetings/{mid}/files/summary",
            headers={**self.owner_h, "If-None-Match": etag_own},
        )
        self.assertEqual(r_cleaning.status_code, 409)


class Opt4AskGetSessionBatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.app = create_app(root / "state.sqlite3", {
            "TESTING": True,
            "WORKBENCH_ROOT": root / "meetings",
        })
        self.wb = self.app.extensions["workbench"]
        seed = self.wb.store.seed(fixture=True)
        self.owner = self.wb.store.authenticate(seed["members"][0]["token"])
        self.ask = self.wb.meeting_ask

    def test_evidence_validation_checks_every_reference_even_for_iterators(self):
        mid = self.wb.create(self.owner, NewMeeting(title="合成会议", data_scope="synthetic"))["id"]
        with self.wb.store.read_transaction() as db:
            for meeting_id in (mid, "missing-meeting"):
                refs = iter([{"meeting_id": meeting_id, "segment_id": "missing", "text": "已撤回"}])
                with self.subTest(mid=meeting_id), self.assertRaises(LiveError):
                    self.ask.evidence.check(db, self.owner, refs)

    def test_huge_session_chunked_batch_sql_and_mixed_turn_parity(self):
        # Harsh condition: huge account data (55 turns, >520 unique segments crossing 500-chunk boundary)
        m1 = self.wb.create(self.owner, NewMeeting(title="问答批查主会议", data_scope="synthetic"))
        m2 = self.wb.create(self.owner, NewMeeting(title="问答批查对照会议", data_scope="synthetic"))
        m_del = self.wb.create(self.owner, NewMeeting(title="即将删除的会议", data_scope="synthetic"))
        mid1, mid2, mid_del = m1["id"], m2["id"], m_del["id"]

        # Seed 540 segments across m1 + m2 (forces 2 chunks of SQLite IN clause!)
        seg_refs = []
        for i in range(520):
            self.wb.utterance(self.owner, mid1, Utterance(segment_id=f"s1-{i:04d}", text=f"主会合成发言第{i}段：星桥参数核对。"))
            seg_refs.append((mid1, f"manual:{self.owner['id']}:s1-{i:04d}"))
        for i in range(25):
            self.wb.utterance(self.owner, mid2, Utterance(segment_id=f"s2-{i:04d}", text=f"副会合成发言第{i}段：云海参数核对。"))
            seg_refs.append((mid2, f"manual:{self.owner['id']}:s2-{i:04d}"))
        self.wb.utterance(self.owner, mid_del, Utterance(segment_id="sd-1", text="已删除会议发言。"))

        with self.wb.store.read_transaction() as db:
            loaded_segs = []
            for mid, sid in seg_refs:
                raw = db.execute("SELECT data FROM records WHERE kind='wb_segment' AND id=?", (f"{mid}:{sid}",)).fetchone()[0]
                loaded_segs.append((mid, json.loads(raw)))
            del_seg = json.loads(db.execute(
                "SELECT data FROM records WHERE kind='wb_segment' AND id=?",
                (f"{mid_del}:manual:{self.owner['id']}:sd-1",),
            ).fetchone()[0])

        # Delete m_del so turns referencing it must gracefully restore as "forgotten"
        self.wb.delete_meeting(self.owner, mid_del, mid_del)

        sid = self.ask.create_session(self.owner, mid1, durable=True)["session_id"]
        with self.wb.store.transaction() as db:
            saved = self.wb.store._get(db, SESSION_KIND, sid)
            saved["sequence"] = 58
            self.wb.store._put(db, SESSION_KIND, sid, saved)
            for t in range(55):
                prov = []
                for j in range(10):
                    mid, sr = loaded_segs[(t * 10 + j) % len(loaded_segs)]
                    prov.append({
                        "meeting_id": mid,
                        "segment_id": sr["segment_id"],
                        "revision": sr["revision"],
                        "event_seq": sr["event_seq"],
                        "source": sr.get("source"),
                        "capture_epoch": sr.get("capture_epoch"),
                        "occurred_at": sr.get("occurred_at"),
                        "received_at": sr.get("received_at"),
                        "audio_start_ms": sr.get("audio_start_ms"),
                        "audio_end_ms": sr.get("audio_end_ms"),
                        "text_start": 0,
                        "text": sr["text"][:10],
                    })
                tid = f"{t:032x}"
                self.wb.store._put(db, TURN_KIND, f"{sid}:{tid}", {
                    "turn_id": tid,
                    "sequence": t + 1,
                    "status": "answered",
                    "question": f"合成问答 {t}",
                    "meeting_id": mid1,
                    "scope_explicit": True,
                    "source": mid1,
                    "topic": "星桥参数",
                    "answer": f"合成答复 {t}",
                    "citations": prov[:1],
                    "coverage": [],
                    "uncertainty": [],
                    "recipient": "local",
                    "provenance": prov,
                    "authorized_sources": {mid1: {"mode": "meeting", "version": "1"}, mid2: {"mode": "meeting", "version": "1"}},
                    "source_meeting_ids": [mid1, mid2],
                    "project": self.owner["project_id"],
                })
            # Turn 56: references deleted meeting -> must become forgotten without breaking other turns
            tid_del = f"{55:032x}"
            self.wb.store._put(db, TURN_KIND, f"{sid}:{tid_del}", {
                "turn_id": tid_del,
                "sequence": 56,
                "status": "answered",
                "question": "引用已删除会议的问题",
                "meeting_id": mid1,
                "scope_explicit": False,
                "source": mid_del,
                "topic": "已删",
                "answer": "旧答复",
                "citations": [],
                "coverage": [],
                "uncertainty": [],
                "recipient": "local",
                "provenance": [{
                    "meeting_id": mid_del,
                    "segment_id": del_seg["segment_id"],
                    "revision": del_seg["revision"],
                    "event_seq": del_seg["event_seq"],
                    "source": del_seg.get("source"),
                    "capture_epoch": del_seg.get("capture_epoch"),
                    "occurred_at": del_seg.get("occurred_at"),
                    "received_at": del_seg.get("received_at"),
                    "audio_start_ms": del_seg.get("audio_start_ms"),
                    "audio_end_ms": del_seg.get("audio_end_ms"),
                    "text_start": 0,
                    "text": del_seg["text"][:4],
                }],
                "authorized_sources": {mid_del: {"mode": "meeting", "version": "1"}},
                "source_meeting_ids": [mid_del],
                "project": self.owner["project_id"],
            })
            # Turn 57: stale revision -> must become forgotten
            mid_s, sr0 = loaded_segs[0]
            tid_stale = f"{56:032x}"
            self.wb.store._put(db, TURN_KIND, f"{sid}:{tid_stale}", {
                "turn_id": tid_stale,
                "sequence": 57,
                "status": "answered",
                "question": "引用过期版本的问题",
                "meeting_id": mid1,
                "scope_explicit": False,
                "source": mid_s,
                "topic": "过期",
                "answer": "旧答复",
                "citations": [],
                "coverage": [],
                "uncertainty": [],
                "recipient": "local",
                "provenance": [{
                    "meeting_id": mid_s,
                    "segment_id": sr0["segment_id"],
                    "revision": sr0["revision"] + 99,
                    "event_seq": sr0["event_seq"],
                    "source": sr0.get("source"),
                    "capture_epoch": sr0.get("capture_epoch"),
                    "occurred_at": sr0.get("occurred_at"),
                    "received_at": sr0.get("received_at"),
                    "audio_start_ms": sr0.get("audio_start_ms"),
                    "audio_end_ms": sr0.get("audio_end_ms"),
                    "text_start": 0,
                    "text": sr0["text"][:4],
                }],
                "authorized_sources": {mid_s: {"mode": "meeting", "version": "1"}},
                "source_meeting_ids": [mid_s],
                "project": self.owner["project_id"],
            })
            # Turn 58: private_speaker_read -> stays redacted
            tid_priv = f"{57:032x}"
            self.wb.store._put(db, TURN_KIND, f"{sid}:{tid_priv}", {
                "turn_id": tid_priv,
                "sequence": 58,
                "status": "answered",
                "question": "本机人物原话（未联网）",
                "private_speaker_read": True,
                "meeting_id": mid1,
                "scope_explicit": True,
                "source": mid1,
                "topic": "",
                "answer": "",
                "citations": [],
                "coverage": [],
                "uncertainty": [],
                "recipient": "local",
                "provenance": [],
                "authorized_sources": {},
                "source_meeting_ids": [],
                "project": self.owner["project_id"],
            })

        res, sql_count = _count_read_sql(self.wb.store, lambda: self.ask.get_session(self.owner, sid))
        self.assertEqual(len(res["turns"]), 58)
        self.assertTrue(all(t["status"] == "answered" for t in res["turns"][:55]))
        self.assertEqual(res["turns"][55]["status"], "forgotten")
        self.assertEqual(res["turns"][56]["status"], "forgotten")
        self.assertIn("本机人物原话", res["turns"][57]["answer"])
        # 550+ refs across 2 chunks -> <= 12 SQL statements (down from 600+!)
        self.assertLessEqual(sql_count, 12, f"expected batched SQL <= 12, got {sql_count}")


class Opt5ClaimAuditBatchAndEtagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.app = create_app(root / "state.sqlite3", {
            "TESTING": True,
            "WORKBENCH_ROOT": root / "meetings",
            "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True, "claim_audit_enabled": True},
        })
        self.wb = self.app.extensions["workbench"]
        seed = self.wb.store.seed(fixture=True)
        self.owner = self.wb.store.authenticate(seed["members"][0]["token"])
        self.owner_h = {"Authorization": f"Bearer {seed['members'][0]['token']}"}
        self.member_h = {"Authorization": f"Bearer {seed['members'][1]['token']}"}
        self.client = self.app.test_client()

    def test_huge_claim_audit_batch_sql_and_complete_etag_invalidation_matrix(self):
        # Harsh condition: huge claim audit (60 items, 550 unique segments crossing 500-chunk boundary)
        m = self.wb.create(self.owner, NewMeeting(title="风险审校大规模批查与ETag验证", data_scope="synthetic"))
        mid = m["id"]
        seg_ids = []
        for i in range(530):
            self.wb.utterance(self.owner, mid, Utterance(segment_id=f"cseg-{i:04d}", text=f"风险审校合成依据{i}：星桥网关性能指标待核对。"))
            seg_ids.append(f"manual:{self.owner['id']}:cseg-{i:04d}")
        self.wb.control(self.owner, mid, "end")

        items = []
        for i in range(60):
            refs = [{"segment_id": seg_ids[(i * 9 + j) % len(seg_ids)], "revision": 1} for j in range(10)]
            items.append({
                "id": f"ca-{i+1:02d}",
                "tier": "P0" if i < 5 else "P1",
                "title": f"合成风险项 {i+1}",
                "impact": "影响上线",
                "route": "internal",
                "needed_evidence": "压测日志",
                "origins": ["open_claims"],
                "source_refs": refs,
                "number_warnings": [],
                "disposition": "open",
                "promoted_question_id": None,
                "updated_at": time.time(),
            })
        with self.wb.store.transaction() as db:
            mr = self.wb.store._get(db, "wb_meeting", mid)
            mr["claim_audit"] = {
                "state": "completed", "generation": 1, "doc_generation": 1,
                "basis_stale": False, "p0_count": 5, "p1_count": 55,
                "unresolved_p0_count": 5, "updated_at": time.time(), "error_details": None,
            }
            self.wb.store._put(db, "wb_meeting", mid, mr)
            self.wb.store._put(db, CLAIM_AUDIT_RECORD, mid, {
                "meeting_id": mid, "project_id": mr["project_id"],
                "generation": 1, "truncated_scope_note": None, "items": items,
            })

        res, sql_count = _count_read_sql(self.wb.store, lambda: self.wb.get_claim_audit(self.owner, mid))
        self.assertEqual(len(res["items"]), 60)
        self.assertTrue(all(not ref["segment_stale"] for it in res["items"] for ref in it["source_refs"]))
        # 530 unique segments (2 IN chunks) + 1 range scan bindings -> <= 10 SQL (down from 600+!)
        self.assertLessEqual(sql_count, 10, f"expected batched SQL <= 10, got {sql_count}")

        # ETag 304 + gzip weak ETag
        url = f"/live/v2/meetings/{mid}/claim-audit"
        r0 = self.client.get(url, headers={**self.owner_h, "Accept-Encoding": "gzip"})
        self.assertEqual(r0.status_code, 200)
        self.assertEqual(r0.headers.get("Cache-Control"), "no-store")
        etag0 = r0.headers.get("ETag")
        self.assertTrue(etag0)

        r304 = self.client.get(url, headers={**self.owner_h, "If-None-Match": etag0})
        self.assertEqual(r304.status_code, 304)
        self.assertEqual(r304.headers.get("Cache-Control"), "no-store")

        # Security: unauth (401) and non-owner (403) MUST NEVER get 304!
        self.assertEqual(self.client.get(url, headers={"If-None-Match": etag0}).status_code, 401)
        self.assertEqual(self.client.get(url, headers={**self.member_h, "If-None-Match": etag0}).status_code, 403)

        # Mutation 1: item action (ack) invalidates ETag
        self.assertEqual(
            self.client.post(f"{url}/items/ca-01/action", json={"action": "ack", "expected_generation": 1}, headers=self.owner_h).status_code,
            200,
        )
        r_m1 = self.client.get(url, headers={**self.owner_h, "If-None-Match": etag0})
        self.assertEqual(r_m1.status_code, 200)
        self.assertEqual(r_m1.get_json()["items"][0]["disposition"], "ack")
        etag1 = r_m1.headers["ETag"]
        self.assertNotEqual(etag1, etag0)

        # Mutation 2: promote invalidates ETag
        self.assertEqual(
            self.client.post(
                f"{url}/items/ca-02/promote",
                json={"expected_generation": 1, "title": "核验合成风险项2"},
                headers=self.owner_h,
            ).status_code,
            201,
        )
        r_m2 = self.client.get(url, headers={**self.owner_h, "If-None-Match": etag1})
        self.assertEqual(r_m2.status_code, 200)
        self.assertEqual(r_m2.get_json()["items"][1]["disposition"], "promoted")
        etag2 = r_m2.headers["ETag"]

        # Mutation 3: transcript correction invalidates ETag
        self.wb.correct_transcript(
            self.owner,
            mid,
            seg_ids[0],
            TranscriptCorrection(expected_revision=1, text="已更正的风险依据原话。"),
        )
        r_m3 = self.client.get(url, headers={**self.owner_h, "If-None-Match": etag2})
        self.assertEqual(r_m3.status_code, 200)
        self.assertTrue(r_m3.get_json()["basis_stale"])
        etag3 = r_m3.headers["ETag"]

        # Mutation 4: re-run invalidates ETag
        self.assertEqual(
            self.client.post(f"{url}/run", json={"confirm_replace": True}, headers=self.owner_h).status_code,
            202,
        )
        r_m4 = self.client.get(url, headers={**self.owner_h, "If-None-Match": etag3})
        self.assertEqual(r_m4.status_code, 200)
        self.assertEqual(r_m4.get_json()["state"], "pending")
        etag4 = r_m4.headers["ETag"]

        # Mutation 5: deletion returns 404 (NEVER 304!)
        self.wb.delete_meeting(self.owner, mid, mid)
        self.assertEqual(self.client.get(url, headers={**self.owner_h, "If-None-Match": etag4}).status_code, 404)

    def test_speaker_audit_binding_batch_overlay_and_service_toggle_invalidates_etag(self):
        links = spk_harness.ConfirmedSpeakerEvidenceTest(
            "test_same_name_is_ambiguous_before_content_filter_and_never_links_by_text"
        )
        self.addCleanup(links.doCleanups)
        links.setUp()
        wb = links.wb
        qa = links.qa
        helper = SpeakerAuditBinding(links.evidence)
        owner = wb.store.authenticate(qa.owner["Authorization"].removeprefix("Bearer "))
        mid = qa.mid
        refs, _, _ = qa._archived_named_fixture()
        links.link(refs[0])
        links.link(refs[2])

        with wb.store.transaction() as db:
            meeting = wb.store._get(db, "wb_meeting", mid)
            meeting["claim_audit"] = {"state": "completed", "generation": 5, "doc_generation": 5}
            wb.store._put(db, "wb_meeting", mid, meeting)
            doc = {"generation": 5, "items": [
                {"id": f"risk-{i}", "tier": "P0", "route": "internal", "title": f"条目{i}",
                 "source_refs": refs[:1] if i % 2 == 0 else refs[2:3], "disposition": "open"}
                for i in range(12)
            ]}
            wb.store._put(db, CLAIM_AUDIT_RECORD, mid, doc)

        # Bind 4 items (including two items sharing the same ref!)
        for idx, ref in ((0, refs[0]), (2, refs[0]), (1, refs[2]), (3, refs[2])):
            req = AuditBindingRequest.model_validate({
                "reference": ref, "expected_generation": 5,
                "expected_authorization_version": 1, "expected_attribution_version": 1,
                "expected_link_version": 1, "expected_binding_version": 0, "confirmed": True,
            })
            helper.bind(owner, mid, f"risk-{idx}", req)

        # Verify overlay batch results match per-item expectations
        with wb.store.read_transaction() as db:
            meeting = wb.store._get(db, "wb_meeting", mid)
            doc = wb.store._get(db, CLAIM_AUDIT_RECORD, mid)
            plain = hydrate_claim_audit_document(wb, db, meeting, doc)
            overlaid = helper.overlay(db, owner, meeting, doc, plain)
            neutral = neutral_audit_projection(db, owner, meeting, doc, plain, service=helper)

        for idx in (0, 1, 2, 3):
            self.assertEqual(overlaid["items"][idx]["local_speaker_evidence"]["state"], "confirmed_source")
            self.assertEqual(neutral["items"][idx]["local_speaker_evidence"]["state"], "bound_locally")
        for idx in range(4, 12):
            self.assertNotIn("local_speaker_evidence", overlaid["items"][idx])
            self.assertNotIn("local_speaker_evidence", neutral["items"][idx])

        # HTTP ETag invalidates when binding service is toggled off
        base = qa.base + "/claim-audit"
        r1 = qa.client.get(base, headers=qa.owner)
        self.assertEqual(r1.status_code, 200)
        etag_bound = r1.headers["ETag"]
        self.assertEqual(r1.get_json()["items"][0]["local_speaker_evidence"]["state"], "bound_locally")
        self.assertEqual(qa.client.get(base, headers={**qa.owner, "If-None-Match": etag_bound}).status_code, 304)

        with patch.object(wb, "speaker_audit_binding", None):
            r_off = qa.client.get(base, headers={**qa.owner, "If-None-Match": etag_bound})
            self.assertEqual(r_off.status_code, 200)
            self.assertEqual(r_off.get_json()["items"][0]["local_speaker_evidence"]["state"], "needs_review")


class Opt6ConcurrentDiscoveryTests(unittest.TestCase):
    @staticmethod
    def _make_four_window_segments():
        segs = [
            {
                "id": f"seg-{i}",
                "revision": 1,
                "text": f"第{i}段合成长会议转写：星桥网关吞吐提升百分之四十且跨区域容灾压测报告待补全。" * 4,
                "audio_start_ms": i * 3000,
                "source": "microphone",
                "event_seq": i,
            }
            for i in range(1, 220)
        ]
        windows, _, _, _ = build_audit_windows(segs)
        assert len(windows) == 4
        return segs

    def test_deterministic_parity_slow_network_speedup_and_contextvars(self):
        # Harsh condition: slow network (80ms RTT) across 4 windows (8 discovery calls)
        segs = self._make_four_window_segments()
        trace_var = contextvars.ContextVar("r7_trace_id", default="unset")
        token = trace_var.set("trace-synth-42")
        self.addCleanup(trace_var.reset, token)

        class _DeterministicJitterModel:
            def __init__(self, delay_map):
                self.delay_map = delay_map
                self.lock = threading.Lock()
                self.active = 0
                self.max_active = 0
                self.seen_ctx = []

            def _usage_scope(self, stage, *, correction=False):
                return nullcontext()

            def _structured(self, system, content, contract, *, validate=None, usage_stage=None,
                            before_request=None, before_dispatch=None, on_response=None, **kw):
                if before_request:
                    before_request()
                if before_dispatch:
                    before_dispatch()
                with self.lock:
                    self.active += 1
                    self.max_active = max(self.max_active, self.active)
                    self.seen_ctx.append(trace_var.get())
                try:
                    # Deliberately reverse completion delays so late windows finish first!
                    key = (content["window"], usage_stage)
                    time.sleep(self.delay_map.get(key, 0.01))
                    if on_response:
                        on_response()
                    first_sid = content["segments"][0]["s"]
                    last_sid = content["segments"][-1]["s"]
                    raw = {"items": [{
                        "s": first_sid,
                        "related_s": [last_sid] if last_sid != first_sid else [],
                        "severity": "high" if usage_stage == "audit_gap" else "medium",
                        "object": f"对象-{content['window']}-{usage_stage}",
                        "title": f"标题-{content['window']}-{usage_stage}",
                        "impact": "影响评估",
                        "route": "internal",
                        "needed_evidence": "压测日志",
                    }]}
                    parsed = contract.model_validate(raw)
                    return validate(parsed) if validate else parsed
                finally:
                    with self.lock:
                        self.active -= 1

            def call(self, system, content, **kw):
                return {
                    "groups": [{
                        "primary": c["id"],
                        "members": [c["id"]],
                        "tier": "P0" if idx < 4 else "P1",
                        "title": c["title"],
                        "impact": c["impact"],
                        "route": c["route"],
                        "needed_evidence": c["needed_evidence"],
                    } for idx, c in enumerate(content["candidates"])],
                    "dropped_ids": [],
                }

        # Reversed delays for parity check (window 4 finishes fastest, window 1 slowest)
        rev_delays = {
            ("1/4", "audit_open"): 0.05, ("1/4", "audit_gap"): 0.045,
            ("2/4", "audit_open"): 0.035, ("2/4", "audit_gap"): 0.03,
            ("3/4", "audit_open"): 0.02, ("3/4", "audit_gap"): 0.015,
            ("4/4", "audit_open"): 0.01, ("4/4", "audit_gap"): 0.005,
        }
        serial_model = _DeterministicJitterModel({})
        conc_model = _DeterministicJitterModel(rev_delays)

        serial_out = run_claim_audit_pipeline(serial_model, segs, meeting_id="m-ser", discovery_max_workers=1)
        conc_out = run_claim_audit_pipeline(conc_model, segs, meeting_id="m-conc", discovery_max_workers=DISCOVERY_MAX_WORKERS)

        # Strip wall-clock updated_at for exact deterministic equality
        def normalize(doc):
            return {
                "truncated_scope_note": doc["truncated_scope_note"],
                "items": [{k: v for k, v in it.items() if k != "updated_at"} for it in doc["items"]],
            }

        self.assertEqual(normalize(conc_out), normalize(serial_out))
        self.assertLessEqual(conc_model.max_active, DISCOVERY_MAX_WORKERS)
        self.assertGreaterEqual(conc_model.max_active, 2)
        self.assertEqual(conc_model.seen_ctx, ["trace-synth-42"] * 8)

        # Slow network speedup check: 8 × 80ms = 640ms serial vs ~160-240ms concurrent (max_workers=4)
        slow_delays = {k: 0.08 for k in rev_delays}
        slow_model = _DeterministicJitterModel(slow_delays)
        t0 = time.perf_counter()
        run_claim_audit_pipeline(slow_model, segs, meeting_id="m-slow")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 380.0, f"expected bounded parallel speedup (<380ms vs 640ms serial), got {elapsed_ms:.1f}ms")
        self.assertEqual(slow_model.max_active, DISCOVERY_MAX_WORKERS)

    def test_cancellation_while_waiting_for_dispatch_authorization(self):
        segs = self._make_four_window_segments()
        waiting, cancelled = threading.Event(), threading.Event()
        dispatched = []

        class Model:
            def _structured(self, system, content, contract, *, usage_stage, before_dispatch, **kwargs):
                if usage_stage == "audit_gap":
                    if not waiting.wait(3.0):
                        raise AssertionError("authorization did not start")
                    raise ModelBudgetExhausted("synthetic budget limit")
                before_dispatch()
                dispatched.append(content["window"])
                return contract.model_validate({"items": []})

        def authorize():
            waiting.set()
            self.assertTrue(cancelled.wait(3.0))

        with patch("live.claim_audit.threading") as local_threading:
            local_threading.Event.return_value = cancelled
            with self.assertRaises(ModelBudgetExhausted):
                run_claim_audit_pipeline(Model(), segs, meeting_id="cancel-queued",
                                         before_dispatch=authorize, discovery_max_workers=2)
        self.assertEqual(dispatched, [])

    def test_mid_flight_cancellation_stops_queued_tasks_and_raises_root_error(self):
        # Harsh condition: mid-flight cancellation / partial failure
        segs = self._make_four_window_segments()

        class _FailingModel:
            def __init__(self):
                self.lock = threading.Lock()
                self.dispatched = 0
                self.in_flight = 0

            def _usage_scope(self, stage, *, correction=False):
                return nullcontext()

            def _structured(self, system, content, contract, *, validate=None, usage_stage=None,
                            before_request=None, before_dispatch=None, on_response=None, **kw):
                if before_request:
                    before_request()
                if before_dispatch:
                    before_dispatch()
                with self.lock:
                    self.dispatched += 1
                    self.in_flight += 1
                try:
                    if content["window"] == "1/4" and usage_stage == "audit_gap":
                        time.sleep(0.01)
                        raise ModelBudgetExhausted("synthetic budget limit reached")
                    time.sleep(0.06)
                    if on_response:
                        on_response()
                    return contract.model_validate({"items": []})
                finally:
                    with self.lock:
                        self.in_flight -= 1

            def call(self, *a, **kw):
                raise AssertionError("stage 3 must not run after discovery failure")

        model = _FailingModel()
        with self.assertRaises(ModelBudgetExhausted):
            run_claim_audit_pipeline(model, segs, meeting_id="m-cancel")
        # Queued wave-2 tasks (4 of 8) MUST be cancelled before dispatch!
        self.assertLess(model.dispatched, 8, f"expected queued tasks cancelled, got dispatched={model.dispatched}")
        # All worker threads cleanly drained before returning!
        self.assertEqual(model.in_flight, 0)

    def test_outcome_unknown_prioritized_over_lower_index_errors_and_preserves_in_flight_on_response(self):
        # P1 regression: Task 0 fails with ValueError/ModelHTTPError(500), Task 1 (higher idx) raises
        # RequestOutcomeUnknown -> RequestOutcomeUnknown MUST win (never masked by lower index!).
        # P2 regression: already-dispatched in-flight sibling receiving HTTP response after cancel_event
        # MUST still call on_response() so dispatch audit trail has no false unpaired "unknown".
        segs = self._make_four_window_segments()

        for lower_exc in (ValueError("synthetic contract error"), ModelHTTPError(500)):
            with self.subTest(lower_exc=type(lower_exc).__name__):
                wave1_started = threading.Barrier(4, timeout=3.0)
                before_dispatch_calls = 0
                on_response_calls = 0
                cb_lock = threading.Lock()

                def on_before_dispatch():
                    nonlocal before_dispatch_calls
                    with cb_lock:
                        before_dispatch_calls += 1

                def on_resp():
                    nonlocal on_response_calls
                    with cb_lock:
                        on_response_calls += 1

                class _PriorityModel:
                    def __init__(self):
                        self.lock = threading.Lock()
                        self.in_flight = 0

                    def _usage_scope(self, stage, *, correction=False):
                        return nullcontext()

                    def _structured(self, system, content, contract, *, validate=None, usage_stage=None,
                                    before_request=None, before_dispatch=None, on_response=None, **kw):
                        if before_request:
                            before_request()
                        if before_dispatch:
                            before_dispatch()
                        with self.lock:
                            self.in_flight += 1
                        try:
                            wave1_started.wait()
                            win = content["window"]
                            if win == "1/4" and usage_stage == "audit_open":
                                # Task 0 fails fastest with lower-priority non-unknown error
                                raise lower_exc
                            if win == "1/4" and usage_stage == "audit_gap":
                                # Task 1 (higher index) fails later with RequestOutcomeUnknown
                                time.sleep(0.03)
                                raise RequestOutcomeUnknown("synthetic timeout after send")
                            # Tasks 2 & 3 are already in-flight and receive HTTP response after cancel_event
                            time.sleep(0.04)
                            if on_response:
                                on_response()
                            return contract.model_validate({"items": []})
                        finally:
                            with self.lock:
                                self.in_flight -= 1

                    def call(self, *a, **kw):
                        raise AssertionError("stage 3 must not run")

                model = _PriorityModel()
                with self.assertRaises(RequestOutcomeUnknown):
                    run_claim_audit_pipeline(
                        model,
                        segs,
                        meeting_id="m-unknown-prio",
                        before_dispatch=on_before_dispatch,
                        on_response=on_resp,
                    )
                self.assertEqual(model.in_flight, 0)
                # Wave-2 tasks (4 of 8) were never dispatched
                self.assertEqual(before_dispatch_calls, 4)
                # Both succeeding in-flight wave-1 siblings recorded on_response despite cancel_event!
                self.assertEqual(on_response_calls, 2)

    def test_base_exception_cancels_queued_tasks_in_finally(self):
        # P1 regression: BaseException interrupting wait MUST set cancel_event & cancel queued futures.
        import live.claim_audit as ca

        segs = self._make_four_window_segments()

        class _SynthBaseInterrupt(BaseException):
            pass

        wave1_entered = threading.Barrier(4, timeout=3.0)

        class _SlowModel:
            def __init__(self):
                self.lock = threading.Lock()
                self.dispatched = 0
                self.in_flight = 0

            def _usage_scope(self, stage, *, correction=False):
                return nullcontext()

            def _structured(self, system, content, contract, *, validate=None, usage_stage=None,
                            before_request=None, before_dispatch=None, on_response=None, **kw):
                if before_request:
                    before_request()
                if before_dispatch:
                    before_dispatch()
                with self.lock:
                    self.dispatched += 1
                    self.in_flight += 1
                try:
                    if self.dispatched <= 4:
                        wave1_entered.wait()
                    time.sleep(0.05)
                    return contract.model_validate({"items": []})
                finally:
                    with self.lock:
                        self.in_flight -= 1

            def call(self, *a, **kw):
                raise AssertionError("stage 3 must not run")

        def interrupting_as_completed(_futs):
            time.sleep(0.01)
            raise _SynthBaseInterrupt("synthetic interrupt")

        model = _SlowModel()
        with patch.object(ca, "as_completed", side_effect=interrupting_as_completed):
            with self.assertRaises(_SynthBaseInterrupt):
                run_claim_audit_pipeline(model, segs, meeting_id="m-base-exc")
        self.assertEqual(model.in_flight, 0)
        self.assertLess(model.dispatched, 8, f"queued tasks must be cancelled on BaseException, got {model.dispatched}")


if __name__ == "__main__":
    unittest.main()
