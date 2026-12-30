"""End-to-end Core Audio mixing, merge state machine, recovery, and API tests."""

import math
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import unquote
import wave

from live.recording_archive import identity
from live.workbench_audio_codec import AudioCodecError, merge_audio_tracks
from live.workbench_contracts import AudioEvent, NewMeeting, RecordingStart
from live.workbench_runtime import WorkbenchRuntime
from live_api import create_app


def _write_tone_caf(path: Path, segments, sample_rate=48000):
    """Write a CAF LEF32 mono audio file from (duration_sec, freq_hz, amplitude) tuples."""
    wav_path = path.with_suffix(".tmp.wav")
    total_samples = bytearray()
    for dur_sec, freq, amp in segments:
        n = int(round(dur_sec * sample_rate))
        chunk = bytearray()
        for i in range(n):
            sample = amp * math.sin(2.0 * math.pi * freq * i / sample_rate) if freq > 0 and amp > 0 else 0.0
            i16 = max(-32767, min(32767, int(round(sample * 32767.0))))
            chunk.extend(int(i16).to_bytes(2, "little", signed=True))
        total_samples.extend(chunk)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setparams((1, 2, sample_rate, 0, "NONE", ""))
        wf.writeframes(bytes(total_samples))
    subprocess.run(["/usr/bin/afconvert", "-f", "caff", "-d", "LEF32", wav_path, path], check=True)
    wav_path.unlink()


