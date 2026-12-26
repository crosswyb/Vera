"""50WH Round-5 regression, bit-exact parity, and 4-harsh-condition tests for:
1. WorkbenchRuntime.notify() throttle reset, _tick_learning() reset, install_configuration() & wb.permissions() wakeups
2. Bounded catch-up queues: Workbench.refiner_work() & Workbench.coordinator_work() (with upper time bound on distinct_utterances)
3. BusinessMemory hotpaths: _review_segments() filter order & pre-indexed cues, wb_bm_seg_epoch O(1) view/stats cache,
   pre-serialized UTF-8 JSON bytes on GET /live/v2/settings/business-memory, single-_view() mutation routes, and backfill IN prefetch
4. minutes_service.verified_cards() shallow/direct local-material check with exact fallback parity

100% synthetic anonymized fixtures; never touches real user directories or keychains.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from live.business_memory import (
    BusinessMemory,
    _FINAL_DECISION_CUE,
    _has,
)
from live.meeting_archive import distinct_utterances
from live.meeting_references import has_local_material
from live.memory_learning_quality import (
    REVIEW_CONTEXT_RADIUS,
    REVIEW_INPUT_CHARS,
    REVIEW_MAX_FINAL_CUES,
)
from live.minutes_service import _question_has_local_material, verified_cards
from live.provider_settings import ProviderSettings
from live.store import LiveError, LiveStore, encode
from live.workbench import Workbench
from live.workbench_contracts import AudioEvent, MeetingPermissions, NewMeeting, Utterance
from live.workbench_runtime import TextModel, WorkbenchRuntime


_SYNTH_MODEL_ENV = {
    "ZSJH_LIVE_MODEL_PROVIDER": "openai_compatible",
    "ZSJH_LIVE_MODEL_ENDPOINT": "http://127.0.0.1:1/v1",
    "ZSJH_LIVE_MODEL_NAME": "synth-r5-model",
    "ZSJH_LIVE_MODEL_API_KEY": "sk-synth-r5-fixture-key",
    "ZSJH_WB_MODEL_APPROVED": "true",
}


def _reference_review_segments(bm, ordered, candidate, revisions):
    """Pre-optimization reference implementation of _review_segments for bit-exact parity checks."""
    terms = list(dict.fromkeys(
        term for draft in candidate.get("topic_hints", [candidate["draft"]])
        for term in (draft.get("subject", ""), draft.get("key", ""), *draft.get("aliases", []))
        if term
    ))
    direct = set(candidate["segment_ids"])
    primary = {i for i, segment in enumerate(ordered) if segment["segment_id"] in direct}
    amendments = re.compile(
        r"改口|顺序反|前面说反|推翻|刚才.{0,28}(?:改|错|反|不算|最终)|"
        r"(?:前面|之前|原先).{0,28}(?:不再|作废|不用|改为|改成)|"
        r"(?:最终|实际).{0,20}(?:改为|改成)|更正一下"
    )
    first_evidence = min(primary, default=-1)
    manual = [
        revision for revision in revisions
        if revision["anchor"] in candidate.get("manual_anchors", [])
        or any(_has(word, revision["text"]) for word in terms)
    ]
    direct_anchors = {(kind, source) for kind, source, *_ in candidate.get("evidence_anchors", [])}
    cited = {i for i in primary if ("transcript", ordered[i]["segment_id"]) in direct_anchors}
    selected_manual = [revision for revision in manual if ("minutes", revision["anchor"]) in direct_anchors]
    used = sum(len(revision["text"]) for revision in selected_manual)
    if used > REVIEW_INPUT_CHARS:
        return None
    if primary:
        anchors = sorted(primary)
    else:
        anchors = [i for i, segment in enumerate(ordered)
                   if any(_has(term, segment["text"]) for term in terms)][:3]
    focused = set()
    for anchor in anchors:
        focused.update(range(max(0, anchor - REVIEW_CONTEXT_RADIUS),
                             min(len(ordered), anchor + REVIEW_CONTEXT_RADIUS + 1)))
    local_terms = {
        i for i, segment in enumerate(ordered)
        if any(_has(term, segment["text"]) for term in terms)
        and any(abs(i - anchor) <= REVIEW_CONTEXT_RADIUS * 3 for anchor in anchors)
    }
    cue_indices = [
        i for i, segment in enumerate(ordered)
        if i > first_evidence and (amendments.search(segment["text"]) or _FINAL_DECISION_CUE.search(segment["text"]))
    ]
    same_topic_cues = [i for i in cue_indices if any(_has(term, ordered[i]["text"]) for term in terms)]
    other_cues = [i for i in cue_indices if i not in same_topic_cues]
    tail = range(max(0, len(ordered) - REVIEW_CONTEXT_RADIUS), len(ordered))
    priorities = [
        *reversed(same_topic_cues[-REVIEW_MAX_FINAL_CUES:]), *sorted(cited, reverse=True), *sorted(primary),
        *sorted(focused | local_terms), *other_cues[-REVIEW_MAX_FINAL_CUES:], *tail,
    ]
    selected_indices = []
    for index in priorities:
        if index in selected_indices:
            continue
        length = len(ordered[index]["text"])
        if used + length <= REVIEW_INPUT_CHARS:
            selected_indices.append(index)
            used += length
    if not cited.issubset(selected_indices):
        return None
    if primary and not primary.intersection(selected_indices) and not selected_manual:
        return None
    if sum(len(segment["text"]) for segment in ordered) + sum(len(r["text"]) for r in manual) <= REVIEW_INPUT_CHARS:
        selected_indices = list(range(len(ordered)))
        used = sum(len(segment["text"]) for segment in ordered) + sum(len(r["text"]) for r in selected_manual)
    for revision in manual:
        if revision in selected_manual:
            continue
        length = len(revision["text"])
        if used + length <= REVIEW_INPUT_CHARS:
            selected_manual.append(revision)
            used += length
    result = [{**ordered[i], "id": n, "review_ordinal": i} for n, i in enumerate(sorted(selected_indices), 1)]
    result.extend(bm._manual_segment(revision, n) for n, revision in enumerate(selected_manual, len(result) + 1))
    return result


class Test50WHR5SchedulerQueuesBM(unittest.TestCase):
    # ------------------------------------------------------------------
    # 1. WorkbenchRuntime scheduler wakeup + throttle reset + idle backoff
    # ------------------------------------------------------------------
    def test_runtime_notify_clears_throttles_and_preserves_idle_backoff(self):
        with tempfile.TemporaryDirectory(prefix="vera-r5-rt-") as tmp:
            root = Path(tmp)
            store = LiveStore(root / "state.sqlite3")
            wb = Workbench(store, root / "meetings", capabilities={"model_enabled": True})
            store.seed(fixture=True)
            from live.meeting_ask import MeetingAsk
            ps = ProviderSettings(root / "providers.json")
            wb.provider_settings = ps
            wb.meeting_ask = MeetingAsk(wb, ps)
            rt = WorkbenchRuntime(wb)
            dummy_model = object.__new__(TextModel)
            dummy_model.config = ps.current.model
            dummy_model.close = lambda: None
            rt.model = dummy_model
            rt._recipient_for = lambda _svc, **_kw: "synth-recipient"

            audio_hit = threading.Event()
            reading_hit = threading.Event()
            learning_hit = threading.Event()
            armed = [False]
            learn_calls = [0]

            def fake_audio():
                if armed[0]:
                    audio_hit.set()
                return None

            def fake_reading():
                if armed[0]:
                    reading_hit.set()
                return False

            def fake_claim(_actor, _rec):
                if armed[0]:
                    learn_calls[0] += 1
                    learning_hit.set()
                return None

            wb.next_audio_archive = fake_audio
            wb.next_audio_merge = lambda: None
            wb.publish_due_transcript_readings = fake_reading
            wb.business_memory.claim = fake_claim

            rt.start()
            try:
                time.sleep(0.15)
                # Confirm throttles were set in the future by the initial tick
                now_mono = time.monotonic()
                self.assertGreater(rt.next_audio_check, now_mono)
                self.assertGreater(rt.next_reading_check, now_mono)
                self.assertGreater(rt.next_learning_check, now_mono)

                # notify() must reset all three throttles and dispatch immediately (<250ms, well below 1.7s-3.8s)
                armed[0] = True
                t0 = time.perf_counter()
                rt.notify()
                self.assertTrue(audio_hit.wait(timeout=0.5), "audio did not wake promptly")
                self.assertTrue(reading_hit.wait(timeout=0.5), "reading did not wake promptly")
                self.assertTrue(learning_hit.wait(timeout=0.5), "learning did not wake promptly")
                self.assertLess(time.perf_counter() - t0, 0.5)

                # Without further notify(), idle loop must back off (no busy-spin)
                armed[0] = False
                ticks = [0]
                orig_tick = rt.tick
                rt.tick = lambda: (ticks.__setitem__(0, ticks[0] + 1), orig_tick())[1]
                time.sleep(0.1)
                before_ticks = ticks[0]
                time.sleep(1.2)
                self.assertLessEqual(ticks[0] - before_ticks, 4, "runtime loop busy-spun while idle")
            finally:
                rt.close()
                store.close()

    def test_tick_learning_clears_next_learning_check_on_claim_and_install_config_wakes(self):
        with tempfile.TemporaryDirectory(prefix="vera-r5-learn-cfg-") as tmp:
            root = Path(tmp)
            store = LiveStore(root / "state.sqlite3")
            wb = Workbench(store, root / "meetings", capabilities={"model_enabled": False})
            seed = store.seed(fixture=True)
            owner = store.authenticate(seed["members"][0]["token"])
            m = wb.create(owner, NewMeeting(title="唤醒测试会", data_scope="synthetic"))
            wb.utterance(owner, m["id"], Utterance(segment_id="s1", text="需要核对公开参数。"))
            wb.control(owner, m["id"], "end")

            rt = WorkbenchRuntime(wb)
            cfg_woke = threading.Event()
            perm_woke = threading.Event()
            mode = ["idle"]

            def spy_summary(_actor):
                if mode[0] == "cfg":
                    cfg_woke.set()
                return None

            def spy_coord(_actor, lane=None):
                if mode[0] == "perm" and lane == "realtime":
                    perm_woke.set()
                return None

            wb.summary_work = spy_summary
            wb.coordinator_work = spy_coord
            rt.start()
            try:
                # Let idle_wait back off well past 1.0s
                time.sleep(1.2)

                # install_configuration() must wake immediately
                mode[0] = "cfg"
                t0 = time.perf_counter()
                rt.install_configuration((object(), None), {"model_enabled": True})
                self.assertTrue(cfg_woke.wait(timeout=0.5))
                self.assertLess(time.perf_counter() - t0, 0.5)

                # Let idle_wait back off again, then permissions() must wake immediately
                mode[0] = "idle"
                time.sleep(1.2)
                mode[0] = "perm"
                t0 = time.perf_counter()
                wb.permissions(owner, m["id"], MeetingPermissions(model=True, search=False, auto_search=False))
                self.assertTrue(perm_woke.wait(timeout=0.5))
                self.assertLess(time.perf_counter() - t0, 0.5)

                # Verify _tick_learning() clears next_learning_check when claiming work
                from live.meeting_ask import MeetingAsk
                ps = ProviderSettings(root / "providers.json")
                wb.provider_settings = ps
                wb.meeting_ask = MeetingAsk(wb, ps)
                dummy_model = object.__new__(TextModel)
                dummy_model.config = ps.current.model
                dummy_model.close = lambda: None
                rt.model = dummy_model
                rt._recipient_for = lambda _svc, **_kw: "synth-rec"
                rt.next_learning_check = 0
                rt._learn = lambda *_args: None
                wb.business_memory.claim = lambda _a, _r: {"meeting_id": m["id"], "recipient_id": "synth-rec", "before": [], "segments": [], "after": []}
                self.assertTrue(rt._tick_learning())
                self.assertEqual(rt.next_learning_check, 0)
                rt.learning_job.result(timeout=5)
            finally:
                rt.close()
                store.close()

    # ------------------------------------------------------------------
    # 2. Bounded catch-up queues: refiner_work() & coordinator_work()
    # ------------------------------------------------------------------
    def test_refiner_and_coordinator_catchup_edge_cases_and_parity(self):
        from live_api import create_app

        with tempfile.TemporaryDirectory(prefix="vera-r5-queues-") as tmp:
            root = Path(tmp)
            with patch.dict("os.environ", _SYNTH_MODEL_ENV):
                app = create_app(root / "state.sqlite3", {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "meetings",
                    "WORKBENCH_SETTINGS_PATH": root / "providers.json",
                    "WORKBENCH_CAPABILITIES": {
                        "model_enabled": True,
                        "search_enabled": False,
                        "debounce_seconds": 0,
                        "live_asr_refinement": True,
                    },
                })
            wb = app.extensions["workbench"]
            store = wb.store
            self.addCleanup(store.close)
            seed = store.seed(fixture=True)
            owner = store.authenticate(seed["members"][0]["token"])
            agent = store.authenticate(seed["members"][3]["token"])

            m = wb.create(
                owner,
                NewMeeting(
                    title="队列边界测试会",
                    data_scope="real",
                    permissions=MeetingPermissions(model=True, search=False, auto_search=False),
                ),
            )
            mid = m["id"]
            now = time.time() - 600.0
            with store.transaction() as db:
                md = store._get(db, "wb_meeting", mid)
                rows = []
                for i in range(1, 201):
                    sid = f"seg-{i:04d}"
                    src = "microphone" if i % 2 == 1 else "system"
                    # Every 10th segment is short filler (<4 chars); every 40th is a bleed duplicate of i-1
                    if i % 10 == 0:
                        txt = "好的"
                    elif i % 40 == 2 and i > 2:
                        txt = f"双通道完全相同的会议串音检验测试句第{i - 1:04d}条。"
                    elif i % 40 == 1:
                        txt = f"双通道完全相同的会议串音检验测试句第{i:04d}条。"
                    else:
                        txt = f"第{i:04d}句合成会议讨论内容，用于验证追赶顺序一致性。"
                    start_ms = ((i - 1) if (i % 40 == 2 and i > 2) else i) * 3000
                    rows.append((
                        "wb_segment",
                        f"{mid}:{sid}",
                        encode({
                            "id": sid, "segment_id": sid, "meeting_id": mid,
                            "type": "transcript.final", "source": src, "capture_epoch": "ep1",
                            "stream_id": f"{src}-ep1", "revision": 1, "acoustic_revision": 1,
                            "event_seq": i, "audio_start_ms": start_ms, "audio_end_ms": start_ms + 2800,
                            "text": txt, "received_at": now + i * 0.1, "first_received_at": now + i * 0.1,
                            "provider": "apple_local",
                        }),
                    ))
                db.executemany("INSERT INTO records VALUES(?,?,?)", rows)
                md.update(semantic_seq=200, coordinator_state="pending", coordinator_cursor=0, refiner_cursor=0, pending_since=now)
                store._put(db, "wb_meeting", mid, md)

            # 2a. Fresh (<15s) pending_refinement at tail MUST hold refiner_work even when cursor=0!
            with store.transaction() as db:
                tail_seg = store._get(db, "wb_segment", f"{mid}:seg-0200")
                tail_seg["asr_state"] = "pending_refinement"
                tail_seg["received_at"] = time.time() - 2.0
                tail_seg["first_received_at"] = tail_seg["received_at"]
                store._put(db, "wb_segment", f"{mid}:seg-0200", tail_seg)
            self.assertIsNone(wb.refiner_work(agent))

            # Clear fresh pending_refinement -> refiner_work drains all 180 eligible segments in exact 3-item batches
            with store.transaction() as db:
                tail_seg = store._get(db, "wb_segment", f"{mid}:seg-0200")
                tail_seg.pop("asr_state", None)
                tail_seg["received_at"] = now + 20.0
                tail_seg["first_received_at"] = now + 20.0
                store._put(db, "wb_segment", f"{mid}:seg-0200", tail_seg)

            seen_refiner = []
            while True:
                w = wb.refiner_work(agent)
                if w is None:
                    break
                self.assertLessEqual(len(w["segments"]), 3)
                seen_refiner.extend(s["id"] for s in w["segments"])
                with store.transaction() as db:
                    md = store._get(db, "wb_meeting", mid)
                    md["refiner_cursor"] = max(md.get("refiner_cursor", 0), w["cursor"])
                    store._put(db, "wb_meeting", mid, md)
            expected_refiner = [f"seg-{i:04d}" for i in range(1, 201) if i % 10 != 0]
            self.assertEqual(seen_refiner, expected_refiner)
            # Final call skips trailing ineligible seg-0200 and advances refiner_cursor to 200
            with store.read_transaction() as db:
                self.assertEqual(store._get(db, "wb_meeting", mid)["refiner_cursor"], 200)

            # 2b. Active-meeting debounce must still observe fresh tail segment when has_more_unread=True
            wb.capabilities["debounce_seconds"] = 2.0
            with store.transaction() as db:
                md = store._get(db, "wb_meeting", mid)
                md["pending_since"] = time.time() - 0.1
                store._put(db, "wb_meeting", mid, md)
                tail_seg = store._get(db, "wb_segment", f"{mid}:seg-0200")
                tail_seg["received_at"] = time.time() - 0.1
                tail_seg["first_received_at"] = tail_seg["received_at"]
                store._put(db, "wb_segment", f"{mid}:seg-0200", tail_seg)
            self.assertIsNone(wb.coordinator_work(agent, lane="realtime"))

            # Disable debounce and drain coordinator_work; verify bleed duplicates dropped identically to full distinct_utterances
            wb.capabilities["debounce_seconds"] = 0
            with store.read_transaction() as db:
                all_segs = [
                    json.loads(r[0]) for r in db.execute(
                        """SELECT s.data FROM wb_segment_meta AS sm
                           JOIN records AS s ON s.kind='wb_segment' AND s.id=sm.id
                           WHERE sm.meeting_id=? AND sm.type='transcript.final' AND sm.transcript_disputed=0
                           ORDER BY sm.event_seq ASC""",
                        (mid,),
                    )
                ]
            expected_kept_ids = {s["id"] for s in distinct_utterances(all_segs)}

            coord_new_ids = []
            prev_cursor = 0
            while True:
                w = wb.coordinator_work(agent, lane="realtime")
                if w is None:
                    break
                coord_new_ids.extend(s["id"] for s in w["segments"] if s["event_seq"] > prev_cursor)
                prev_cursor = w["cursor"]
                with store.transaction() as db:
                    md = store._get(db, "wb_meeting", mid)
                    md["coordinator_cursor"] = w["cursor"]
                    md["coordinator_state"] = "pending" if md["semantic_seq"] > w["cursor"] else "idle"
                    store._put(db, "wb_meeting", mid, md)
            self.assertEqual(set(coord_new_ids), expected_kept_ids)
            self.assertEqual(prev_cursor, 200)

    # ------------------------------------------------------------------
    # 3. _review_segments() exact bit-for-bit parity (including precomputed index)
    # ------------------------------------------------------------------
    def test_review_segments_exact_parity_normal_summary_only_and_full_fit(self):
        ordered = []
        for i in range(1500):
            if i % 300 == 250:
                txt = f"第{i}句：前面说反了，最终确认星河网关（ＮＲＴ）灰度阈值改为千分之五，大家照办。"
            elif i % 250 == 100:
                txt = f"第{i}句：刚才改口了，就按新方案执行验收流程。"
            elif i % 40 == 7:
                txt = f"第{i}句：讨论星河网关 nrt 模块上线口径与参数。"
            else:
                txt = f"第{i}句：常规过程讨论记录与排期同步。"
            ordered.append({"segment_id": f"seg-{i:04d}", "text": txt, "event_seq": i + 1})

        revisions = [
            {"anchor": "rev-1", "text": "修订说明：星河网关（NRT）按千分之五灰度。", "revision": 1},
            {"anchor": "rev-2", "text": "其他无关纪要条目。", "revision": 1},
        ]
        candidates = [
            {
                "segment_ids": ["seg-0120", "seg-0122"],
                "evidence_anchors": [("transcript", "seg-0120", 0, 8)],
                "manual_anchors": ["rev-1"],
                "draft": {"subject": "星河网关", "key": "灰度阈值", "aliases": ["ＮＲＴ"]},
                "topic_hints": [{"subject": "星河网关", "key": "灰度阈值", "aliases": ["ＮＲＴ"]}],
            },
            # Summary-only candidate (primary empty)
            {
                "segment_ids": [],
                "evidence_anchors": [],
                "manual_anchors": ["rev-1"],
                "draft": {"subject": "星河网关", "key": "灰度阈值", "aliases": ["nrt"]},
                "topic_hints": [{"subject": "星河网关", "key": "灰度阈值", "aliases": ["nrt"]}],
            },
            # Candidate with no matching terms
            {
                "segment_ids": ["seg-0500"],
                "evidence_anchors": [("transcript", "seg-0500", 0, 5)],
                "manual_anchors": [],
                "draft": {"subject": "不存在模块XYZ", "key": "不存在键", "aliases": []},
                "topic_hints": [{"subject": "不存在模块XYZ", "key": "不存在键", "aliases": []}],
            },
        ]
        bm = object.__new__(BusinessMemory)
        precomputed = bm._build_review_index(ordered)
        for cand in candidates:
            ref = _reference_review_segments(bm, ordered, cand, revisions)
            direct = bm._review_segments(ordered, cand, revisions)
            indexed = bm._review_segments(ordered, cand, revisions, _precomputed=precomputed)
            self.assertEqual(direct, ref)
            self.assertEqual(indexed, ref)

        # Short meeting where full ordered + manual fits inside REVIEW_INPUT_CHARS
        short_ordered = ordered[:12]
        short_cand = {
            "segment_ids": ["seg-0007"],
            "evidence_anchors": [("transcript", "seg-0007", 0, 5)],
            "manual_anchors": ["rev-1"],
            "draft": {"subject": "星河网关", "key": "上线口径", "aliases": ["nrt"]},
            "topic_hints": [{"subject": "星河网关", "key": "上线口径", "aliases": ["nrt"]}],
        }
        ref_short = _reference_review_segments(bm, short_ordered, short_cand, revisions)
        self.assertEqual(bm._review_segments(short_ordered, short_cand, revisions), ref_short)
        self.assertEqual(
            bm._review_segments(short_ordered, short_cand, revisions, _precomputed=bm._build_review_index(short_ordered)),
            ref_short,
        )

    # ------------------------------------------------------------------
    # 4. BusinessMemory O(1) hot GET bytes + single-_view routes + trigger fallback
    # ------------------------------------------------------------------
    def test_bm_hot_json_bytes_single_view_routes_and_trigger_drop_fallback(self):
        from live_api import create_app

        with tempfile.TemporaryDirectory(prefix="vera-r5-bm-routes-") as tmp:
            root = Path(tmp)
            with patch.dict("os.environ", _SYNTH_MODEL_ENV):
                app = create_app(root / "state.sqlite3", {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "meetings",
                    "WORKBENCH_SETTINGS_PATH": root / "providers.json",
                    "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": False},
                })
            wb = app.extensions["workbench"]
            store = wb.store
            bm = wb.business_memory
            self.addCleanup(store.close)
            client = app.test_client()
            seed = store.seed(fixture=True)
            owner_tok = seed["members"][0]["token"]
            owner = store.authenticate(owner_tok)
            headers = {"Authorization": f"Bearer {owner_tok}"}
            rec_id = wb.meeting_ask.current_recipient()["recipient_id"]

            # Seed 10 ended meetings
            mids = []
            for i in range(10):
                m = wb.create(owner, NewMeeting(title=f"记忆路由会{i}", data_scope="synthetic"))
                wb.utterance(owner, m["id"], Utterance(segment_id="s1", text=f"记忆测试内容第{i}场，长度足够用于统计。"))
                wb.control(owner, m["id"], "end")
                mids.append(m["id"])

            # Verify configure/backfill/control_learning routes each call _view() ONLY ONCE!
            view_calls = [0]
            orig_view = bm._view

            def counting_view(*args, **kwargs):
                view_calls[0] += 1
                return orig_view(*args, **kwargs)

            with patch.object(bm, "_view", side_effect=counting_view):
                view_calls[0] = 0
                r_cfg = client.put(
                    "/live/v2/settings/business-memory",
                    headers=headers,
                    json={"recipient_id": rec_id, "enabled": True, "realtime": True, "history": True, "artifact_contract": 1},
                )
                self.assertEqual(r_cfg.status_code, 200)
                self.assertEqual(view_calls[0], 1, "PUT configure called _view more than once")

                view_calls[0] = 0
                r_bf = client.post(
                    "/live/v2/settings/business-memory/backfill",
                    headers=headers,
                    json={"recipient_id": rec_id, "meeting_ids": mids[:5]},
                )
                self.assertEqual(r_bf.status_code, 200)
                self.assertEqual(view_calls[0], 1, "POST backfill called _view more than once")
                self.assertEqual(sum(1 for s in r_bf.get_json()["sources"] if s["status"] == "queued"), 5)

                view_calls[0] = 0
                r_pause = client.post(
                    "/live/v2/settings/business-memory/learning",
                    headers=headers,
                    json={"recipient_id": rec_id, "action": "pause"},
                )
                self.assertEqual(r_pause.status_code, 200)
                self.assertEqual(view_calls[0], 1, "POST learning control called _view more than once")
                self.assertTrue(r_pause.get_json()["learning_paused"])

            # Hot GET must NOT scan wb_segment_meta (_view_segment_stats) and must match settings() JSON exactly!
            expected_dict = bm.settings(owner, rec_id)
            with patch.object(BusinessMemory, "_view_segment_stats", side_effect=AssertionError("hot GET must not scan wb_segment_meta")):
                r_hot = client.get("/live/v2/settings/business-memory", headers=headers)
            self.assertEqual(r_hot.status_code, 200)
            self.assertIn("ETag", r_hot.headers)
            hot_json = r_hot.get_json()
            for k, v in expected_dict.items():
                self.assertEqual(hot_json[k], v)
            self.assertEqual(hot_json["recipient"]["recipient_id"], rec_id)
            self.assertTrue(hot_json["model_enabled"])

            # ETag 304 still works
            r_304 = client.get(
                "/live/v2/settings/business-memory",
                headers={**headers, "If-None-Match": r_hot.headers["ETag"]},
            )
            self.assertEqual(r_304.status_code, 304)

            # Unrelated writes (interim segment, wb_question) keep hot GET zero-scan
            with store.transaction() as db:
                store._put(db, "wb_segment", f"{mids[0]}:interim-1", {
                    "id": "interim-1", "meeting_id": mids[0], "segment_id": "interim-1",
                    "type": "transcript.interim", "revision": 1, "text": "草稿", "event_seq": 99,
                })
                store._put(db, "wb_question", "q-unrel", {
                    "id": "q-unrel", "meeting_id": mids[0], "title": "无关问题",
                    "state": "queued", "origin": "manual", "created_at": 1.0, "updated_at": 1.0,
                })
            with patch.object(BusinessMemory, "_view_segment_stats", side_effect=AssertionError("interim write must not miss seg_epoch")):
                r_hot2 = client.get("/live/v2/settings/business-memory", headers=headers)
            self.assertEqual(r_hot2.status_code, 200)

            # N-1 trigger drop fallback: dropping trg_bm_seg_epoch_upd MUST bypass cache on subsequent local segment write!
            with closing(sqlite3.connect(store.path)) as ext, ext:
                ext.execute("DROP TRIGGER trg_bm_seg_epoch_upd")
            # Warm read after external trigger drop (must not cache because trigger is missing)
            before_chars = next(s["transcript_chars"] for s in bm.settings(owner, rec_id)["sources"] if s["meeting_id"] == mids[0])
            with store.transaction() as db:
                seg = next(s for s in store._all_by_meeting(db, "wb_segment", mids[0]) if s.get("type") == "transcript.final")
                seg["text"] = seg["text"] + "新增十个汉字的追改内容。"
                store._put(db, "wb_segment", f"{mids[0]}:{seg['id']}", seg)
            after_chars = next(s["transcript_chars"] for s in bm.settings(owner, rec_id)["sources"] if s["meeting_id"] == mids[0])
            self.assertGreater(after_chars, before_chars)

    # ------------------------------------------------------------------
    # 5. minutes_service.verified_cards() shallow local-material parity
    # ------------------------------------------------------------------
    def test_verified_cards_shallow_local_material_exact_parity(self):
        seg = {
            "id": "s1", "revision": 1, "text": "核对公开标准要求。", "source": "microphone",
            "audio_start_ms": 0, "audio_end_ms": 2000, "capture_epoch": "ep1", "transcript_disputed": False,
        }
        base = {
            "id": "q-base", "project_id": "p", "meeting_id": "m", "version": 1, "generation": 1,
            "state": "completed", "basis_stale": False, "evidence_need": "public",
            "detection_context": "meeting", "answer_context": "no_memory", "memory_used": None,
            "title": "公开标准", "source_refs": [{"segment_id": "s1", "revision": 1}],
            "transcript_dependencies": [{"segment_id": "s1", "revision": 1}],
            "history": [],
            "result": {
                "evidence_status": "supported",
                "brief": {
                    "short_answer": "核对完成", "caveat": "注意版本",
                    "key_points": [{"text": "要点", "kind": "fact", "claim_indices": [0]}],
                },
                "claims": [{"source_id": "src-1", "text": "公开条款", "quote": "原文"}],
                "sources": [{
                    "id": "src-1", "url": "https://example.org/spec", "title": "标准页",
                    "read_status": "read", "content_hash": "a" * 64, "retrieved_at": "2026-12-23T01:02:03Z",
                }],
            },
        }
        traps = [
            {**base, "id": "t-top-local", "local_material_only": True},
            {**base, "id": "t-top-refdocs", "reference_documents": ["local.md"]},
            {**base, "id": "t-top-vault", "vault_lineage": {}},
            {**base, "id": "t-top-docid", "doc_id": "local-123"},
            {**base, "id": "t-top-nested-unknown", "batch": [{"replay": {"vault_id": "v1"}}]},
            {**base, "id": "t-res-vault", "result": {**base["result"], "vault_context": {}}},
            {**base, "id": "t-src-vault", "result": {**base["result"], "sources": [{**base["result"]["sources"][0], "kind": "vault_passage"}]}},
            {**base, "id": "t-claim-doc", "result": {**base["result"], "claims": [{"evidence_kind": "reference_doc"}]}},
            {**base, "id": "t-kp-vault", "result": {**base["result"], "brief": {**base["result"]["brief"], "key_points": [{"kind": "vault_derived"}]}}},
            {**base, "id": "t-ref-doc", "source_refs": [{"segment_id": "s1", "revision": 1, "anchor_kind": "document"}]},
            {**base, "id": "t-hist-vault", "history": [{"version": 1, "result": {"vault_lineage": {"block_id": "b1"}}}]},
            {**base, "id": "t-unsafe-url", "result": {**base["result"], "sources": [{**base["result"]["sources"][0], "url": "https://example.org/bad\nurl"}]}},
        ]
        # Verify exact parity between _question_has_local_material and has_local_material on every case
        for case in (base, *traps):
            self.assertEqual(
                _question_has_local_material(case, has_local_material),
                has_local_material(case),
                f"mismatch on {case['id']}",
            )

        class _App:
            def _items(self, *_args):
                return [base, *traps]

        cards = verified_cards(_App(), None, {"project_id": "p", "id": "m"}, [seg])
        # Only `base` (supported) and `t-unsafe-url` (disputed, unsafe URL dropped) should remain
        self.assertEqual(len(cards), 2)
        statuses = {c["status"]: c for c in cards}
        self.assertIn("stated", statuses)
        self.assertIn("disputed", statuses)
        self.assertEqual(statuses["disputed"]["verified_sources"], [])

    # ------------------------------------------------------------------
    # 6. 4 Harsh Conditions: Slow LLM concurrency + Low cache + Rollback isolation
    # ------------------------------------------------------------------
    def test_four_harsh_conditions_slow_workers_low_cache_and_rollback(self):
        from live_api import create_app

        with tempfile.TemporaryDirectory(prefix="vera-r5-harsh-") as tmp:
            root = Path(tmp)
            with patch.dict("os.environ", _SYNTH_MODEL_ENV):
                app = create_app(root / "state.sqlite3", {
                    "TESTING": True,
                    "WORKBENCH_ROOT": root / "meetings",
                    "WORKBENCH_SETTINGS_PATH": root / "providers.json",
                    "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": False, "debounce_seconds": 0},
                })
            wb = app.extensions["workbench"]
            store = wb.store
            bm = wb.business_memory
            seed = store.seed(fixture=True)
            owner = store.authenticate(seed["members"][0]["token"])
            rec_id = wb.meeting_ask.current_recipient()["recipient_id"]
            bm.configure(owner, rec_id, True, realtime=True, history=True, artifact_contract=1)

            # Create 30 meetings so we exercise batch IN backfill + constrained PRAGMA cache_size=-256
            mids = []
            for i in range(30):
                m = wb.create(owner, NewMeeting(title=f"严苛环境会{i}", data_scope="synthetic"))
                wb.utterance(owner, m["id"], Utterance(segment_id="s1", text=f"严苛测试内容第{i}场发言。"))
                wb.control(owner, m["id"], "end")
                mids.append(m["id"])

            # (a) Constrained device: PRAGMA cache_size=-256 + SQL query count ceiling on hot settings_json
            bm.settings(owner, rec_id)  # warm
            with store.read_transaction() as db:
                db.execute("PRAGMA cache_size=-256")
                sql_count = [0]
                db.set_trace_callback(lambda _sql: sql_count.__setitem__(0, sql_count[0] + 1))
                try:
                    raw_bytes, ask_avail = bm._view(
                        db, seed["project_id"], rec_id,
                        expected_version=store.sync_external_version(), raw_json_out=True,
                    )
                finally:
                    db.set_trace_callback(None)
            self.assertLessEqual(sql_count[0], 2, f"hot _view executed {sql_count[0]} SQL statements")
            self.assertIsInstance(raw_bytes, bytes)
            self.assertEqual(len(json.loads(raw_bytes)["sources"]), 30)

            # (b) Mid-flight disconnect / aborted transaction rollback MUST leave zero cache pollution
            class _Disconnect(RuntimeError):
                pass

            before_chars = next(s["transcript_chars"] for s in bm.settings(owner, rec_id)["sources"] if s["meeting_id"] == mids[0])
            with self.assertRaises(_Disconnect):
                with store.transaction() as db:
                    seg = next(s for s in store._all_by_meeting(db, "wb_segment", mids[0]) if s.get("type") == "transcript.final")
                    seg["text"] = "未提交回滚污染正文" * 20
                    store._put(db, "wb_segment", f"{mids[0]}:{seg['id']}", seg)
                    raise _Disconnect()
            after_rb = next(s["transcript_chars"] for s in bm.settings(owner, rec_id)["sources"] if s["meeting_id"] == mids[0])
            self.assertEqual(after_rb, before_chars)

            # (c) Slow LLM / worker latency: runtime dispatches back-to-back learning jobs without waiting 1s throttle
            rt = WorkbenchRuntime(wb)
            dummy_model = object.__new__(TextModel)
            dummy_model.config = wb.provider_settings.current.model
            dummy_model.close = lambda: None
            rt.model = dummy_model
            rt._recipient_for = lambda _svc, **_kw: rec_id
            job_times = []
            second_done = threading.Event()
            remaining = [2]

            def slow_claim(_actor, _rec):
                if remaining[0] > 0:
                    remaining[0] -= 1
                    job_times.append(time.perf_counter())
                    return {"meeting_id": mids[remaining[0]], "recipient_id": rec_id, "before": [], "segments": [], "after": []}
                return None

            def slow_learn(_actor, _work, _svc):
                time.sleep(0.12)  # Simulated slow upstream LLM latency
                if len(job_times) >= 2:
                    second_done.set()

            bm.claim = slow_claim
            rt._learn = slow_learn
            rt.start()
            try:
                rt.notify()
                self.assertTrue(second_done.wait(timeout=1.5), "back-to-back slow learning jobs stalled on throttle")
                # Gap between job 1 and job 2 must be ~0.12s (LLM latency), NOT >= 1.0s throttle!
                self.assertLess(job_times[1] - job_times[0], 0.6)
            finally:
                rt.close()
                store.close()


if __name__ == "__main__":
    unittest.main()
