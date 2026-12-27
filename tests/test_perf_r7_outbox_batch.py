"""Round-7 PR #6: Outbox audio-events batch endpoint, SQLite SAVEPOINT FIFO stop, and harsh-condition tests."""

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from live.meeting_archive import final_segments
from live.workbench_contracts import AudioEvent, NewMeeting, RecordingStart
from live_api import create_app


class AudioEventsBatchTest(unittest.TestCase):
    now = "2026-12-26T10:00:00Z"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="vera-r7-batch-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        with patch.dict(os.environ, {}, clear=True):
            self.app = create_app(
                self.root / "state.sqlite3",
                {
                    "TESTING": True,
                    "WORKBENCH_ROOT": self.root / "meetings",
                    "WORKBENCH_CAPABILITIES": {"audio_enabled": True, "minutes_v2": False},
                    "WORKBENCH_SPEECH_TOKEN": "fixture-speech-token",
                },
            )
        self.wb = self.app.extensions["workbench"]
        self.store = self.wb.store
        members = self.store.seed(fixture=True)["members"]
        self.owner = self.store.authenticate(members[0]["token"])
        self.agent = self.store.authenticate(members[-1]["token"])
        self.owner_headers = {"Authorization": "Bearer " + members[0]["token"]}
        self.agent_headers = {"Authorization": "Bearer " + members[-1]["token"]}
        self.client = self.app.test_client()
        self.meeting = self.wb.create(self.owner, NewMeeting(title="合成批量回放测试"))
        self.mid = self.meeting["id"]
        self.epoch = "11111111-1111-1111-1111-111111111111"
        self.wb.start_recording(
            self.agent,
            self.mid,
            RecordingStart(recording_id=self.epoch, provider="apple_local", sources=["system", "microphone"]),
        )

    def _batch_url(self, mid=None):
        return f"/internal/live/v2/meetings/{mid or self.mid}/audio-events/batch"

    def _single_url(self, mid=None):
        return f"/internal/live/v2/meetings/{mid or self.mid}/audio-events"

    def _final_segments(self):
        with self.store.read_transaction() as db:
            m = self.wb._meeting(db, self.owner, self.mid)
            return final_segments(self.wb, db, m, include_disputed=True)

    def _make_final(self, seq, *, seg=None, rev=1, start_ms=None, end_ms=None, text=None, source="system", mid=None):
        s_ms = (seq - 1) * 500 if start_ms is None else start_ms
        e_ms = seq * 500 if end_ms is None else end_ms
        return {
            "protocol_version": 1,
            "meeting_id": mid or self.mid,
            "capture_epoch": self.epoch,
            "stream_id": f"{source}-{self.epoch}",
            "seq": seq,
            "type": "transcript.final",
            "source": source,
            "provider": "apple_local",
            "occurred_at": self.now,
            "segment_id": seg or f"seg-{seq}",
            "revision": rev,
            "audio_start_ms": s_ms,
            "audio_end_ms": e_ms,
            "text": text if text is not None else f"合成测试发言第{seq}句",
        }

    def _make_interim(self, seq, *, seg, rev=1, start_ms=0, end_ms=400, text="合成临时发言", source="system"):
        return {
            "protocol_version": 1,
            "meeting_id": self.mid,
            "capture_epoch": self.epoch,
            "stream_id": f"{source}-{self.epoch}",
            "seq": seq,
            "type": "transcript.interim",
            "source": source,
            "provider": "apple_local",
            "occurred_at": self.now,
            "segment_id": seg,
            "revision": rev,
            "audio_start_ms": start_ms,
            "audio_end_ms": end_ms,
            "text": text,
        }

    def test_batch_success_mixed_events_and_idempotent_replay(self):
        events = [
            {
                "protocol_version": 1,
                "meeting_id": self.mid,
                "capture_epoch": self.epoch,
                "stream_id": f"system-{self.epoch}",
                "seq": 1,
                "type": "audio.ready",
                "source": "system",
                "occurred_at": self.now,
                "state": "running",
            },
            self._make_interim(2, seg="s1", rev=1, text="临时预览"),
            self._make_final(3, seg="s1", rev=2, start_ms=0, end_ms=1000, text="第一句正式原话"),
            {
                "protocol_version": 1,
                "meeting_id": self.mid,
                "capture_epoch": self.epoch,
                "stream_id": f"system-{self.epoch}",
                "seq": 4,
                "type": "audio.level",
                "source": "system",
                "occurred_at": self.now,
                "level": 0.42,
            },
            self._make_final(5, seg="s2", rev=1, start_ms=1000, end_ms=2200, text="第二句正式原话"),
        ]
        res = self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": events})
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertEqual(body["accepted_count"], 5)
        self.assertIsNone(body["failed_index"])
        self.assertIsNone(body["error_status"])
        self.assertIsNone(body["error_body"])
        self.assertEqual(len(body["results"]), 5)
        for item, ack in zip(events, body["results"], strict=True):
            self.assertEqual((ack["meeting_id"], ack["type"]), (self.mid, item["type"]))
            self.assertEqual(ack["source_event_id"], f"audio:{self.epoch}:{item['stream_id']}:{item['seq']}")
            self.assertNotIn("payload", ack)
        self.assertEqual(body["last_result"], body["results"][-1])
        self.assertIsInstance(body["last_seq"], int)

        # Verify persisted transcript matches exact order and text.
        transcript = self._final_segments()
        self.assertEqual([s["text"] for s in transcript], ["第一句正式原话", "第二句正式原话"])

        # Replaying reliable outbox events (audio.ready + transcript.final) must be 100% idempotent.
        reliable_events = [events[0], events[2], events[4]]
        replay = self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": reliable_events})
        self.assertEqual(replay.status_code, 200)
        replay_body = replay.get_json()
        self.assertEqual(replay_body["accepted_count"], 3)
        self.assertIsNone(replay_body["failed_index"])
        transcript_after = self._final_segments()
        self.assertEqual([s["text"] for s in transcript_after], ["第一句正式原话", "第二句正式原话"])

        # Replaying a superseded ephemeral interim (rev=1 after final rev=2) stops cleanly at index 1 with 409.
        stale_replay = self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": [events[0], events[1]]})
        self.assertEqual(stale_replay.status_code, 200)
        stale_body = stale_replay.get_json()
        self.assertEqual(stale_body["accepted_count"], 1)
        self.assertEqual(stale_body["failed_index"], 1)
        self.assertEqual(stale_body["error_status"], 409)

    def test_mid_batch_validation_failure_savepoint_partial_commit_and_fifo_stop(self):
        events = [
            self._make_final(1),
            self._make_final(2),
            self._make_final(3),
            # Index 3: invalid empty text on transcript.final -> Pydantic ValidationError (400)
            self._make_final(4, text="   "),
            # Indices 4 & 5: valid events that MUST NOT be applied because FIFO stops at index 3!
            self._make_final(5),
            self._make_final(6),
        ]
        res = self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": events})
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertEqual(body["accepted_count"], 3)
        self.assertEqual(body["failed_index"], 3)
        self.assertEqual(body["error_status"], 400)
        self.assertIsInstance(body["error_body"], dict)
        self.assertIn("error", body["error_body"])
        self.assertEqual(len(body["results"]), 3)
        self.assertEqual(body["last_seq"], body["results"][-1]["seq"])

        # Only items 1..3 are in SQLite; 4, 5, 6 were NOT committed.
        transcript = self._final_segments()
        self.assertEqual([s["text"] for s in transcript], [f"合成测试发言第{i}句" for i in (1, 2, 3)])

        # Fixing item 3 and retrying remaining suffix 4..6 succeeds cleanly in order.
        retry_events = [self._make_final(4), self._make_final(5), self._make_final(6)]
        res2 = self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": retry_events})
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.get_json()["accepted_count"], 3)
        transcript2 = self._final_segments()
        self.assertEqual([s["text"] for s in transcript2], [f"合成测试发言第{i}句" for i in range(1, 7)])

    def test_mid_batch_domain_conflict_savepoint_partial_commit_and_fifo_stop(self):
        # Commit seg-2 at revision 2 first so a stale revision 1 triggers 409 conflict mid-batch.
        r0 = self.client.post(self._single_url(), headers=self.agent_headers, json=self._make_final(1, seg="seg-conflict", rev=2))
        self.assertEqual(r0.status_code, 200)

        events = [
            self._make_final(2, seg="seg-ok-a"),
            self._make_final(3, seg="seg-ok-b"),
            # Index 2: stale revision (1 <= 2) on seg-conflict -> 409 LiveError
            self._make_final(4, seg="seg-conflict", rev=1, text="过期版本"),
            # Index 3: valid event that must remain uncommitted (FIFO stop)
            self._make_final(5, seg="seg-after-conflict"),
        ]
        res = self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": events})
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertEqual(body["accepted_count"], 2)
        self.assertEqual(body["failed_index"], 2)
        self.assertEqual(body["error_status"], 409)
        self.assertEqual(len(body["results"]), 2)

        segs = {s["segment_id"].split(":")[-1]: s for s in self._final_segments()}
        self.assertIn("seg-ok-a", segs)
        self.assertIn("seg-ok-b", segs)
        self.assertNotIn("seg-after-conflict", segs)
        self.assertEqual(segs["seg-conflict"]["revision"], 2)

    def test_index_zero_failure_returns_error_status_and_structured_body(self):
        # Wrong meeting_id at index 0 -> HTTP 400 + structured batch fields
        events = [
            self._make_final(1, mid="other-meeting-id"),
            self._make_final(2),
        ]
        res = self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": events})
        self.assertEqual(res.status_code, 400)
        body = res.get_json()
        self.assertEqual(body["accepted_count"], 0)
        self.assertEqual(body["failed_index"], 0)
        self.assertEqual(body["error_status"], 400)
        self.assertEqual(body["results"], [])
        self.assertIsNone(body["last_result"])
        self.assertIsNone(body["last_seq"])
        self.assertEqual(self._final_segments(), [])

    def test_pending_live_classify_dispatch_metadata_only_for_committed_prefix(self):
        class _FakeSpeakerLocal:
            def needs_replay_in(self, db, m, seg):
                return True

            def reconcile_changed_audio_in(self, db, m, segment_id, segment):
                pass

        self.wb.speaker_local = _FakeSpeakerLocal()
        events = [
            self._make_final(1, seg="c1", start_ms=0, end_ms=600, source="microphone"),
            self._make_final(2, seg="c2", start_ms=600, end_ms=1400, source="system"),
            self._make_final(3, seg="c3", start_ms=1400, end_ms=2200, source="microphone"),
            # Index 3 fails validation -> MUST NOT appear in results or DB
            self._make_final(4, seg="c4", start_ms=3000, end_ms=2000, source="system"),
            self._make_final(5, seg="c5", start_ms=3000, end_ms=3600, source="system"),
        ]
        res = self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": events})
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertEqual(body["accepted_count"], 3)
        self.assertEqual(body["failed_index"], 3)
        self.assertEqual(body["error_status"], 400)
        results = body["results"]
        self.assertEqual(len(results), 3)
        self.assertEqual(
            [r["canonical_segment_id"].split(":")[-1] for r in results],
            ["c1", "c2", "c3"],
        )
        self.assertEqual([r["audio_start_ms"] for r in results], [0, 600, 1400])
        self.assertEqual([r["audio_end_ms"] for r in results], [600, 1400, 2200])
        self.assertTrue(all(r["needs_acoustic_classification"] is True for r in results))
        self.assertTrue(all(r["current_revision"] == 1 and r["acoustic_revision"] == 1 for r in results))
        # Ensure payload echo is omitted to keep batch response lean.
        self.assertTrue(all("payload" not in r for r in results))

    def test_harsh_2000_event_batch_replay_and_idempotency(self):
        total = 2000
        batch_size = 64
        rtts = 0
        last_seq = 0
        for start in range(1, total + 1, batch_size):
            end = min(total, start + batch_size - 1)
            chunk = [self._make_final(i) for i in range(start, end + 1)]
            res = self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": chunk})
            self.assertEqual(res.status_code, 200)
            body = res.get_json()
            self.assertEqual(body["accepted_count"], len(chunk))
            self.assertIsNone(body["failed_index"])
            self.assertGreater(body["last_seq"], last_seq)
            last_seq = body["last_seq"]
            rtts += 1

        self.assertEqual(rtts, 32)
        transcript = self._final_segments()
        self.assertEqual(len(transcript), total)
        self.assertEqual(transcript[0]["text"], "合成测试发言第1句")
        self.assertEqual(transcript[-1]["text"], f"合成测试发言第{total}句")

        # Re-replaying a middle batch after simulated mid-drain disconnect must remain idempotent.
        mid_chunk = [self._make_final(i) for i in range(65, 129)]
        dup = self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": mid_chunk})
        self.assertEqual(dup.status_code, 200)
        self.assertEqual(dup.get_json()["accepted_count"], 64)
        self.assertEqual(len(self._final_segments()), total)

    def test_auth_acl_capability_and_meeting_guards(self):
        payload = {"events": [self._make_final(1)]}
        # Unauthenticated -> 401
        self.assertEqual(self.client.post(self._batch_url(), json=payload).status_code, 401)
        # Owner token (not agent) -> 403
        self.assertEqual(self.client.post(self._batch_url(), headers=self.owner_headers, json=payload).status_code, 403)
        # Nonexistent meeting -> 404
        bad_mid_payload = {"events": [self._make_final(1, mid="wb-does-not-exist")]}
        self.assertEqual(
            self.client.post(self._batch_url("wb-does-not-exist"), headers=self.agent_headers, json=bad_mid_payload).status_code,
            404,
        )
        # Disabled audio capability -> 409
        orig = self.wb.capabilities["audio_enabled"]
        try:
            self.wb.capabilities["audio_enabled"] = False
            self.assertEqual(self.client.post(self._batch_url(), headers=self.agent_headers, json=payload).status_code, 409)
        finally:
            self.wb.capabilities["audio_enabled"] = orig

    def test_envelope_validation_empty_oversized_and_body_cap(self):
        # Empty batch -> 400
        self.assertEqual(self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": []}).status_code, 400)
        # Extra top-level key -> 400
        self.assertEqual(
            self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": [self._make_final(1)], "extra": 1}).status_code,
            400,
        )
        # Non-dict body -> 400
        self.assertEqual(
            self.client.post(self._batch_url(), headers=self.agent_headers, data=b"[]", content_type="application/json").status_code,
            400,
        )
        # Non-dict item inside events -> 400 at index 0
        r_nondict = self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": ["bad"]})
        self.assertEqual(r_nondict.status_code, 400)
        self.assertEqual(r_nondict.get_json()["failed_index"], 0)
        # Oversized batch count (> 128) -> 400
        too_many = [self._make_final(i) for i in range(1, 130)]
        self.assertEqual(
            self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": too_many}).status_code,
            400,
        )
        # Oversized body (> 1 MiB) -> 413
        huge_body = b'{"events":[' + (b'"' + b"x" * (1024 * 1024 + 2048) + b'"') + b"]}"
        self.assertEqual(
            self.client.post(self._batch_url(), headers=self.agent_headers, data=huge_body, content_type="application/json").status_code,
            413,
        )

    def test_unexpected_db_error_rolls_back_entire_transaction(self):
        orig_item = self.wb._audio_item_in_tx
        calls = {"n": 0}

        def _flaky(db, principal, mid, value, **kwargs):
            calls["n"] += 1
            if calls["n"] == 3:
                raise sqlite3.OperationalError("simulated disk I/O error")
            return orig_item(db, principal, mid, value, **kwargs)

        events = [self._make_final(i) for i in range(1, 5)]
        with patch.object(self.wb, "_audio_item_in_tx", side_effect=_flaky):
            res = self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": events})
        self.assertEqual(res.status_code, 500)
        # Entire transaction must have rolled back: zero segments committed.
        self.assertEqual(self._final_segments(), [])

    def test_pure_interim_batch_preserves_home_version_while_mixed_invalidates(self):
        v0 = self.wb._home_version
        interims = [
            self._make_interim(1, seg="i1", rev=1, text="第一条临时"),
            self._make_interim(2, seg="i2", rev=1, text="第二条临时"),
        ]
        res = self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": interims})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["accepted_count"], 2)
        self.assertEqual(self.wb._home_version, v0)

        mixed = [
            self._make_interim(3, seg="i3", rev=1, text="第三条临时"),
            self._make_final(4, seg="f1", rev=1, text="一条正式发言"),
        ]
        res2 = self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": mixed})
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.get_json()["accepted_count"], 2)
        self.assertGreater(self.wb._home_version, v0)

    def _start_registered_epoch(self):
        m = self.wb.create(self.owner, NewMeeting(title="已登记采音轮次 observed_audio 测试"))
        mid = m["id"]
        ep = "22222222-2222-2222-2222-222222222222"
        rev = self.wb.provider_settings.current.revision
        self.wb.start_recording(
            self.agent,
            mid,
            RecordingStart(
                recording_id=ep,
                provider="apple_local",
                sources=["system", "microphone"],
                settings_revision=rev,
            ),
        )
        return mid, ep

    def _raw_epoch(self, mid, epoch) -> dict:
        with self.store.read_transaction() as db:
            raw = self.store._get(db, "wb_meeting", mid)
            return dict((raw.get("capture_epochs") or {}).get(epoch) or {})

    def test_single_audio_level_persists_observed_audio_once_then_stays_ephemeral(self):
        mid, ep = self._start_registered_epoch()
        ep_before = self._raw_epoch(mid, ep)
        self.assertTrue(ep_before, "capture_epochs entry must exist before audio.level")
        self.assertFalse(bool(ep_before.get("observed_audio")))

        first_level = {
            "protocol_version": 1,
            "meeting_id": mid,
            "capture_epoch": ep,
            "stream_id": f"system-{ep}",
            "seq": 1,
            "type": "audio.level",
            "source": "system",
            "occurred_at": self.now,
            "level": 0.35,
            "frames_received": 512,
        }
        res1 = self.client.post(self._single_url(mid), headers=self.agent_headers, json=first_level)
        self.assertEqual(res1.status_code, 200)
        self.assertTrue(
            bool(self._raw_epoch(mid, ep).get("observed_audio")),
            "Single /audio-events audio.level with frames_received must persist observed_audio=True",
        )

        # Subsequent audio.level events must remain ephemeral (zero extra SQLite write).
        v_before = self.store.write_version
        for i in range(2, 6):
            res_n = self.client.post(
                self._single_url(mid),
                headers=self.agent_headers,
                json={**first_level, "seq": i, "level": 0.5, "frames_received": 512 * i, "audio_end_ms": 200 * i},
            )
            self.assertEqual(res_n.status_code, 200)
        self.assertEqual(self.store.write_version, v_before, "Follow-up audio.level after observed_audio=True must skip SQLite writes")

    def test_batch_audio_level_persists_observed_audio_once_then_stays_ephemeral(self):
        mid, ep = self._start_registered_epoch()
        ep_before = self._raw_epoch(mid, ep)
        self.assertTrue(ep_before, "capture_epochs entry must exist before batched audio.level")
        self.assertFalse(bool(ep_before.get("observed_audio")))

        first_batch = [
            {
                "protocol_version": 1,
                "meeting_id": mid,
                "capture_epoch": ep,
                "stream_id": f"system-{ep}",
                "seq": 1,
                "type": "audio.level",
                "source": "system",
                "occurred_at": self.now,
                "level": 0.28,
                "audio_end_ms": 250,
            },
            {
                "protocol_version": 1,
                "meeting_id": mid,
                "capture_epoch": ep,
                "stream_id": f"system-{ep}",
                "seq": 2,
                "type": "audio.level",
                "source": "system",
                "occurred_at": self.now,
                "level": 0.62,
                "audio_end_ms": 500,
            },
        ]
        res1 = self.client.post(self._batch_url(mid), headers=self.agent_headers, json={"events": first_batch})
        self.assertEqual(res1.status_code, 200)
        self.assertEqual(res1.get_json()["accepted_count"], 2)
        self.assertTrue(
            bool(self._raw_epoch(mid, ep).get("observed_audio")),
            "Batch /audio-events/batch audio.level with audio_end_ms must persist observed_audio=True",
        )

        # Subsequent batch containing only audio.level events must stay ephemeral (zero extra SQLite write).
        v_before = self.store.write_version
        next_batch = [
            {
                "protocol_version": 1,
                "meeting_id": mid,
                "capture_epoch": ep,
                "stream_id": f"system-{ep}",
                "seq": 3,
                "type": "audio.level",
                "source": "system",
                "occurred_at": self.now,
                "level": 0.71,
                "frames_received": 1024,
                "audio_end_ms": 750,
            },
            {
                "protocol_version": 1,
                "meeting_id": mid,
                "capture_epoch": ep,
                "stream_id": f"system-{ep}",
                "seq": 4,
                "type": "audio.level",
                "source": "system",
                "occurred_at": self.now,
                "level": 0.44,
                "frames_received": 2048,
                "audio_end_ms": 1000,
            },
        ]
        res2 = self.client.post(self._batch_url(mid), headers=self.agent_headers, json={"events": next_batch})
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.get_json()["accepted_count"], 2)
        self.assertEqual(self.store.write_version, v_before, "Follow-up batch audio.level after observed_audio=True must skip SQLite writes")

    def test_partial_batch_promotes_only_committed_ephemeral_interims(self):
        for seq, seg in enumerate(("first", "second"), 1):
            self.wb.audio(self.agent, self.mid, AudioEvent.model_validate(self._make_interim(seq, seg=seg, rev=2)))
        events = [self._make_final(3, seg="first", rev=3), self._make_final(4, seg="second", rev=2)]
        result, status = self.wb.audio_batch(self.agent, self.mid, {"events": events})
        self.assertEqual((status, result["accepted_count"], result["error_status"]), (200, 1, 409))
        self.assertEqual([sid.split(":")[-1] for sid in self.wb._ephemeral_interims[self.mid]], ["second"])
        self.wb.control(self.owner, self.mid, "end")
        tail = self._make_final(5, seg="second", rev=3)
        result, status = self.wb.audio_batch(self.agent, self.mid, {"events": [tail, self._make_final(6)]})
        self.assertEqual((status, result["accepted_count"], result["error_status"]), (200, 1, 409))
        self.assertNotIn(self.mid, self.wb._ended_interim_tails)
        self.assertEqual(len(self._final_segments()), 2)

    def test_batch_failure_keeps_ephemeral_interim_until_commit(self):
        interim = self._make_interim(1, seg="pending")
        self.wb.audio(self.agent, self.mid, AudioEvent.model_validate(interim))
        with patch.object(self.wb, "_save", side_effect=sqlite3.OperationalError("synthetic failed commit")):
            with self.assertRaises(sqlite3.OperationalError):
                self.wb.audio_batch(self.agent, self.mid, {"events": [self._make_final(2, seg="pending", rev=2)]})
        self.assertIn(self.mid, self.wb._ephemeral_interims)
        self.assertEqual(self._final_segments(), [])

    def test_batch_interim_observation_and_no_repeated_writes(self):
        self.mid, self.epoch = self._start_registered_epoch()
        for seq in (1, 2):
            before = self.store.write_version
            response, status = self.wb.audio_batch(self.agent, self.mid, {
                "events": [self._make_interim(seq, seg="live", rev=seq)]})
            self.assertEqual((status, response["accepted_count"]), (200, 1))
            self.assertTrue(self._raw_epoch(self.mid, self.epoch)["observed_audio"])
            if seq == 2:
                self.assertEqual(self.store.write_version, before)
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["segments"][-1]["revision"], 2)

    def test_batch_delayed_interim_publication_does_not_revive_deleted_meeting(self):
        self.mid = self.wb.create(self.owner, NewMeeting(title="合成延迟回调"))["id"]
        delayed = []
        with patch.object(self.store, "notify_after_commit", side_effect=lambda db, fn: delayed.append(fn)):
            result, status = self.wb.audio_batch(self.agent, self.mid, {
                "events": [self._make_interim(1, seg="late")]})
        self.assertEqual((status, result["accepted_count"]), (200, 1))
        self.assertTrue(delayed)
        self.wb.control(self.owner, self.mid, "end")
        self.wb.delete_meeting(self.owner, self.mid, self.mid)
        for callback in delayed:
            callback()
        self.assertNotIn(self.mid, self.wb._ephemeral_interims)
        self.assertNotIn(self.mid, self.wb._interim_seq)

    def test_batch_live_finals_keep_delta_and_home_cache(self):
        self.wb.audio_batch(self.agent, self.mid, {"events": [self._make_final(1)]})
        before = self.wb._seg_reset_version, self.wb._home_page_version
        result, status = self.wb.audio_batch(self.agent, self.mid, {
            "events": [self._make_final(2), self._make_final(3)]})
        self.assertEqual((status, result["accepted_count"]), (200, 2))
        self.assertEqual((self.wb._seg_reset_version, self.wb._home_page_version), before)
        self.assertEqual(len(self._final_segments()), 3)

    def test_batch_renumbered_refinement_replay_is_idempotent(self):
        first = self._make_final(1, seg="same", rev=2)
        refined = dict(self._make_final(2, seg="same", rev=2), supersedes_revision=1, code="refined")
        result, status = self.wb.audio_batch(self.agent, self.mid, {"events": [first, refined]})
        self.assertEqual((status, result["last_result"]["current_revision"]), (200, 3))
        replay, status = self.wb.audio_batch(self.agent, self.mid, {"events": [refined, dict(refined, text="changed")]})
        self.assertEqual((status, replay["accepted_count"], replay["error_status"]), (200, 1, 409))
        self.assertEqual(self._final_segments()[0]["revision"], 3)

    def test_batch_stopped_wakes_only_audio_workers(self):
        stopped = dict(meeting_id=self.mid, capture_epoch=self.epoch, stream_id=f"system-{self.epoch}",
                       seq=1, type="audio.status", source="system", occurred_at=self.now, state="stopped")
        with patch.object(self.wb, "_notify_work") as notify, patch.object(self.wb, "archive_meeting"):
            result, status = self.wb.audio_batch(self.agent, self.mid, {"events": [stopped, stopped]})
        self.assertEqual((status, result["accepted_count"]), (200, 2))
        notify.assert_called_once_with("audio")

    def _level_event(self, seq, level, status=None):
        event = dict(meeting_id=self.mid, capture_epoch=self.epoch, stream_id=f"system-{self.epoch}",
                     seq=seq, type="audio.level", source="system", occurred_at=self.now, level=level)
        if status is not None:
            event.update(type="audio.status", state=status)
        return event

    def _accept_levels(self, *events):
        result, status = self.wb.audio_batch(self.agent, self.mid, {"events": list(events)})
        self.assertEqual((status, result["accepted_count"]), (200, len(events)))

    def _single_level(self, event):
        self.wb.audio(self.agent, self.mid, AudioEvent.model_validate(event))

    def test_delayed_levels_cannot_revive_stopped_ended_or_deleted_meetings(self):
        for path in ("single", "batch"):
            for transition in ("stopped", "ended", "deleted"):
                with self.subTest(path=path, transition=transition):
                    self.mid = self.wb.create(self.owner, NewMeeting(title="合成延迟音量"))["id"]
                    self._single_level(self._level_event(1, 0.1, "running"))
                    delayed = []
                    method = "_set_ephemeral_level" if path == "single" else "_apply_audio_post_commit_effects"
                    original = getattr(self.wb, method)
                    with patch.object(self.wb, method, side_effect=lambda *a, **kw: delayed.append((a, kw))):
                        send = self._single_level if path == "single" else self._accept_levels
                        send(self._level_event(2, 0.2))
                    self.assertEqual(len(delayed), 1)
                    if transition == "stopped":
                        self._single_level(self._level_event(3, 0, "stopped"))
                    else:
                        self.wb.control(self.owner, self.mid, "end")
                        if transition == "deleted":
                            self.wb.delete_meeting(self.owner, self.mid, self.mid)
                    for args, kwargs in delayed:
                        original(*args, **kwargs)
                    self.assertNotIn(self.mid, self.wb._ephemeral_levels)
                    self.assertNotIn(self.mid, self.wb._published_level_order)

    def test_delayed_level_or_clear_cannot_overwrite_a_newer_sample(self):
        self._single_level(self._level_event(1, 0.1, "running"))
        for seq, path in enumerate(("batch", "single", "clear"), 1):
            with self.subTest(path=path):
                delayed = []
                method = "_set_ephemeral_level" if path == "single" else "_apply_audio_post_commit_effects"
                original = getattr(self.wb, method)
                with patch.object(self.wb, method, side_effect=lambda *a, **kw: delayed.append((a, kw))):
                    send = self._single_level if path == "single" else self._accept_levels
                    send(self._level_event(2 * seq, 0.2, "running" if path == "clear" else None))
                self.assertEqual(len(delayed), 1)
                latest = self._level_event(2 * seq + 1, 0.9)
                if path == "single":
                    self._accept_levels(latest)
                else:
                    self._single_level(latest)
                for args, kwargs in delayed:
                    original(*args, **kwargs)
                self.assertEqual(self.wb.snapshot(self.owner, self.mid)["meeting"]["capture"]["level"], 0.9)

    def test_batch_level_order_uses_only_the_committed_prefix(self):
        event = self._level_event
        self._accept_levels(event(1, 0.1, "running"), event(2, 0.2))
        self.assertEqual(self.wb._ephemeral_levels[self.mid][1], 0.2)
        self._accept_levels(event(3, 0.3), event(4, 0.4, "running"))
        self.assertNotIn(self.mid, self.wb._ephemeral_levels)
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["meeting"]["capture"]["level"], 0.4)
        result, status = self.wb.audio_batch(self.agent, self.mid, {
            "events": [event(5, 0.5), {"bad": "event"}, event(7, 0.7, "running")]})
        self.assertEqual((status, result["accepted_count"], result["failed_index"]), (200, 1, 1))
        self.assertEqual(self.wb._ephemeral_levels[self.mid][1], 0.5)
        self._accept_levels(event(8, 0, "stopped"), event(9, 0.9))
        self.assertNotIn(self.mid, self.wb._ephemeral_levels)

    def test_new_fast_sample_survives_an_older_batch_still_in_the_writer(self):
        self._single_level(self._level_event(1, 0.1, "running"))
        finish = self.wb._finish_audio_write
        samples = iter((3, 5))

        def newer_sample_before_finish(*args, **kwargs):
            self._single_level(self._level_event(next(samples), 0.9))
            return finish(*args, **kwargs)

        with patch.object(self.wb, "_finish_audio_write", side_effect=newer_sample_before_finish):
            self._accept_levels(self._level_event(2, 0.2))
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["meeting"]["capture"]["level"], 0.9)

        # A reader can still see "running" while a terminal status is uncommitted.
        with patch.object(self.wb, "_finish_audio_write", side_effect=newer_sample_before_finish):
            self._accept_levels(self._level_event(4, 0, "failed"))
        self.assertNotIn(self.mid, self.wb._ephemeral_levels)
        self.assertNotIn(self.mid, self.wb._published_level_order)

    def test_rolled_back_end_preserves_the_last_live_level(self):
        self.mid = self.wb.create(self.owner, NewMeeting(title="合成结束回滚"))["id"]
        self._accept_levels(self._level_event(1, 0.1, "running"), self._level_event(2, 0.7))
        save = self.wb._save

        def fail_after_save(*args, **kwargs):
            save(*args, **kwargs)
            raise sqlite3.OperationalError("synthetic rollback")

        with patch.object(self.wb, "_save", side_effect=fail_after_save), self.assertRaises(sqlite3.OperationalError):
            self.wb.control(self.owner, self.mid, "end")
        current = self.wb.snapshot(self.owner, self.mid)["meeting"]
        self.assertEqual((current["state"], current["capture"]["level"]), ("active", 0.7))

    def test_delayed_level_rechecks_unrelated_commits_and_same_time_clears(self):
        self._single_level(self._level_event(1, 0.1, "running"))
        delayed = []
        apply = self.wb._apply_audio_post_commit_effects
        with patch.object(self.wb, "_apply_audio_post_commit_effects", side_effect=lambda *a: delayed.append(a)):
            self._accept_levels(self._level_event(2, 0.2))
        self.wb.create(self.owner, NewMeeting(title="合成无关写入"))
        apply(*delayed.pop())
        self.assertEqual(self.wb._ephemeral_levels[self.mid][1], 0.2)

        with patch("live.workbench.time.time", return_value=9_999_999_999.0):
            with patch.object(self.wb, "_apply_audio_post_commit_effects", side_effect=lambda *a: delayed.append(a)):
                self._accept_levels(self._level_event(3, 0.3))
            self._single_level(self._level_event(4, 0.4, "running"))
            apply(*delayed.pop())
        self.assertNotIn(self.mid, self.wb._ephemeral_levels)
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["meeting"]["capture"]["level"], 0.4)

    def test_committed_clear_survives_a_transient_meter_read_error(self):
        self.wb._set_ephemeral_level(self.mid, 9_999_999_999.0, 0.91)
        publish = self.wb._set_ephemeral_level

        def read_failure(*args, **kwargs):
            with patch.object(self.store, "read_transaction", side_effect=sqlite3.OperationalError("synthetic busy")):
                publish(*args, **kwargs)

        with patch.object(self.wb, "_set_ephemeral_level", side_effect=read_failure):
            self._accept_levels(self._level_event(1, 0.1, "running"))
        self.assertEqual(self.wb.snapshot(self.owner, self.mid)["meeting"]["capture"]["level"], 0.1)

    def test_clear_ephemeral_level_does_not_leak_stale_level_into_saved_capture(self):
        # Seed a high ephemeral level with a future timestamp so lvl[0] >= m["capture"]["updated_at"] would overwrite if merged.
        self.wb._set_ephemeral_level(self.mid, 9_999_999_999.0, 0.91)
        status_ev = {
            "protocol_version": 1,
            "meeting_id": self.mid,
            "capture_epoch": self.epoch,
            "stream_id": f"system-{self.epoch}",
            "seq": 10,
            "type": "audio.status",
            "source": "system",
            "occurred_at": self.now,
            "state": "running",
            "level": 0.05,
        }
        res = self.client.post(self._single_url(), headers=self.agent_headers, json=status_ev)
        self.assertEqual(res.status_code, 200)
        with self.store.read_transaction() as db:
            saved = self.store._get(db, "wb_meeting", self.mid)
        self.assertAlmostEqual(saved["capture"]["level"], 0.05)

        # Same check via batch path
        self.wb._set_ephemeral_level(self.mid, 9_999_999_999.0, 0.88)
        status_ev2 = {**status_ev, "seq": 11, "level": 0.12}
        res_b = self.client.post(self._batch_url(), headers=self.agent_headers, json={"events": [status_ev2]})
        self.assertEqual(res_b.status_code, 200)
        with self.store.read_transaction() as db:
            saved_b = self.store._get(db, "wb_meeting", self.mid)
        self.assertAlmostEqual(saved_b["capture"]["level"], 0.12)


if __name__ == "__main__":
    unittest.main()