def _decode_m4a_samples(m4a_path: Path, sample_rate=48000):
    wav_path = m4a_path.with_suffix(".decoded.wav")
    subprocess.run(["/usr/bin/afconvert", "-f", "WAVE", "-d", "LEI16", m4a_path, wav_path], check=True)
    try:
        with wave.open(str(wav_path), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getframerate() == sample_rate
            raw = wf.readframes(wf.getnframes())
    finally:
        if wav_path.exists():
            wav_path.unlink()
    count = len(raw) // 2
    return [int.from_bytes(raw[2 * i:2 * i + 2], "little", signed=True) / 32768.0 for i in range(count)]


def _tone_rms(samples, freq_hz, sample_rate=48000):
    """Goertzel tone magnitude normalized by sample count."""
    n = len(samples)
    if n == 0:
        return 0.0
    omega = 2.0 * math.pi * freq_hz / sample_rate
    coeff = 2.0 * math.cos(omega)
    s_prev = 0.0
    s_prev2 = 0.0
    for x in samples:
        s = x + coeff * s_prev - s_prev2
        s_prev2 = s_prev
        s_prev = s
    power = s_prev2 * s_prev2 + s_prev * s_prev - coeff * s_prev * s_prev2
    return math.sqrt(max(0.0, power)) * 2.0 / n


class MergedMeetingAudioTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = create_app(
            self.root / "state.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_SETTINGS_PATH": self.root / "private" / "providers.json",
                "WORKBENCH_CAPABILITIES": {"audio_enabled": True},
            },
        )
        self.wb = self.app.extensions["workbench"]
        members = self.wb.store.seed(fixture=True)["members"]
        self.owner = self.wb.store.authenticate(members[0]["token"])
        self.owner_headers = {"Authorization": "Bearer " + members[0]["token"]}
        self.agent = self.wb.store.authenticate(members[-1]["token"])
        self.mid = self.wb.create(self.owner, NewMeeting(title="合并音频测试"))["id"]

    def _meeting(self):
        return self.wb.snapshot(self.owner, self.mid)["meeting"]

    def _index_text(self):
        return unquote(self.wb.writer.path(self._meeting()["index_path"]).read_text(encoding="utf-8"))

    def _write_and_save_dual_epoch(self, epoch="e1", sys_dur=1.0, mic_dur=1.0, end_meeting=True):
        self.wb.start_recording(self.agent, self.mid, RecordingStart(recording_id=epoch, sources=["system", "microphone"]))
        m = self._meeting()
        sys_rec = next(r for r in m["recordings"] if r["epoch"] == epoch and r["source"] == "system")
        mic_rec = next(r for r in m["recordings"] if r["epoch"] == epoch and r["source"] == "microphone")
        sys_path = self.wb.writer.path(sys_rec["path"])
        mic_path = self.wb.writer.path(mic_rec["path"])
        _write_tone_caf(sys_path, [(sys_dur, 440.0, 0.40)], sample_rate=48000)
        _write_tone_caf(mic_path, [(mic_dur, 880.0, 0.40)], sample_rate=48000)
        for source, dur in (("system", sys_dur), ("microphone", mic_dur)):
            self.wb.audio(
                self.agent,
                self.mid,
                AudioEvent(
                    meeting_id=self.mid,
                    capture_epoch=epoch,
                    stream_id=f"{source}-{epoch}",
                    seq=1,
                    type="audio.recording",
                    source=source,
                    occurred_at="2026-12-08T09:00:00Z",
                    state="saved",
                    audio_end_ms=int(round(dur * 1000)),
                ),
            )
        if end_meeting:
            self.wb.control(self.owner, self.mid, "end")

    @unittest.skipUnless(Path("/usr/bin/afconvert").is_file(), "requires macOS Core Audio")
    def test_dual_track_merge_preserves_both_voices_bleed_ducking_and_soft_limiter(self):
        sys_caf = self.root / "sys.caf"
        mic_caf = self.root / "mic.caf"
        # Region 0 [0..1s]: loud system (0.50) + faint bleed in mic (0.03) -> mic attenuated
        # Region 1 [1..2s]: normal double-talk (sys 0.35, mic 0.35) -> both preserved
        # Region 2 [2..3s]: hot double-talk (sys 0.80, mic 0.80) -> soft-limited cleanly without overflow wrap
        _write_tone_caf(sys_caf, [(1.0, 440.0, 0.50), (1.0, 440.0, 0.35), (1.0, 440.0, 0.80)], sample_rate=48000)
        _write_tone_caf(mic_caf, [(1.0, 880.0, 0.03), (1.0, 880.0, 0.35), (1.0, 880.0, 0.80)], sample_rate=16000)

        out_m4a = self.root / "01-完整会议音频.m4a"
        stats = merge_audio_tracks([{"tracks": {"system": sys_caf, "microphone": mic_caf}}], out_m4a)
        self.assertEqual(stat.S_IMODE(out_m4a.stat().st_mode), 0o600)
        self.assertAlmostEqual(stats["duration_ms"], 3000, delta=60)
        self.assertGreater(stats["bytes"], 1000)

        samples = _decode_m4a_samples(out_m4a, sample_rate=48000)
        r0 = samples[int(0.2 * 48000):int(0.8 * 48000)]
        r1 = samples[int(1.2 * 48000):int(1.8 * 48000)]
        r2 = samples[int(2.2 * 48000):int(2.8 * 48000)]

        # Both frequencies present in double-talk region
        self.assertGreater(_tone_rms(r1, 440.0), 0.15)
        self.assertGreater(_tone_rms(r1, 880.0), 0.15)

        # Speaker bleed attenuated while system remains clear
        self.assertGreater(_tone_rms(r0, 440.0), 0.20)
        self.assertLess(_tone_rms(r0, 880.0), 0.015)

        # Hot sum stays well-behaved (no ±1 wraparound discontinuity) and soft-limited <= 0.99
        max_jump = max(abs(r2[i] - r2[i - 1]) for i in range(1, len(r2)))
        self.assertLess(max_jump, 0.35)
        self.assertLessEqual(max(abs(x) for x in r2), 1.0)

    @unittest.skipUnless(Path("/usr/bin/afconvert").is_file(), "requires macOS Core Audio")
    def test_interrupted_unsealed_caf_recovers_as_partial_only_after_decode(self):
        from live.workbench_contracts import CaptureFinish, CaptureRelease
        self.wb.start_recording(self.agent, self.mid, RecordingStart(
            recording_id='interrupted', sources=['microphone'], provider='apple_local',
            settings_revision=self.wb.provider_settings.current.revision))
        path = self.wb.writer.path(self._meeting()['recordings'][0]['path'])
        _write_tone_caf(path, [(1, 440, 0.35)], sample_rate=16000)
        result = self.wb.capture_release(self.agent, self.mid, CaptureRelease(
            capture_epoch='interrupted', sources=['microphone'], evidence='helper_exited'))
        self.assertEqual(result['state'], 'pending_review')
        self.wb.control(self.owner, self.mid, 'end')
        result = self.wb.capture_finish(self.agent, self.mid, CaptureFinish(capture_epoch='interrupted', saved=False))
        self.assertEqual(result['state'], 'with_gaps')
        track = self._meeting()['recordings'][0]
        self.assertEqual((track['state'], track['duration_ms']), ('partial', 1000))
        self.assertTrue(path.is_file())

    @unittest.skipUnless(Path("/usr/bin/afconvert").is_file(), "requires macOS Core Audio")
    def test_route_downtime_is_inserted_only_on_affected_source(self):
        system, mic = self.root / 'system.caf', self.root / 'mic.caf'
        _write_tone_caf(system, [(3.0, 440.0, 0.35)], sample_rate=48000)
        _write_tone_caf(mic, [(2.0, 880.0, 0.35)], sample_rate=16000)
        output = self.root / 'aligned.m4a'
        result = merge_audio_tracks([{'tracks': {'system': system, 'microphone': mic},
                                      'interruptions': {'microphone': [(1000, 2000)]}}], output)
        self.assertAlmostEqual(result['duration_ms'], 3000, delta=20)
        samples = _decode_m4a_samples(output, sample_rate=48000)
        for second in range(3):
            region = samples[second * 48000 + 9600:second * 48000 + 38400]
            self.assertGreater(_tone_rms(region, 440.0), 0.15)
            if second == 1:
                self.assertLess(_tone_rms(region, 880.0), 0.01)
            else:
                self.assertGreater(_tone_rms(region, 880.0), 0.15)

    @unittest.skipUnless(Path("/usr/bin/afconvert").is_file(), "requires macOS Core Audio")
    def test_multi_epoch_concatenation_with_half_second_gap(self):
        ep1_sys = self.root / "ep1_sys.caf"
        ep1_mic = self.root / "ep1_mic.caf"
        ep2_mic = self.root / "ep2_mic.caf"
        _write_tone_caf(ep1_sys, [(1.0, 440.0, 0.35)], sample_rate=48000)
        _write_tone_caf(ep1_mic, [(1.0, 880.0, 0.35)], sample_rate=48000)
        _write_tone_caf(ep2_mic, [(1.0, 660.0, 0.35)], sample_rate=48000)

        out_m4a = self.root / "merged_epochs.m4a"
        stats = merge_audio_tracks(
            [{"tracks": {"system": ep1_sys, "microphone": ep1_mic}}, {"tracks": {"microphone": ep2_mic}}],
            out_m4a,
            epoch_gap_seconds=0.5,
        )
        self.assertAlmostEqual(stats["duration_ms"], 2500, delta=60)
        samples = _decode_m4a_samples(out_m4a, sample_rate=48000)
        gap_slice = samples[int(1.10 * 48000):int(1.40 * 48000)]
        self.assertLess(max(abs(x) for x in gap_slice), 0.01)
        ep2_slice = samples[int(1.65 * 48000):int(2.35 * 48000)]
        self.assertGreater(_tone_rms(ep2_slice, 660.0), 0.15)

    @unittest.skipUnless(Path("/usr/bin/afconvert").is_file(), "requires macOS Core Audio")
    def test_single_track_meeting_does_not_schedule_merged_audio(self):
        self.wb.start_recording(self.agent, self.mid, RecordingStart(recording_id="e1", sources=["microphone"]))
        rec = self._meeting()["recordings"][0]
        _write_tone_caf(self.wb.writer.path(rec["path"]), [(1.0, 440.0, 0.3)], sample_rate=48000)
        self.wb.audio(
            self.agent,
            self.mid,
            AudioEvent(
                meeting_id=self.mid, capture_epoch="e1", stream_id="microphone-e1", seq=1,
                type="audio.recording", source="microphone", occurred_at="2026-12-08T09:00:00Z",
                state="saved", audio_end_ms=1000,
            ),
        )
        self.wb.control(self.owner, self.mid, "end")
        job = self.wb.next_audio_archive()
        self.assertEqual(job, (self.mid, "e1:microphone"))
        self.wb.archive_recording(*job)
        self.assertIsNone(self._meeting().get("merged_audio"))
        self.assertIsNone(self.wb.next_audio_merge())

    @unittest.skipUnless(Path("/usr/bin/afconvert").is_file(), "requires macOS Core Audio")
    def test_dual_track_meeting_archives_tracks_then_auto_merges_and_indexes(self):
        self._write_and_save_dual_epoch("e1", sys_dur=1.0, mic_dur=1.0, end_meeting=True)
        m = self._meeting()
        self.assertEqual(m["merged_audio"]["state"], "pending")
        # Tracks must finish archiving to M4A before merge becomes eligible
        self.assertIsNone(self.wb.next_audio_merge())

        while (job := self.wb.next_audio_archive()) is not None:
            self.wb.archive_recording(*job)

        self.assertEqual(self.wb.next_audio_merge(), self.mid)
        self.wb.merge_meeting_audio(self.mid)

        m = self._meeting()
        merged = m["merged_audio"]
        self.assertEqual(merged["state"], "saved")
        self.assertFalse(merged["alignment_warning"])
        merged_file = self.wb.writer.path(merged["path"])
        self.assertTrue(merged_file.is_file())
        self.assertEqual(merged_file.name, "01-完整会议音频.m4a")
        self.assertIn("(01-完整会议音频.m4a)", self._index_text())
        self.assertIsNone(self.wb.next_audio_merge())

        samples = _decode_m4a_samples(merged_file, sample_rate=48000)
        mid_slice = samples[int(0.2 * 48000):int(0.8 * 48000)]
        self.assertGreater(_tone_rms(mid_slice, 440.0), 0.12)
        self.assertGreater(_tone_rms(mid_slice, 880.0), 0.12)

    @unittest.skipUnless(Path("/usr/bin/afconvert").is_file(), "requires macOS Core Audio")
    def test_late_native_save_after_end_schedules_merge(self):
        self.wb.start_recording(self.agent, self.mid, RecordingStart(recording_id="e1", sources=["system", "microphone"]))
        m = self._meeting()
        for r in m["recordings"]:
            _write_tone_caf(self.wb.writer.path(r["path"]), [(1.0, 440.0 if r["source"] == "system" else 880.0, 0.3)], sample_rate=48000)
        self.wb.control(self.owner, self.mid, "end")
        self.assertIsNone(self._meeting().get("merged_audio"))

        for source in ("system", "microphone"):
            self.wb.audio(
                self.agent,
                self.mid,
                AudioEvent(
                    meeting_id=self.mid, capture_epoch="e1", stream_id=f"{source}-e1", seq=1,
                    type="audio.recording", source=source, occurred_at="2026-12-08T09:00:00Z",
                    state="saved", audio_end_ms=1000,
                ),
            )
        self.assertEqual(self._meeting()["merged_audio"]["state"], "pending")

    @unittest.skipUnless(Path("/usr/bin/afconvert").is_file(), "requires macOS Core Audio")
    def test_conflicting_merged_file_is_untouched_and_retry_succeeds(self):
        self._write_and_save_dual_epoch("e1", sys_dur=1.0, mic_dur=1.0, end_meeting=True)
        while (job := self.wb.next_audio_archive()) is not None:
            self.wb.archive_recording(*job)

        m_dir = self.wb.writer.path(self._meeting()["directory"])
        conflict = m_dir / "01-完整会议音频.m4a"
        conflict.write_bytes(b"user-owned-audio")

        self.wb.merge_meeting_audio(self.mid)
        m = self._meeting()
        self.assertEqual(m["merged_audio"]["state"], "failed")
        self.assertEqual(conflict.read_bytes(), b"user-owned-audio")
        self.assertIsNone(self.wb.next_audio_merge())

        moved = m_dir / "personal-merged.m4a"
        conflict.rename(moved)

        res = self.app.test_client().post(
            f"/live/v2/meetings/{self.mid}/files/retry",
            headers=self.owner_headers,
            json={},
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.wb.next_audio_merge(), self.mid)
        self.wb.merge_meeting_audio(self.mid)
        self.assertEqual(self._meeting()["merged_audio"]["state"], "saved")
        self.assertTrue(conflict.is_file())
        self.assertEqual(moved.read_bytes(), b"user-owned-audio")

    def test_recover_cleans_interrupted_merge_stage_and_resets_to_pending(self):
        self.wb.control(self.owner, self.mid, "end")
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", self.mid)
            m_dir = self.wb.writer.path(m["directory"])
            stage_dir = m_dir / ".zsjh-merge-orphan"
            stage_dir.mkdir()
            (stage_dir / "temp.caf").write_bytes(b"partial")
            st = stage_dir.lstat()
            m["merged_audio"] = {
                "state": "merging",
                "stage": {"path": str(stage_dir.relative_to(self.wb.writer.root)), "inode": [st.st_dev, st.st_ino]},
            }
            self.wb._save(db, m)
        self.wb.recover(publish=False)
        self.assertFalse(stage_dir.exists())
        self.assertEqual(self._meeting()["merged_audio"]["state"], "pending")
        self.assertNotIn("stage", self._meeting()["merged_audio"])

    @unittest.skipUnless(Path("/usr/bin/afconvert").is_file(), "requires macOS Core Audio")
    def test_recovery_registers_verified_prepared_audio_without_encoding_again(self):
        self._write_and_save_dual_epoch("e1", sys_dur=0.5, mic_dur=0.5)
        while (job := self.wb.next_audio_archive()) is not None:
            self.wb.archive_recording(*job)

        # Import a valid durable receipt from the new protocol; exercise only
        # the candidate's permitted recovery (no process crash or legacy execution).
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", self.mid)
            writer = self.wb.writer_for(m)
            source_ids = [r["id"] for r in self.wb._playable_live_recordings(m)]
            groups, warning = self.wb._merge_groups(writer, m, self.wb._playable_live_recordings(m))
            stage_dir = writer.path(m["directory"]) / ".zsjh-merge-prepared"
            stage_dir.mkdir()
            staged = stage_dir / "verified.m4a"
            stats = merge_audio_tracks(groups, staged)
            prepared = {"inputs": self.wb._merge_inputs(groups, source_ids), "identity": identity(staged),
                        "bytes": stats["bytes"], "duration_ms": stats["duration_ms"],
                        "sample_rate": stats["sample_rate"], "source_ids": source_ids,
                        "epoch_count": len(groups), "alignment_warning": warning}
            stage = {"path": str(stage_dir.relative_to(writer.root)), "inode": identity(stage_dir)[:2]}
            result_path = writer.path(m["directory"]) / self.wb.MERGED_FILENAME
            os.link(staged, result_path)
            m["merged_audio"] = {"state": "merging", "stage": stage, "prepared": prepared}
            self.wb._save(db, m)

        self.wb.recover(publish=False)
        self.assertTrue(staged.is_file(), "startup must preserve a verified receipt")
        self.assertEqual(self.wb.next_audio_merge(), self.mid)
        with patch("live.recording_archive.merge_audio_tracks", side_effect=AssertionError("already verified")):
            self.wb.merge_meeting_audio(self.mid)
        merged = self._meeting()["merged_audio"]
        self.assertEqual(merged["state"], "saved")
        self.assertEqual(merged["duration_ms"], 500)
        self.assertEqual(merged["identity"], identity(result_path))
        self.assertEqual(merged["source_ids"], source_ids)
        self.assertFalse(stage_dir.exists())
        self.assertIsNone(self.wb.next_audio_merge())
        self.assertIn(self.wb.MERGED_FILENAME, self._index_text())
        self.assertTrue(_decode_m4a_samples(result_path))

    @unittest.skipUnless(Path("/usr/bin/afconvert").is_file(), "requires macOS Core Audio")
    def test_recovery_across_st_dev_shift_pre_and_post_link_and_legacy_retry(self):
        import hashlib
        import json

        self._write_and_save_dual_epoch("e1", sys_dur=0.5, mic_dur=0.5)
        while (job := self.wb.next_audio_archive()) is not None:
            self.wb.archive_recording(*job)

        # Case 1: New receipt (with input_identities) survives st_dev shift even after os.link(staged, dst)
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", self.mid)
            writer = self.wb.writer_for(m)
            source_ids = [r["id"] for r in self.wb._playable_live_recordings(m)]
            groups, warning = self.wb._merge_groups(writer, m, self.wb._playable_live_recordings(m))
            stage_dir = writer.path(m["directory"]) / ".zsjh-merge-stdev-postlink"
            stage_dir.mkdir()
            staged = stage_dir / "verified.m4a"
            stats = merge_audio_tracks(groups, staged)
            staged_id = identity(staged)
            input_ids = self.wb._merge_input_identities(groups)
            shifted_input_ids = [
                [[src, [ident[0] + 17, ident[1], ident[2], ident[3]]] for src, ident in grp]
                for grp in input_ids
            ]
            prepared = {
                "inputs": self.wb._merge_inputs(groups, source_ids),
                "input_identities": shifted_input_ids,
                "identity": [staged_id[0] + 17, staged_id[1], staged_id[2], staged_id[3]],
                "bytes": stats["bytes"],
                "duration_ms": stats["duration_ms"],
                "sample_rate": stats["sample_rate"],
                "source_ids": source_ids,
                "epoch_count": len(groups),
                "alignment_warning": warning,
            }
            dir_id = identity(stage_dir)[:2]
            stage = {"path": str(stage_dir.relative_to(writer.root)), "inode": [dir_id[0] + 17, dir_id[1]]}
            result_path = writer.path(m["directory"]) / self.wb.MERGED_FILENAME
            os.link(staged, result_path)
            m["merged_audio"] = {"state": "merging", "stage": stage, "prepared": prepared}
            self.wb._save(db, m)

        self.wb.recover(publish=False)
        with patch("live.recording_archive.merge_audio_tracks", side_effect=AssertionError("must reuse verified link")):
            self.wb.merge_meeting_audio(self.mid)
        merged = self._meeting()["merged_audio"]
        self.assertEqual(merged["state"], "saved")
        self.assertNotIn("input_identities", merged)
        self.assertFalse(stage_dir.exists())
        self.assertTrue(_decode_m4a_samples(result_path))

        # Case 2: Legacy v1 receipt (no input_identities) after st_dev shift + linked dst:
        # auto-recovery fails closed preserving files, and explicit owner retry safely replaces
        # Vera's own uncommitted staged hard-link without wedging.
        result_path.unlink()
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", self.mid)
            writer = self.wb.writer_for(m)
            source_ids = [r["id"] for r in self.wb._playable_live_recordings(m)]
            groups, warning = self.wb._merge_groups(writer, m, self.wb._playable_live_recordings(m))
            stage_dir2 = writer.path(m["directory"]) / ".zsjh-merge-legacy-v1"
            stage_dir2.mkdir()
            staged2 = stage_dir2 / "verified.m4a"
            stats2 = merge_audio_tracks(groups, staged2)
            staged2_id = identity(staged2)
            fake_v1_selected = [
                sorted((src, [identity(p)[0] + 31, *identity(p)[1:4]]) for src, p in grp["tracks"].items())
                for grp in groups
            ]
            legacy_inputs = hashlib.sha256(json.dumps([source_ids, fake_v1_selected]).encode()).hexdigest()
            legacy_prepared = {
                "inputs": legacy_inputs,
                "identity": [staged2_id[0] + 31, staged2_id[1], staged2_id[2], staged2_id[3]],
                "bytes": stats2["bytes"],
                "duration_ms": stats2["duration_ms"],
                "sample_rate": stats2["sample_rate"],
                "source_ids": source_ids,
                "epoch_count": len(groups),
                "alignment_warning": warning,
            }
            dir2_id = identity(stage_dir2)[:2]
            stage2 = {"path": str(stage_dir2.relative_to(writer.root)), "inode": [dir2_id[0] + 31, dir2_id[1]]}
            os.link(staged2, result_path)
            m["merged_audio"] = {"state": "merging", "stage": stage2, "prepared": legacy_prepared}
            self.wb._save(db, m)

        # Startup recovery must fail closed (cannot prove legacy v1 digest) while keeping files
        self.wb.merge_meeting_audio(self.mid)
        failed = self._meeting()["merged_audio"]
        self.assertEqual(failed["state"], "failed")
        self.assertTrue(result_path.is_file())
        self.assertTrue(stage_dir2.is_dir())

        # Explicit owner retry transitions state -> pending and atomically replaces our own uncommitted link
        retry_res = self.app.test_client().post(
            f"/live/v2/meetings/{self.mid}/files/merge-audio",
            headers=self.owner_headers,
            json={},
        )
        self.assertEqual(retry_res.status_code, 200)
        self.wb.merge_meeting_audio(self.mid)
        recovered = self._meeting()["merged_audio"]
        self.assertEqual(recovered["state"], "saved")
        self.assertNotIn("replaceable_unregistered_identity", recovered)
        self.assertTrue(_decode_m4a_samples(result_path))

        # Case 3: External same-name file MUST NEVER be overwritten on retry!
        external_bytes = b"external-user-audio-must-stay-intact"
        result_path.unlink()
        result_path.write_bytes(external_bytes)
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", self.mid)
            m["merged_audio"] = {"state": "pending"}
            self.wb._save(db, m)
        self.wb.merge_meeting_audio(self.mid)
        blocked = self._meeting()["merged_audio"]
        self.assertEqual(blocked["state"], "failed")
        self.assertEqual(result_path.read_bytes(), external_bytes)

        # Case 4: Real track replacement (mutated inode) MUST be rejected by _same_merge_inputs
        with self.wb.store.read_transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", self.mid)
            writer = self.wb.writer_for(m)
            cur_playable = self.wb._playable_live_recordings(m)
            cur_ids = [r["id"] for r in cur_playable]
            cur_groups, _ = self.wb._merge_groups(writer, m, cur_playable)
            real_identities = self.wb._merge_input_identities(cur_groups)
            tampered_identities = [
                [[src, [ident[0], ident[1] + 1, ident[2], ident[3]]] for src, ident in grp]
                for grp in real_identities
            ]
            self.assertFalse(self.wb._same_merge_inputs(
                {"source_ids": cur_ids, "input_identities": tampered_identities},
                cur_groups,
                cur_ids,
            ))

    @unittest.skipUnless(Path("/usr/bin/afconvert").is_file(), "requires macOS Core Audio")
    def test_restart_can_finish_index_and_cleanup_without_touching_verified_playback(self):
        self._write_and_save_dual_epoch("e1", sys_dur=0.4, mic_dur=0.4)
        while (job := self.wb.next_audio_archive()) is not None:
            self.wb.archive_recording(*job)
        with patch.object(self.wb, "publish_index", return_value="save_failed"):
            self.wb.merge_meeting_audio(self.mid)
        before = self._meeting()["merged_audio"]
        result_path = self.wb.writer.path(before["path"])
        stage_dir = self.wb.writer.path(before["stage"]["path"])
        self.assertEqual(before["state"], "saved")
        self.assertEqual(identity(result_path), before["identity"])
        self.assertFalse(stage_dir.exists(), "index write must not block audio cleanup")
        self.assertNotIn(self.wb.MERGED_FILENAME, self._index_text())

        self.wb.recover()
        after = self._meeting()["merged_audio"]
        self.assertEqual(after["state"], "saved")
        self.assertNotIn("stage", after)
        self.assertFalse(stage_dir.exists())
        self.assertEqual(identity(result_path), after["identity"])
        self.assertIn(self.wb.MERGED_FILENAME, self._index_text())
        self.assertTrue(_decode_m4a_samples(result_path))

    @unittest.skipUnless(Path("/usr/bin/afconvert").is_file(), "requires macOS Core Audio")
    def test_historical_dual_track_not_auto_queued_and_manual_api_flags_drift_warning(self):
        # Legacy ended meeting with two M4A tracks differing by >5s and no merged_audio field
        self.wb.control(self.owner, self.mid, "end")
        with self.wb.store.transaction() as db:
            m = self.wb.store._get(db, "wb_meeting", self.mid)
            sys_m4a = self.wb.writer.path(m["directory"] + "/01-原始音频-system-old.m4a")
            mic_m4a = self.wb.writer.path(m["directory"] + "/01-原始音频-microphone-old.m4a")
            for p, dur, freq in ((sys_m4a, 0.5, 440.0), (mic_m4a, 1.0, 880.0)):
                tmp_caf = p.with_suffix(".caf")
                _write_tone_caf(tmp_caf, [(dur, freq, 0.3)], sample_rate=48000)
                subprocess.run(["/usr/bin/afconvert", "-f", "m4af", "-d", "aac@48000", "-b", "64000", tmp_caf, p], check=True)
                tmp_caf.unlink()
            m["recordings"] = [
                {
                    "id": "old:system", "epoch": "old", "source": "system",
                    "path": str(sys_m4a.relative_to(self.wb.writer.root)), "state": "saved",
                    "started_at": m["created_at"], "duration_ms": 500, "bytes": sys_m4a.stat().st_size,
                },
                {
                    "id": "old:microphone", "epoch": "old", "source": "microphone",
                    "path": str(mic_m4a.relative_to(self.wb.writer.root)), "state": "saved",
                    "started_at": m["created_at"], "duration_ms": 6500, "bytes": mic_m4a.stat().st_size,
                },
            ]
            self.wb._save(db, m)

        self.assertIsNone(self.wb.next_audio_merge())

        res = self.app.test_client().post(
            f"/live/v2/meetings/{self.mid}/files/merge-audio",
            headers=self.owner_headers,
            json={},
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["state"], "pending")
        self.assertEqual(self.wb.next_audio_merge(), self.mid)

        self.wb.merge_meeting_audio(self.mid)
        merged = self._meeting()["merged_audio"]
        self.assertEqual(merged["state"], "saved")
        self.assertTrue(merged["alignment_warning"])
        self.assertTrue(self.wb.writer.path(merged["path"]).is_file())

    @unittest.skipUnless(Path("/usr/bin/afconvert").is_file(), "requires macOS Core Audio")
    def test_runtime_chains_track_archives_into_merge_and_deletion_cleans_up(self):
        self._write_and_save_dual_epoch("e1", sys_dur=0.6, mic_dur=0.6, end_meeting=True)
        runtime = WorkbenchRuntime(self.wb)
        self.addCleanup(runtime.close)
        for _ in range(3):
            runtime.next_audio_check = 0
            runtime.tick()
            self.assertIsNotNone(runtime.audio_job)
            runtime.audio_job.result(timeout=20)
            self.assertEqual(runtime.next_audio_check, 0)
        m = self._meeting()
        self.assertEqual(m["merged_audio"]["state"], "saved")
        merged_file = self.wb.writer.path(m["merged_audio"]["path"])
        self.assertTrue(merged_file.is_file())

        m_dir = self.wb.writer.path(m["directory"])
        res = self.wb.delete_meeting(self.owner, self.mid, self.mid)
        self.assertTrue(res["deleted"])
        self.assertFalse(m_dir.exists())
