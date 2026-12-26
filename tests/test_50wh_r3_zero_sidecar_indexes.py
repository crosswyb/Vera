"""50WH Round-3 Group 5 regression, EXPLAIN QUERY PLAN, N-1 legacy & 4-harsh-condition tests.

Covers all 11 additive partial expression indexes + WITH RECURSIVE loose index scan:
  1. Ask: idx_wb_ask_turn_single_mid, idx_wb_ask_turn_multi_or_legacy, idx_wb_ask_turn_active_artifact
  2. Obsidian: idx_wb_obs_art_mtok, idx_wb_obs_art_xmid, idx_wb_obs_art_know_sources, idx_wb_obs_bind_reusable
  3. SpeakerCleanup: WITH RECURSIVE _meeting_has_records (zero schema), idx_wb_spk_owner_rec + owner_available cache
  4. SpeakerProfiles & ConfirmedEvidence: _all literal SQL, idx_wb_spk_sample_proj_active, N+1 elimination,
     idx_wb_spk_ev_hist_active, idx_wb_spk_ev_link_person
"""

from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import statistics
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from live.obsidian_files import VaultFS
from live.obsidian_relations import bindings as obsidian_bindings, projected as obsidian_projected
from live.obsidian_render import opaque
from live.obsidian_suppression import NEG, preserve as obsidian_preserve
from live.obsidian_vault import ART, GRANT, REL, VaultService
from live.speaker_cleanup import NAMED_READING, PROFILE, SAMPLE, SPEAKER_GRANT, SpeakerCleanup
from live.speaker_confirmed_evidence import (
    HISTORY,
    HISTORY_PURPOSE,
    LINK,
    PERSON,
    EvidenceForget,
    SpeakerConfirmedEvidence,
)
from live.speaker_live_match_qa import SpeakerLiveMatchQA
from live.speaker_match_qa import SpeakerMatchQA
from live.speaker_profiles import MATCH_SCOPE, SpeakerProfiles, _active_samples, _all, _owner_samples
from live.speaker_restore_fence import install_speaker_restore_fence
from live.store import (
    SCHEMA_USER_VERSION,
    LiveStore,
    WB_ASK_TURN_ACTIVE_ARTIFACT_WHERE,
    WB_ASK_TURN_MULTI_OR_LEGACY_WHERE,
    WB_ASK_TURN_SINGLE_MID_WHERE,
    WB_OBS_ART_KNOW_SOURCES_WHERE,
    WB_OBS_ART_MTOK_WHERE,
    WB_OBS_ART_XMID_WHERE,
    WB_OBS_BIND_REUSABLE_WHERE,
    WB_SPK_EV_HIST_ACTIVE_WHERE,
    WB_SPK_EV_LINK_PERSON_WHERE,
    WB_SPK_OWNER_LOOKUP,
    WB_SPK_SAMPLE_ACTIVE_WHERE,
)
from tests.workbench_search_fixture import create_app


NEW_INDEXES = (
    "idx_wb_ask_turn_single_mid",
    "idx_wb_ask_turn_multi_or_legacy",
    "idx_wb_ask_turn_active_artifact",
    "idx_wb_obs_art_mtok",
    "idx_wb_obs_art_xmid",
    "idx_wb_obs_art_know_sources",
    "idx_wb_obs_bind_reusable",
    "idx_wb_spk_owner_rec",
    "idx_wb_spk_sample_proj_active",
    "idx_wb_spk_ev_hist_active",
    "idx_wb_spk_ev_link_person",
)


def _explain(db, sql, params=()):
    return " | ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql, params))


def _median_ms(fn, *, iters=5, warmup=1):
    for _ in range(warmup):
        fn()
    samples = []
    for _ in range(iters):
        t0 = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t0) * 1000.0)
    return statistics.median(samples)


class ZeroSidecarIndexesR3Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.db_path = self.root / "state.sqlite3"
        self.speech_token = "synthetic-speech-token-r3-1234567890"
        self.app = create_app(
            self.db_path,
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / "meetings",
                "WORKBENCH_SPEECH_TOKEN": self.speech_token,
                "WORKBENCH_SPEAKER_LOCAL_TOKEN": "synthetic-speaker-local-token-r3-123456",
                "WORKBENCH_CAPABILITIES": {
                    "model_enabled": True,
                    "search_enabled": True,
                    "minutes_v2": True,
                    "audio_enabled": True,
                },
            },
        )
        self.store = self.app.extensions["live_store"]
        self.wb = self.app.extensions["workbench"]
        self.seed = self.store.seed(fixture=True)
        self.owner_token = self.seed["members"][0]["token"]
        self.agent_token = self.seed["members"][3]["token"]
        self.owner = self.store.authenticate(self.owner_token)
        self.agent = self.store.authenticate(self.agent_token)
        self.pid = self.owner["project_id"]
        self.uid = self.owner["id"]
        self.client = self.app.test_client()
        self.owner_h = {"Authorization": f"Bearer {self.owner_token}"}
        self.native_h = {**self.owner_h, "X-ZSJH-Speech-Token": self.speech_token}
        self.addCleanup(self.store.close)

    def _seed_ended_meeting(self, db, mid, *, title="合成会议"):
        self.store._put(
            db,
            "wb_meeting",
            mid,
            {
                "id": mid,
                "project_id": self.pid,
                "title": title,
                "state": "ended",
                "data_scope": "synthetic",
                "generation": 1,
                "directory": mid,
                "output_root": str(self.root / "meetings"),
                "ended_at": time.time() - 60,
            },
        )

    def _seed_vault(self, db, vid, vault_dir):
        vault_dir.mkdir(parents=True, exist_ok=True)
        st = vault_dir.stat()
        self.store._put(
            db,
            GRANT,
            vid,
            {
                "id": vid,
                "project_id": self.pid,
                "owner": self.uid,
                "name": "SyntheticVault",
                "root": str(vault_dir),
                "identity": [st.st_dev, st.st_ino],
                "epoch": 1,
                "enabled": True,
                "paused": False,
                "auto": False,
                "outputs": ["minutes", "personal", "knowledge", "transcript"],
                "match_folders": ["Entities", "Meetings"],
                "read_folders": [],
                "folder": "Meetings",
                "folders": {},
                "template": "default",
                "template_sections": [],
                "template_layout": {},
                "quotes": True,
                "shared": False,
                "purposes": ["ask"],
                "knowledge_modes": {},
            },
        )

    # ------------------------------------------------------------------
    # 1. Zero sidecar tables/triggers/user_version + N-1 upgrade + EXPLAIN
    # ------------------------------------------------------------------
    def test_early_ask_partial_indexes_upgrade_once_without_rewriting_turns(self):
        with self.store.transaction() as db:
            for name, comparison in (("single_mid", "=1"), ("multi_or_legacy", "!=1")):
                db.execute(f"DROP INDEX idx_wb_ask_turn_{name}")
                db.execute(f"""CREATE INDEX idx_wb_ask_turn_{name}
                    ON records(json_extract(data,'$.project'), id) WHERE kind='wb_ask_turn'
                    AND json_array_length(data,'$.source_meeting_ids'){comparison}""")
            row = json.dumps({"project": self.pid, "source_meeting_ids": ["old"], "meeting_id": "new"})
            db.execute("INSERT INTO records VALUES ('wb_ask_turn','session:turn',?)", (row,))
        self.store.close()
        for attempt in range(2):
            store = LiveStore(self.db_path)
            try:
                with store.read_transaction(fenced=True) as db:
                    version = db.execute("PRAGMA schema_version").fetchone()[0]
                    indexed = db.execute(
                        "SELECT data FROM records INDEXED BY idx_wb_ask_turn_multi_or_legacy"
                        f" WHERE {WB_ASK_TURN_MULTI_OR_LEGACY_WHERE} AND id='session:turn'"
                    ).fetchall()
                    self.assertEqual([row], [item[0] for item in indexed])
                    if attempt:
                        self.assertEqual(first_version, version)
                    first_version = version
            finally:
                store.close()

    def test_01_zero_sidecar_schema_upgrade_and_explain_all_11_indexes(self):
        with self.store.read_transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_USER_VERSION)
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            triggers = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
            for forbidden in ("wb_ask_turn_mid", "wb_obs_art_mid", "wb_spk_owner_sidecar"):
                self.assertNotIn(forbidden, tables)
            for trg in triggers:
                self.assertNotIn("ask_turn", trg)
                self.assertNotIn("obs_art", trg)

        # Populate representative skewed rows across all kinds and downgrade to N-1 indexes
        vid = "v-plan"
        with self.store.transaction() as db:
            rows = []
            for i in range(400):
                mid = f"m-{i % 40:03d}"
                rows.append((
                    "wb_ask_turn",
                    f"sess-{i % 40:03d}:t-{i:04d}",
                    json.dumps({
                        "turn_id": f"t-{i:04d}",
                        "project": self.pid,
                        "status": "answered",
                        "meeting_id": mid,
                        "source_meeting_ids": [mid],
                        "provenance": [{"meeting_id": mid, "segment_id": f"s-{i % 10}", "revision": 1}],
                    }),
                ))
                rows.append((
                    ART,
                    f"art-{i:04d}",
                    json.dumps({
                        "id": f"art-{i:04d}",
                        "project_id": self.pid,
                        "owner": self.uid,
                        "vault_id": vid,
                        "meeting_id": mid,
                        "kind": "minutes",
                        "state": "written",
                        "meeting_token": opaque(vid, mid, "meeting"),
                        "sources": {f"anc{i:04d}": {"segment_id": "s1", "revision": 1}},
                    }),
                ))
                rows.append((
                    REL,
                    f"bind-{i:04d}",
                    json.dumps({
                        "id": f"bind-{i:04d}",
                        "project_id": self.pid,
                        "owner": self.uid,
                        "vault_id": vid,
                        "meeting_id": mid,
                        "scope": "reusable" if i < 5 else "meeting",
                    }),
                ))
                rows.append((
                    SAMPLE,
                    f"{i:032x}",
                    json.dumps({
                        "project_id": self.pid,
                        "owner_id": self.uid if i < 8 else "other-owner",
                        "profile_id": f"{(i % 8):032x}",
                        "meeting_id": mid,
                        "state": "active" if i < 8 else "removed",
                    }),
                ))
                rows.append((
                    "wb_speaker_local_label",
                    f"{mid}:seg-{i:04d}",
                    json.dumps({"project_id": self.pid, "meeting_id": mid}),
                ))
                rows.append((
                    HISTORY,
                    f"{mid}:per-{i:04d}",
                    json.dumps({
                        "project_id": self.pid,
                        "owner_id": self.uid,
                        "meeting_id": mid,
                        "person_id": f"per-{i % 15:03d}",
                        "purpose": HISTORY_PURPOSE,
                        "enabled": i < 4,
                        "expires_at": 9999999999 if i < 4 else 0,
                    }),
                ))
                link_doc = {"project_id": self.pid, "owner_id": self.uid, "meeting_id": mid, "active": i < 12}
                if i < 12:
                    link_doc["person_id"] = f"per-{i % 6:03d}"
                rows.append((LINK, f"{mid}:lnk-{i:04d}", json.dumps(link_doc)))
            rows.append((
                "wb_ask_turn",
                "sess-multi:t1",
                json.dumps({"turn_id": "t1", "project": self.pid, "status": "answered", "source_meeting_ids": ["m-001", "m-002"], "provenance": [{"meeting_id": "m-001", "segment_id": "s1", "revision": 1}]}),
            ))
            rows.append((
                "wb_ask_turn",
                "sess-art:t1",
                json.dumps({"turn_id": "t1", "project": self.pid, "status": "answered", "artifact_receipt": "rcpt-1", "source_meeting_ids": []}),
            ))
            rows.append((
                ART,
                "kart-xmid",
                json.dumps({
                    "id": "kart-xmid",
                    "project_id": self.pid,
                    "owner": self.uid,
                    "vault_id": vid,
                    "meeting_id": "m-002",
                    "kind": "knowledge",
                    "state": "written",
                    "meeting_token": opaque(vid, "m-002", "meeting"),
                    "knowledge_sources": ["m-001", "m-002"],
                    "sources": {"kanc01": {"segment_id": "s1", "revision": 1, "source_mid": "m-001"}},
                }),
            ))
            db.executemany("INSERT OR REPLACE INTO records VALUES (?,?,?)", rows)
            for idx in NEW_INDEXES:
                db.execute(f"DROP INDEX IF EXISTS {idx}")

        # Re-open LiveStore: N-1 -> N upgrade creates all 11 indexes and runs _analyze_if_populated
        self.store.close()
        reopened = LiveStore(self.db_path)
        self.addCleanup(reopened.close)

        # The plan matrix reads Obsidian rows and the speaker cleanup recursive CTE.
        with reopened.read_transaction(fenced=True) as db:
            existing = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            for idx in NEW_INDEXES:
                self.assertIn(idx, existing, f"Missing upgraded index: {idx}")
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_USER_VERSION)

            # Verify EXPLAIN QUERY PLAN for all 11 indexes + recursive CTE (no USING COVERING INDEX hardcoding!)
            plan_checks = [
                (
                    "idx_wb_ask_turn_single_mid",
                    f"SELECT id, data FROM records WHERE {WB_ASK_TURN_SINGLE_MID_WHERE}"
                    " AND json_extract(data,'$.project')=? AND json_extract(data,'$.source_meeting_ids[0]')=?",
                    (self.pid, "m-001"),
                ),
                (
                    "idx_wb_ask_turn_multi_or_legacy",
                    f"SELECT id, data FROM records WHERE {WB_ASK_TURN_MULTI_OR_LEGACY_WHERE}"
                    " AND json_extract(data,'$.project')=? AND instr(data,?)>0",
                    (self.pid, "m-001"),
                ),
                (
                    "idx_wb_ask_turn_active_artifact",
                    f"SELECT id, data FROM records WHERE {WB_ASK_TURN_ACTIVE_ARTIFACT_WHERE}"
                    " AND json_extract(data,'$.project')=?",
                    (self.pid,),
                ),
                (
                    "idx_wb_obs_art_mtok",
                    f"SELECT id, data FROM records WHERE {WB_OBS_ART_MTOK_WHERE}"
                    " AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner')=?"
                    " AND json_extract(data,'$.meeting_token')=?",
                    (self.pid, self.uid, opaque(vid, "m-001", "meeting")),
                ),
                (
                    "idx_wb_obs_art_xmid",
                    f"SELECT id, data FROM records WHERE {WB_OBS_ART_XMID_WHERE}"
                    " AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner')=?"
                    " AND instr(data,?)>0 AND json_type(data,'$.sources.'||?) IS NOT NULL",
                    (self.pid, self.uid, "kanc01", "kanc01"),
                ),
                (
                    "idx_wb_obs_art_know_sources",
                    "SELECT id, data FROM records WHERE kind='wb_obsidian_artifact'"
                    " AND json_extract(data,'$.meeting_id')=? AND json_extract(data,'$.project_id')=?"
                    f" UNION ALL SELECT id, data FROM records WHERE {WB_OBS_ART_KNOW_SOURCES_WHERE}"
                    " AND json_extract(data,'$.project_id')=? AND instr(data,?)>0"
                    " AND EXISTS (SELECT 1 FROM json_each(records.data,'$.knowledge_sources') WHERE value=?)",
                    ("m-001", self.pid, self.pid, "m-001", "m-001"),
                ),
                (
                    "idx_wb_obs_bind_reusable",
                    f"SELECT data FROM records WHERE {WB_OBS_BIND_REUSABLE_WHERE}"
                    " AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner')=?"
                    " AND json_extract(data,'$.vault_id')=? ORDER BY id",
                    (self.pid, self.uid, vid),
                ),
                (
                    "idx_wb_spk_owner_rec",
                    f"SELECT 1 FROM records WHERE {WB_SPK_OWNER_LOOKUP} LIMIT 1",
                    (self.pid, self.uid),
                ),
                (
                    "idx_wb_spk_sample_proj_active",
                    f"SELECT id, data FROM records WHERE {WB_SPK_SAMPLE_ACTIVE_WHERE}"
                    " AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.state')=?",
                    (self.pid, "active"),
                ),
                (
                    "idx_wb_spk_ev_hist_active",
                    f"SELECT DISTINCT json_extract(data,'$.meeting_id') FROM records"
                    f" WHERE {WB_SPK_EV_HIST_ACTIVE_WHERE}"
                    " AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner_id')=?"
                    " AND json_extract(data,'$.purpose')=? AND json_extract(data,'$.expires_at')>?"
                    " ORDER BY 1 LIMIT 13",
                    (self.pid, self.uid, HISTORY_PURPOSE, 100),
                ),
                (
                    "idx_wb_spk_ev_link_person",
                    f"SELECT id, data FROM records WHERE {WB_SPK_EV_LINK_PERSON_WHERE}"
                    " AND kind='wb_speaker_evidence_link'"
                    " AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner_id')=?"
                    " AND json_extract(data,'$.person_id')=?",
                    (self.pid, self.uid, "per-001"),
                ),
            ]
            for expected_idx, sql, params in plan_checks:
                plan = _explain(db, sql, params)
                self.assertNotIn("SCAN records", plan, f"Full table scan in {expected_idx}: {plan}")
                self.assertIn(expected_idx, plan, f"Expected {expected_idx} in plan: {plan}")

            # Verify UNION ALL left branch also hits idx_records_meeting_id
            ks_plan = _explain(db, plan_checks[5][1], plan_checks[5][2])
            self.assertIn("idx_records_meeting_id", ks_plan)

            # Verify SpeakerCleanup._meeting_has_records WITH RECURSIVE loose index scan
            mhr_plan = _explain(
                db,
                """WITH RECURSIVE spk_kinds(k) AS (
                    SELECT (SELECT kind FROM records WHERE kind >= 'wb_speaker_' AND kind < 'wb_speaker`' ORDER BY kind LIMIT 1)
                    UNION ALL
                    SELECT (SELECT kind FROM records WHERE kind > spk_kinds.k AND kind < 'wb_speaker`' ORDER BY kind LIMIT 1)
                    FROM spk_kinds WHERE spk_kinds.k IS NOT NULL
                )
                SELECT 1 FROM spk_kinds
                WHERE spk_kinds.k IS NOT NULL AND (
                    EXISTS (SELECT 1 FROM records r WHERE r.kind = spk_kinds.k AND r.id = ? AND json_extract(r.data,'$.project_id') = ?)
                    OR EXISTS (SELECT 1 FROM records r WHERE r.kind = spk_kinds.k AND r.id >= ? AND r.id < ? AND json_extract(r.data,'$.project_id') = ?)
                    OR EXISTS (SELECT 1 FROM records r WHERE r.kind = spk_kinds.k AND json_extract(r.data,'$.meeting_id') = ? AND json_extract(r.data,'$.project_id') = ?)
                ) LIMIT 1""",
                ("m-001", self.pid, "m-001:", "m-001;", self.pid, "m-001", self.pid),
            )
            self.assertNotIn("SCAN records", mhr_plan)
            self.assertIn("sqlite_autoindex_records_1", mhr_plan)
            self.assertIn("idx_records_meeting_id", mhr_plan)

    # ------------------------------------------------------------------
    # 2. Ask purge_segments / purge_segment / purge_meeting N-1 legacy
    # ------------------------------------------------------------------
    def test_purge_decodes_identifiers_in_legacy_json(self):
        mid = "m-original"
        ref = {"meeting_id": mid, "segment_id": "clip/1", "revision": 3}
        with self.store.transaction() as db:
            for name, ids in (("legacy", None), ("multi", [mid, "m-other"]), ("single", [mid])):
                turn = {"turn_id": "1", "project": self.pid, "status": "answered", "sequence": 1,
                        "question": "保留范围", "answer": "过期内容", "provenance": [ref]}
                if ids:
                    turn["source_meeting_ids"] = ids
                raw = json.dumps(turn).replace(mid, r"m\u002doriginal").replace("clip/1", r"clip\/1")
                self.assertEqual(json.loads(raw), turn)
                db.execute("INSERT INTO records VALUES ('wb_ask_turn',?,?)", (name + ":1", raw))
            self.wb.meeting_ask.purge_segment(db, mid, self.pid, "clip/1", 3)
            for name in ("legacy", "multi", "single"):
                with self.subTest(name=name):
                    self.assertEqual(self.store._get(db, "wb_ask_turn", name + ":1")["status"], "forgotten")
            db.execute("UPDATE records SET data=replace(data,?,?) WHERE kind='wb_ask_turn'",
                       (mid, r"m\u002doriginal"))
            self.wb.meeting_ask.purge_meeting(db, mid, self.pid)
            for name in ("legacy", "multi", "single"):
                with self.subTest(deleted=name):
                    self.assertEqual(self.store._get(db, "wb_ask_turn", name + ":1")["question"], "")

    def test_purge_rechecks_stale_single_source_without_deleting_unrelated_turns(self):
        ask = self.wb.meeting_ask
        mid, other = "m-target", "m-other"
        ref = {"meeting_id": mid, "segment_id": "clip/1", "revision": 3}
        affected = {
            "segment": {"provenance": [ref]},
            "revision": {"provenance": [{**ref, "revision": 4}]},
            "scope": {"meeting_id": mid},
            "source": {"source": mid},
            "citation": {"citations": [ref]},
            "coverage": {"coverage": [{"meeting_id": mid}]},
            "authorization": {"authorized_sources": {mid: {"version": 1}}},
            "null-id": {"source_meeting_ids": [None], "provenance": [ref]},
            "late-coverage": {"coverage": [{"meeting_id": other}, {"meeting_id": mid}]},
            "mixed-grants": {"authorized_sources": {other: {}, mid: {"version": 1}}},
            "odd-key": {"source_meeting_ids": ['x.y"z'], "authorized_sources": {mid: {}}},
        }
        unaffected = {
            "survivor": {"provenance": [{**ref, "meeting_id": other}]},
            "substring": {"meeting_id": mid + "-long", "source": mid + "-long"},
            "other-project": {"project": self.pid + "-other", "provenance": [ref]},
        }
        with self.store.transaction() as db:
            self.store._put(db, "wb_ask_session", "same", {
                "session_id": "same", "project": self.pid, "owner": self.uid, "title": "旧问题",
            })
            records = {}
            for sequence, (name, fields) in enumerate({**affected, **unaffected}.items(), 1):
                key = ("different:" if name == "other-project" else "same:") + name
                turn = {"turn_id": name, "sequence": sequence, "status": "answered",
                        "project": self.pid, "question": f"{name} {mid}", "answer": "保留或擦除",
                        "source_meeting_ids": [other], **fields}
                records[name] = key, turn
                raw = json.dumps(turn).replace(mid, r"m\u002dtarget").replace("clip/1", r"clip\/1")
                db.execute("INSERT INTO records VALUES ('wb_ask_turn',?,?)", (key, raw))

            ask.purge_segments(db, mid, self.pid, {"clip/1": 3, "clip/2": 4})
            for name, (key, original) in records.items():
                with self.subTest(segment=name):
                    current = self.store._get(db, "wb_ask_turn", key)
                    if name in {"segment", "null-id"}:
                        self.assertEqual(current["status"], "forgotten")
                        self.assertIn(mid, current["source_meeting_ids"])
                        self.assertEqual(current["question"], original["question"])
                        self.assertEqual(current["answer"], "")
                    else:
                        self.assertEqual(current, original)

            ask.purge_meeting(db, mid, self.pid)
            for name, (key, original) in records.items():
                with self.subTest(meeting=name):
                    current = self.store._get(db, "wb_ask_turn", key)
                    if name in affected:
                        self.assertEqual(current["status"], "forgotten")
                        self.assertEqual((current["question"], current["answer"]), ("", ""))
                    else:
                        self.assertEqual(current, original)
            self.assertEqual(self.store._get(db, "wb_ask_session", "same")["title"], f"survivor {mid}")

    def test_02_ask_purge_batch_forgotten_and_legacy_equivalence(self):
        ask = self.wb.meeting_ask
        mid_a, mid_b, mid_u = "m-ask-a", "m-ask-b", "会议-非ASCII-甲"

        with self.store.transaction() as db:
            # Sessions
            for sid, bound_mid, title in (
                ("s-single", mid_a, "单源旧问题"),
                ("s-legacy", None, "老数据旧问题"),
                ("s-multi", None, "跨会对比旧问题"),
                ("s-private", mid_a, "本机人物原话"),
                ("s-unicode", mid_u, "非ASCII测试"),
                ("s-art", None, "业务记忆问答"),
            ):
                self.store._put(
                    db,
                    "wb_ask_session",
                    sid,
                    {"session_id": sid, "project": self.pid, "owner": self.uid, "meeting_id": bound_mid, "title": title, "sequence": 1},
                )
            # 1) Single-source modern turn -> purge_segments marks forgotten, keeps source_meeting_ids & question
            self.store._put(
                db,
                "wb_ask_turn",
                "s-single:t1",
                {
                    "turn_id": "t1", "sequence": 1, "status": "answered", "project": self.pid,
                    "meeting_id": mid_a, "source": mid_a, "question": "单源旧问题", "answer": "旧答",
                    "provenance": [{"meeting_id": mid_a, "segment_id": "seg-1", "revision": 1}],
                    "citations": [{"meeting_id": mid_a}], "coverage": [], "authorized_sources": {mid_a: {"version": 1}},
                    "source_meeting_ids": [mid_a],
                },
            )
            # 2) Pre-upgrade legacy turn WITHOUT source_meeting_ids
            self.store._put(
                db,
                "wb_ask_turn",
                "s-legacy:t1",
                {
                    "turn_id": "t1", "sequence": 1, "status": "answered", "project": self.pid,
                    "meeting_id": None, "source": "", "question": "老数据旧问题", "answer": "老答",
                    "provenance": [{"meeting_id": mid_a, "segment_id": "seg-2", "revision": 3}],
                    "citations": [{"meeting_id": mid_a}], "coverage": [], "authorized_sources": {},
                },
            )
            # 3) Multi-source turn citing mid_a + mid_b
            self.store._put(
                db,
                "wb_ask_turn",
                "s-multi:t1",
                {
                    "turn_id": "t1", "sequence": 1, "status": "answered", "project": self.pid,
                    "meeting_id": None, "source": "", "question": "跨会对比旧问题", "answer": "对比答",
                    "provenance": [
                        {"meeting_id": mid_a, "segment_id": "seg-3", "revision": 2},
                        {"meeting_id": mid_b, "segment_id": "seg-b1", "revision": 1},
                    ],
                    "citations": [{"meeting_id": mid_a}, {"meeting_id": mid_b}],
                    "coverage": [], "authorized_sources": {mid_a: {"version": 1}, mid_b: {"version": 1}},
                    "source_meeting_ids": [mid_a, mid_b],
                },
            )
            # 4) private_speaker_read turn (source_meeting_ids=[], meeting_id=mid_a)
            self.store._put(
                db,
                "wb_ask_turn",
                "s-private:t1",
                {
                    "turn_id": "t1", "sequence": 1, "status": "answered", "project": self.pid,
                    "private_speaker_read": True, "meeting_id": mid_a, "source": "",
                    "question": "本机人物原话（未联网）", "answer": "",
                    "provenance": [], "citations": [], "coverage": [], "authorized_sources": {},
                    "source_meeting_ids": [],
                },
            )
            # 5) Non-ASCII meeting/segment id (must bypass ASCII instr safely)
            self.store._put(
                db,
                "wb_ask_turn",
                "s-unicode:t1",
                {
                    "turn_id": "t1", "sequence": 1, "status": "answered", "project": self.pid,
                    "meeting_id": mid_u, "source": mid_u, "question": "非ASCII测试", "answer": "甲答",
                    "provenance": [{"meeting_id": mid_u, "segment_id": "句-一", "revision": 1}],
                    "citations": [{"meeting_id": mid_u}], "coverage": [], "authorized_sources": {},
                },
            )
            # 6) Active artifact_receipt turn (no meeting evidence, stale receipt invalidated by purge_meeting)
            self.store._put(
                db,
                "wb_ask_turn",
                "s-art:t1",
                {
                    "turn_id": "t1", "sequence": 1, "status": "answered", "project": self.pid,
                    "meeting_id": None, "source": "", "question": "业务记忆问答", "answer": "",
                    "recipient": "r-nonexistent", "artifact_receipt": "stale-receipt", "artifact_ids": ["a1"],
                    "provenance": [], "citations": [], "coverage": [], "authorized_sources": {},
                    "source_meeting_ids": [],
                },
            )

            # Batch purge segments of mid_a (matches s-single, s-legacy, s-multi)
            ask.purge_segments(db, mid_a, self.pid, {"seg-1": 1, "seg-2": 3, "seg-3": 2})

            t_single = self.store._get(db, "wb_ask_turn", "s-single:t1")
            t_legacy = self.store._get(db, "wb_ask_turn", "s-legacy:t1")
            t_multi = self.store._get(db, "wb_ask_turn", "s-multi:t1")
            self.assertEqual(t_single["status"], "forgotten")
            self.assertEqual(t_single["question"], "单源旧问题")
            self.assertEqual(t_single["source_meeting_ids"], [mid_a])
            self.assertEqual(t_legacy["status"], "forgotten")
            self.assertIn(mid_a, t_legacy["source_meeting_ids"])
            self.assertEqual(t_multi["status"], "forgotten")
            self.assertEqual(set(t_multi["source_meeting_ids"]), {mid_a, mid_b})

            # Non-ASCII single purge_segment
            ask.purge_segment(db, mid_u, self.pid, "句-一", 1)
            self.assertEqual(self.store._get(db, "wb_ask_turn", "s-unicode:t1")["status"], "forgotten")

            # Now purge_meeting(mid_a): MUST STILL find already-forgotten s-single:t1 + s-legacy:t1 + s-multi:t1 + s-private:t1 + stale s-art:t1!
            ask.purge_meeting(db, mid_a, self.pid)
            self.assertIsNone(db.execute("SELECT 1 FROM records WHERE kind='wb_ask_session' AND id='s-single'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM records WHERE kind='wb_ask_session' AND id='s-private'").fetchone())
            self.assertEqual(self.store._get(db, "wb_ask_turn", "s-legacy:t1")["question"], "")
            self.assertEqual(self.store._get(db, "wb_ask_turn", "s-multi:t1")["question"], "")
            self.assertEqual(self.store._get(db, "wb_ask_turn", "s-art:t1")["status"], "forgotten")
            self.assertEqual(self.store._get(db, "wb_ask_session", "s-legacy")["title"], "问 Vera")
            self.assertEqual(self.store._get(db, "wb_ask_session", "s-multi")["title"], "问 Vera")
            self.assertEqual(self.store._get(db, "wb_ask_session", "s-art")["title"], "问 Vera")

            # Non-ASCII meeting purge_meeting
            ask.purge_meeting(db, mid_u, self.pid)
            self.assertIsNone(db.execute("SELECT 1 FROM records WHERE kind='wb_ask_session' AND id='s-unicode'").fetchone())

    # ------------------------------------------------------------------
    # 3. Obsidian resolve-link (modern, xmid knowledge, legacy no mtok),
    #    preserve/forget_meeting knowledge_sources, bindings vs projected
    # ------------------------------------------------------------------
    def test_03_obsidian_resolve_link_preserve_forget_and_bindings_projected(self):
        vault_dir = self.root / "vault-r3"
        vid = "v-r3"
        m1, m2, m3 = "m-obs-1", "m-obs-2", "m-obs-3"
        ent_dir = vault_dir / "Entities"
        ent_dir.mkdir(parents=True, exist_ok=True)
        ent_a = ent_dir / "alpha.md"
        ent_b = ent_dir / "beta.md"
        ent_c = ent_dir / "gamma.md"
        ent_a.write_text("# Alpha\n", encoding="utf-8")
        ent_b.write_text("# Beta\n", encoding="utf-8")
        ent_c.write_text("# Gamma\n", encoding="utf-8")

        with self.store.transaction() as db:
            self._seed_vault(db, vid, vault_dir)
            self._seed_ended_meeting(db, m1, title="Obs会议1")
            self._seed_ended_meeting(db, m2, title="Obs会议2")
            self._seed_ended_meeting(db, m3, title="Obs会议3")
            for mid, sid in ((m1, "s1"), (m2, "s2"), (m3, "s3")):
                self.store._put(
                    db,
                    "wb_segment",
                    f"{mid}:{sid}",
                    {"id": sid, "meeting_id": mid, "revision": 1, "text": f"原话-{mid}"},
                )

            # 1) Modern single-meeting artifact with meeting_token
            self.store._put(
                db,
                ART,
                "art-modern-m1",
                {
                    "id": "art-modern-m1", "project_id": self.pid, "owner": self.uid,
                    "vault_id": vid, "meeting_id": m1, "kind": "minutes", "state": "written",
                    "path": "Meetings/m1.md", "meeting_token": opaque(vid, m1, "meeting"),
                    "sources": {"ancmod1": {"segment_id": "s1", "revision": 1}},
                    "line_hashes": ["lh-mod-1"],
                },
            )
            # 2) Cross-meeting knowledge artifact (meeting_id=m2, source_mid=m1 in sources)
            self.store._put(
                db,
                ART,
                "art-know-xmid",
                {
                    "id": "art-know-xmid", "project_id": self.pid, "owner": self.uid,
                    "vault_id": vid, "meeting_id": m2, "kind": "knowledge", "state": "written",
                    "path": "Meetings/know.md", "meeting_token": opaque(vid, m2, "meeting"),
                    "knowledge_sources": [m1, m2],
                    "sources": {"ancxmid1": {"segment_id": "s1", "revision": 1, "source_mid": m1}},
                    "line_hashes": ["lh-know-1"],
                },
            )
            # 3) Legacy N-1 artifact WITHOUT meeting_token (for m3)
            self.store._put(
                db,
                ART,
                "art-legacy-m3",
                {
                    "id": "art-legacy-m3", "project_id": self.pid, "owner": self.uid,
                    "vault_id": vid, "meeting_id": m3, "kind": "minutes", "state": "written",
                    "path": "Meetings/m3.md",
                    "sources": {"ancleg3": {"segment_id": "s3", "revision": 1}},
                    "line_hashes": ["lh-leg-3"],
                },
            )

            # Bindings for projected() order contract & bindings() split
            fs = VaultFS(str(vault_dir), [vault_dir.stat().st_dev, vault_dir.stat().st_ino])
            id_a = fs.entity_identity("Entities/alpha.md")
            id_b = fs.entity_identity("Entities/beta.md")
            id_c = fs.entity_identity("Entities/gamma.md")
            # b-01 belongs to m2 (reusable), b-02 belongs to m1 (meeting), b-03 belongs to m1 (meeting)
            self.store._put(db, REL, "b-01", {
                "id": "b-01", "project_id": self.pid, "owner": self.uid, "vault_id": vid,
                "meeting_id": m2, "scope": "reusable", "path": "Entities/alpha.md", "entity": "Alpha",
                "identity": id_a[:2], "object_key": id_a,
            })
            self.store._put(db, REL, "b-02", {
                "id": "b-02", "project_id": self.pid, "owner": self.uid, "vault_id": vid,
                "meeting_id": m1, "scope": "meeting", "path": "Entities/beta.md", "entity": "Beta",
                "identity": id_b[:2], "object_key": id_b,
            })
            self.store._put(db, REL, "b-03", {
                "id": "b-03", "project_id": self.pid, "owner": self.uid, "vault_id": vid,
                "meeting_id": m1, "scope": "meeting", "path": "Entities/gamma.md", "entity": "Gamma",
                "identity": id_c[:2], "object_key": id_c,
            })

        # resolve-link checks
        r_cur = self.client.post(
            "/live/v2/vaults/resolve-link",
            json={"meeting": opaque(vid, m1, "meeting"), "anchor": "current"},
            headers=self.native_h,
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        self.assertEqual(r_cur.status_code, 200)
        self.assertEqual(r_cur.get_json(), {"meeting_id": m1})

        r_mod = self.client.post(
            "/live/v2/vaults/resolve-link",
            json={"meeting": opaque(vid, m1, "meeting"), "anchor": "ancmod1"},
            headers=self.native_h,
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        self.assertEqual(r_mod.status_code, 200)
        self.assertEqual(r_mod.get_json(), {"meeting_id": m1, "segment_id": "s1", "revision": 1})

        r_xmid = self.client.post(
            "/live/v2/vaults/resolve-link",
            json={"meeting": opaque(vid, m1, "meeting"), "anchor": "ancxmid1"},
            headers=self.native_h,
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        self.assertEqual(r_xmid.status_code, 200)
        self.assertEqual(r_xmid.get_json(), {"meeting_id": m1, "segment_id": "s1", "revision": 1})

        # Legacy missing meeting_token: both anchor="current" and anchor="ancleg3"
        r_leg_cur = self.client.post(
            "/live/v2/vaults/resolve-link",
            json={"meeting": opaque(vid, m3, "meeting"), "anchor": "current"},
            headers=self.native_h,
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        self.assertEqual(r_leg_cur.status_code, 200)
        self.assertEqual(r_leg_cur.get_json(), {"meeting_id": m3})

        r_leg_anc = self.client.post(
            "/live/v2/vaults/resolve-link",
            json={"meeting": opaque(vid, m3, "meeting"), "anchor": "ancleg3"},
            headers=self.native_h,
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        self.assertEqual(r_leg_anc.status_code, 200)
        self.assertEqual(r_leg_anc.get_json(), {"meeting_id": m3, "segment_id": "s3", "revision": 1})

        # Equivalent JSON escapes must not make old links unreachable or exclude
        # this artifact from suppression and deletion of the original meeting.
        with self.store.transaction() as db:
            db.execute("UPDATE records SET data=replace(replace(data,?,?),?,?) WHERE kind=? AND id=?",
                       (m1, r"m\u002dobs-1", "ancxmid1", r"\u0061ncxmid1", ART, "art-know-xmid"))
        with self.subTest(escaped_anchor=True):
            escaped = self.client.post(
                "/live/v2/vaults/resolve-link",
                json={"meeting": opaque(vid, m1, "meeting"), "anchor": "ancxmid1"},
                headers=self.native_h,
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
            )
            self.assertEqual(escaped.status_code, 200)
            self.assertEqual(escaped.get_json(), r_xmid.get_json())

        # Injection attempt in anchor rejected with 400
        r_bad = self.client.post(
            "/live/v2/vaults/resolve-link",
            json={"meeting": opaque(vid, m1, "meeting"), "anchor": "a' OR 1=1--"},
            headers=self.native_h,
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        self.assertEqual(r_bad.status_code, 400)

        # bindings() split & projected() order contract (b-02 is index 1 -> order 2, b-03 is index 2 -> order 3!)
        obs = self.wb.obsidian
        b_res = obsidian_bindings(obs, self.owner, m1, vid)
        self.assertEqual([x["id"] for x in b_res["items"]], ["b-02", "b-03"])
        self.assertEqual([x["id"] for x in b_res["reusable"]], ["b-01"])
        with self.store.read_transaction(fenced=True) as db:
            v = obs.grant(db, self.owner, vid)
            proj = obsidian_projected(obs, db, self.owner, m1, v)
        self.assertEqual([(p["order"], p["path"]) for p in proj], [(2, "Entities/beta.md"), (3, "Entities/gamma.md")])

        # forget_meeting(m1) + preserve(m1): m1 appears in art-modern-m1 (meeting_id) AND art-know-xmid (knowledge_sources)
        with self.store.transaction() as db:
            # Also add an artifact where m1 is BOTH meeting_id AND inside knowledge_sources (tests UNION ALL dedup!)
            self.store._put(
                db,
                ART,
                "art-both-m1",
                {
                    "id": "art-both-m1", "project_id": self.pid, "owner": self.uid,
                    "vault_id": vid, "meeting_id": m1, "kind": "knowledge", "state": "written",
                    "path": "Meetings/both.md", "meeting_token": opaque(vid, m1, "meeting"),
                    "knowledge_sources": [m1, m2], "line_hashes": ["lh-both"],
                },
            )
            VaultService.forget_meeting(db, m1, self.pid)
            self.assertIsNone(db.execute("SELECT 1 FROM records WHERE kind=? AND id='art-modern-m1'", (ART,)).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM records WHERE kind=? AND id='art-know-xmid'", (ART,)).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM records WHERE kind=? AND id='art-both-m1'", (ART,)).fetchone())
            # Unrelated m3 artifact preserved
            self.assertIsNotNone(db.execute("SELECT 1 FROM records WHERE kind=? AND id='art-legacy-m3'", (ART,)).fetchone())
            # Tombstones minted for all 3 deleted artifacts and vault epoch bumped once (1 -> 2)
            tombstones = db.execute("SELECT COUNT(*) FROM records WHERE kind=?", (NEG,)).fetchone()[0]
            self.assertEqual(tombstones, 3)
            self.assertEqual(self.store._get(db, GRANT, vid)["epoch"], 2)

    # ------------------------------------------------------------------
    # 4. SpeakerCleanup: future kind, removed exclusion, external cache invalidation & /home 304
    # ------------------------------------------------------------------
    def test_speaker_owner_lookup_falls_back_on_missing_or_legacy_partial_index(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE records(kind TEXT, data TEXT)")
        db.execute("INSERT INTO records VALUES ('wb_speaker_profile', ?)",
                   (json.dumps({"project_id": self.pid, "owner_id": self.uid}),))
        for old_index in (False, True):
            if old_index:
                db.execute("CREATE INDEX idx_wb_spk_owner_rec ON records(kind) WHERE kind='retired'")
            with self.subTest(old_index=old_index):
                self.assertTrue(SpeakerCleanup._owner_has_records(db, self.owner))
                self.assertFalse(SpeakerCleanup._owner_has_records(db, {**self.owner, "id": self.uid + " "}))
                self.assertFalse(SpeakerCleanup._owner_has_records(db, {**self.owner, "project_id": "different"}))
        db.execute("DROP TABLE records")
        with self.assertRaisesRegex(sqlite3.OperationalError, "no such table"):
            SpeakerCleanup._owner_has_records(db, self.owner)

    def test_04_speaker_cleanup_recursive_future_kind_and_home_304_invalidation(self):
        cleanup = self.wb.speaker_cleanup

        with self.store.transaction() as db:
            # Non-matching boundary kinds must NOT trigger _meeting_has_records
            self.store._put(db, "wb_speaker", "m-edge", {"project_id": self.pid, "meeting_id": "m-edge"})
            self.store._put(db, "wb_speaker`x", "m-edge", {"project_id": self.pid, "meeting_id": "m-edge"})
            # Removed sample must NOT trigger _meeting_has_records
            self.store._put(db, SAMPLE, "s-rem", {"project_id": self.pid, "meeting_id": "m-edge", "state": "removed", "owner_id": "other"})
            self.assertFalse(SpeakerCleanup._meeting_has_records(db, "m-edge", self.pid))

            # Future dynamic wb_speaker_future_v99 kind MUST be detected automatically via WITH RECURSIVE!
            self.store._put(db, "wb_speaker_future_v99", "m-fut:item1", {"project_id": self.pid})
            self.assertTrue(SpeakerCleanup._meeting_has_records(db, "m-fut", self.pid))
            self.assertFalse(SpeakerCleanup._meeting_has_records(db, "m-fut", "other-proj"))

            # Detection by exact id, prefix id, and meeting_id field
            self.store._put(db, SPEAKER_GRANT, "m-id", {"project_id": self.pid, "owner_id": "other"})
            self.store._put(db, SAMPLE, "s-act", {"project_id": self.pid, "meeting_id": "m-mid", "state": "active", "owner_id": "other"})
            self.assertTrue(SpeakerCleanup._meeting_has_records(db, "m-id", self.pid))
            self.assertTrue(SpeakerCleanup._meeting_has_records(db, "m-mid", self.pid))

        # /home 304 + owner_available version cache invalidation (in-process AND out-of-process)
        r0 = self.client.get("/live/v2/home", headers=self.owner_h, environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(r0.status_code, 200)
        self.assertNotIn("speaker_cleanup_available", r0.get_json()["capabilities"])
        etag0 = r0.headers["ETag"]
        self.assertEqual(
            self.client.get("/live/v2/home", headers={**self.owner_h, "If-None-Match": etag0}, environ_base={"REMOTE_ADDR": "127.0.0.1"}).status_code,
            304,
        )

        # In-process insert of speaker grant -> cache invalidates, /home flips to 200 with capability=True
        with self.store.transaction() as db:
            self.store._put(db, SPEAKER_GRANT, "m-own-1", {"project_id": self.pid, "owner_id": self.uid, "enabled": True, "version": 1})
        self.assertTrue(cleanup.owner_available(self.owner))
        r1 = self.client.get("/live/v2/home", headers={**self.owner_h, "If-None-Match": etag0}, environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(r1.status_code, 200)
        self.assertTrue(r1.get_json()["capabilities"].get("speaker_cleanup_available"))
        etag1 = r1.headers["ETag"]
        self.assertNotEqual(etag0, etag1)
        self.assertEqual(
            self.client.get("/live/v2/home", headers={**self.owner_h, "If-None-Match": etag1}, environ_base={"REMOTE_ADDR": "127.0.0.1"}).status_code,
            304,
        )

        # Out-of-process direct sqlite3 deletion -> PRAGMA data_version invalidates owner_available cache!
        ext = sqlite3.connect(self.db_path)
        try:
            ext.execute("DELETE FROM records WHERE kind=? AND id='m-own-1'", (SPEAKER_GRANT,))
            ext.commit()
        finally:
            ext.close()
        self.assertFalse(cleanup.owner_available(self.owner))
        r2 = self.client.get("/live/v2/home", headers={**self.owner_h, "If-None-Match": etag1}, environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(r2.status_code, 200)
        self.assertNotIn("speaker_cleanup_available", r2.get_json()["capabilities"])

    # ------------------------------------------------------------------
    # 5. SpeakerProfiles _all literal SQL, O(1) N+1 elimination & ConfirmedEvidence
    # ------------------------------------------------------------------
    def test_missing_profile_on_removed_sample_does_not_hide_other_profiles(self):
        authority = tempfile.TemporaryDirectory()
        self.addCleanup(authority.cleanup)
        fence = install_speaker_restore_fence(
            self.store, authority_root=Path(authority.name).resolve() / "authority", backup_root=self.root,
        )
        self.assertTrue(fence.initialized)
        profiles = SpeakerProfiles(SimpleNamespace(wb=self.wb, experimental=True))
        pid = "ab" * 16
        with self.store.transaction() as db:
            self.store._put(db, PROFILE, pid, {"project_id": self.pid, "owner_id": self.uid,
                                              "state": "available", "version": 1})
            removed = {"project_id": self.pid, "owner_id": self.uid, "state": "removed",
                       "version": 2, "meeting_id": "old", "physical_cleanup": "verified_removed"}
            self.store._put(db, SAMPLE, "incomplete", removed)
            self.store._put(db, SAMPLE, "related", {**removed, "profile_id": pid})
            self.store._put(db, SAMPLE, "other-owner", {**removed, "profile_id": pid, "owner_id": "other"})
        with self.subTest(view="details"):
            self.assertEqual(profiles.details(self.owner, pid)["samples"]["removed"], 1)
        with self.subTest(view="list"):
            items = profiles.list_profiles(self.owner)["profiles"]
            self.assertEqual([(item["profile_id"], item["samples"]["removed"]) for item in items], [(pid, 1)])
        with self.store.read_transaction() as db:
            self.assertEqual(self.store._get(db, SAMPLE, "incomplete"), removed)

    def test_05_speaker_profiles_n_plus_1_eliminated_and_confirmed_evidence_indexes(self):
        auth_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(auth_tmp.cleanup)
        auth_dir = Path(auth_tmp.name).resolve() / "authority"
        fence = install_speaker_restore_fence(
            self.store,
            authority_root=auth_dir,
            backup_root=self.root,
        )
        self.assertTrue(fence.initialized)
        with self.store.transaction() as db:
            self.store._put(db, "project", self.pid, {"id": self.pid, "name": "Synth", "data_scope": "synthetic"})
            self.store._put(db, "wb_meeting", "m-target", {
                "id": "m-target", "project_id": self.pid, "title": "Target", "state": "active",
                "data_scope": "synthetic", "generation": 1, "directory": "m-target",
                "output_root": str(self.root / "meetings"),
            })
            self.store._put(db, SPEAKER_GRANT, "m-target", {
                "project_id": self.pid, "owner_id": self.uid, "enabled": True, "version": 1,
            })
            self.store._put(db, MATCH_SCOPE, "m-target", {
                "project_id": self.pid, "owner_id": self.uid, "enabled": True, "version": 1,
                "speaker_grant": 1, "expires_at": int(time.time()) + 3600,
            })
            for i in range(15):
                pid_hex = f"{i + 1:032x}"
                self.store._put(db, PROFILE, pid_hex, {
                    "project_id": self.pid, "owner_id": self.uid, "state": "available", "version": 1, "inventory_version": 1,
                })
                # 1 active + 10 removed samples per profile
                self.store._put(db, SAMPLE, f"{i + 1:016x}{'a' * 16}", {
                    "profile_id": pid_hex, "project_id": self.pid, "owner_id": self.uid, "meeting_id": f"m-{i}",
                    "state": "active", "version": 1, "environment": "room",
                    "consent": {"purposes": ["match", "match_archived"], "match_meetings": ["m-target"], "expires_at": int(time.time()) + 3600},
                    "source": {"meeting_id": f"m-{i}", "segment_id": "s1", "revision": 1, "scope": ["e1", "microphone", "g1"], "source_range": [0, 4000], "recording_id": "e1:microphone", "grant": 1, "subject_generation": 1},
                })
                for j in range(10):
                    self.store._put(db, SAMPLE, f"{i + 1:016x}{j:016x}", {
                        "profile_id": pid_hex, "project_id": self.pid, "owner_id": self.uid, "meeting_id": f"m-{i}",
                        "state": "removed", "version": 2, "physical_cleanup": "verified_removed",
                    })
            # ConfirmedEvidence records: active + disabled history, active + retired links
            self.store._put(db, PERSON, "aa" * 16, {"owner_id": self.uid, "project_id": self.pid, "state": "active", "version": 1})
            for i in range(5):
                self.store._put(db, HISTORY, f"m-h{i}:{'aa' * 16}", {
                    "owner_id": self.uid, "project_id": self.pid, "meeting_id": f"m-h{i}",
                    "person_id": "aa" * 16, "purpose": HISTORY_PURPOSE,
                    "enabled": i < 2, "version": 1, "expires_at": int(time.time()) + 3600 if i < 2 else 0, "allowed": {},
                })
            self.store._put(db, LINK, "m-h0:s1", {
                "owner_id": self.uid, "project_id": self.pid, "meeting_id": "m-h0",
                "person_id": "aa" * 16, "segment_id": "s1", "revision": 1, "version": 1, "active": True,
            })
            self.store._put(db, LINK, "m-h0:s-ret", {
                "owner_id": self.uid, "project_id": self.pid, "meeting_id": "m-h0", "version": 2, "active": False,
            })

        # Fake minimal speaker facade delegating to real SpeakerProfiles / SpeakerMatchQA / SpeakerLiveMatchQA
        class _SpeakerFacade:
            experimental = True

            def __init__(self, wb):
                self.wb = wb

            def _meeting(self, db, actor, mid, role):
                return self.wb.store._get(db, "wb_meeting", mid)

            def _owner_grant(self, db, owner, mid):
                return self.wb.store._get(db, "wb_meeting", mid), self.wb.store._get(db, SPEAKER_GRANT, mid)

        speaker = _SpeakerFacade(self.wb)
        profiles = SpeakerProfiles(speaker)
        profiles._source_current = lambda db, sample: False  # isolate query count from audio file check
        match_qa = SpeakerMatchQA(profiles)
        live_qa = SpeakerLiveMatchQA(profiles)

        with self.store.read_transaction() as db:
            # Verify _all hits idx_records_meeting_id & idx_records_project_id (member)
            self.assertEqual(len(_all(db, SAMPLE, "meeting_id", "m-0")), 11)
            self.assertGreaterEqual(len(_all(db, "member", "project_id", self.pid)), 1)
            self.assertEqual(len(_active_samples(db, self.pid, state="active")), 15)
            self.assertEqual(len(_owner_samples(db, self.pid, self.uid)), 165)

            # Trace SQL queries across all 3 N+1 sites with 15 profiles -> each must run EXACTLY 1 SAMPLE query!
            for label, fn in (
                ("eligible_inventory", lambda: profiles.eligible_inventory(db, self.agent, "m-target")),
                ("match_qa._library", lambda: match_qa._library(
                    db, self.agent,
                    {"project_id": self.pid, "owner_id": self.uid, "meeting_id": "m-target"},
                    {"source_range": [0, 4000]},
                )),
                ("live_qa._gallery", lambda: live_qa._gallery(db, self.owner, "m-target")),
            ):
                sample_queries = []
                db.set_trace_callback(lambda sql, buf=sample_queries: buf.append(sql) if SAMPLE in sql else None)
                try:
                    fn()
                finally:
                    db.set_trace_callback(None)
                self.assertEqual(
                    len(sample_queries), 1,
                    f"{label} should run 1 indexed SAMPLE query across 15 profiles (not N+1), got {len(sample_queries)}",
                )

            # SpeakerConfirmedEvidence.history_candidate_ids returns only the 2 enabled future meetings
            ev = SpeakerConfirmedEvidence(speaker)
            cands = ev.history_candidate_ids(db, self.owner)
            self.assertEqual(cands, ["m-h0", "m-h1"])

        # SpeakerConfirmedEvidence.forget retires active link and deletes all 5 history rows via idx_wb_spk_ev_link_person
        ev = SpeakerConfirmedEvidence(speaker)
        res = ev.forget(self.owner, "aa" * 16, EvidenceForget(expected_version=1, confirmed=True))
        self.assertEqual(res, {"state": "removed", "version": 2})
        with self.store.read_transaction() as db:
            self.assertFalse(self.store._get(db, LINK, "m-h0:s1")["active"])
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM records WHERE kind=? AND json_extract(data,'$.person_id')=?", (HISTORY, "aa" * 16)).fetchone()[0],
                0,
            )

    # ------------------------------------------------------------------
    # 6. 4 Harsh Conditions:
    #    (a) Large DB (5k turns / 5k arts / 60k speaker rows) Before vs After
    #    (b) Low-cache constrained device (PRAGMA cache_size=-512)
    #    (c) High-concurrency interleaved readers + writers + external commit
    #    (d) Transaction rollback / mid-write exception atomicity & integrity
    # ------------------------------------------------------------------
    def test_06_four_harsh_conditions_scale_low_cache_concurrency_and_rollback(self):
        vid = "v-harsh"
        with self.store.transaction() as db:
            rows = []
            for i in range(5000):
                mid = f"m-{i % 500:04d}"
                rows.append(("wb_ask_turn", f"sess-{i % 500:04d}:t-{i:05d}", json.dumps({
                    "turn_id": f"t-{i:05d}", "sequence": i % 10 + 1, "status": "answered",
                    "project": self.pid, "meeting_id": mid, "source": mid, "question": f"Q{i}",
                    "provenance": [{"meeting_id": mid, "segment_id": f"seg-{i % 50}", "revision": 1}],
                    "citations": [{"meeting_id": mid}], "coverage": [], "authorized_sources": {},
                    "source_meeting_ids": [mid],
                }, separators=(",", ":"))))
                rows.append((ART, f"art-{i:05d}", json.dumps({
                    "id": f"art-{i:05d}", "project_id": self.pid, "owner": self.uid, "vault_id": vid,
                    "meeting_id": mid, "kind": "minutes", "state": "written",
                    "meeting_token": opaque(vid, mid, "meeting"),
                    "sources": {f"anc{i:05d}": {"segment_id": "seg-1", "revision": 1}},
                }, separators=(",", ":"))))
            for i in range(20):
                rows.append((ART, f"kart-{i:03d}", json.dumps({
                    "id": f"kart-{i:03d}", "project_id": self.pid, "owner": self.uid, "vault_id": vid,
                    "meeting_id": f"m-{i:04d}", "kind": "knowledge", "state": "written",
                    "meeting_token": opaque(vid, f"m-{i:04d}", "meeting"),
                    "knowledge_sources": [f"m-{i:04d}", f"m-{i + 100:04d}"],
                    "sources": {f"kanc{i:03d}": {"segment_id": "seg-1", "revision": 1, "source_mid": f"m-{i + 100:04d}"}},
                }, separators=(",", ":"))))
            for i in range(2000):
                mid = f"m-{i % 500:04d}"
                rows.append((REL, f"bind-{i:05d}", json.dumps({
                    "id": f"bind-{i:05d}", "project_id": self.pid, "owner": self.uid, "vault_id": vid,
                    "meeting_id": mid, "scope": "reusable" if i < 10 else "meeting",
                }, separators=(",", ":"))))
            # 60,000 speaker rows
            for i in range(40000):
                mid = f"m-{i % 500:04d}"
                rows.append(("wb_speaker_local_label", f"{mid}:seg-{i:05d}", json.dumps({
                    "project_id": self.pid, "meeting_id": mid, "owner_id": "other",
                }, separators=(",", ":"))))
            for i in range(10000):
                mid = f"m-{i % 500:04d}"
                rows.append((SAMPLE, f"{i:032x}", json.dumps({
                    "project_id": self.pid, "owner_id": "other", "profile_id": f"{(i % 20):032x}",
                    "meeting_id": mid, "state": "active" if i < 20 else "removed",
                }, separators=(",", ":"))))
            for i in range(5000):
                mid = f"m-{i % 500:04d}"
                rows.append((HISTORY, f"{mid}:per-{i:05d}", json.dumps({
                    "project_id": self.pid, "owner_id": self.uid, "meeting_id": mid,
                    "person_id": f"per-{i % 100:04d}", "purpose": HISTORY_PURPOSE,
                    "enabled": i < 4, "expires_at": 9999999999 if i < 4 else 0,
                }, separators=(",", ":"))))
                d = {"project_id": self.pid, "owner_id": self.uid, "meeting_id": mid, "active": i < 40}
                if i < 40:
                    d["person_id"] = f"per-{i % 20:04d}"
                rows.append((LINK, f"{mid}:seg-{i:05d}", json.dumps(d, separators=(",", ":"))))
            db.executemany("INSERT OR REPLACE INTO records VALUES (?,?,?)", rows)
            db.execute("ANALYZE")

        # A repair for stale single-source metadata must not rescan all
        # 5,000 unrelated modern turns on every segment or meeting removal.
        with self.store.transaction() as db:
            visits = []
            db.set_progress_handler(lambda: visits.append(1) or 0, 1000)
            try:
                ask = self.wb.meeting_ask
                ask.purge_segments(db, "absent", self.pid, {f"seg-{i}": 1 for i in range(200)})
                ask.purge_segment(db, "absent", self.pid, "seg-1", 1)
                ask.purge_meeting(db, "absent", self.pid)
            finally:
                db.set_progress_handler(None, 0)
            self.assertLess(len(visits), 20, "Ask cleanup traversed unrelated single-source turns")

        # (a) Large DB indexed latency & speedup over unindexed scan
        target_tok = opaque(vid, "m-0499", "meeting")
        with self.store.read_transaction(fenced=True) as db:
            t_old_mhr = _median_ms(lambda: db.execute(
                "SELECT 1 FROM records WHERE kind GLOB 'wb_speaker_*' AND json_extract(data,'$.project_id')=?"
                " AND (id=? OR json_extract(data,'$.meeting_id')=? OR (id>=? AND id<?))"
                " AND NOT (kind='wb_speaker_profile_sample' AND json_extract(data,'$.state')='removed') LIMIT 1",
                (self.pid, "m-none", "m-none", "m-none:", "m-none;"),
            ).fetchone(), iters=3, warmup=0)
            t_new_mhr = _median_ms(lambda: SpeakerCleanup._meeting_has_records(db, "m-none", self.pid), iters=9)
            self.assertGreater(t_old_mhr / max(t_new_mhr, 1e-6), 20.0)
            self.assertLess(t_new_mhr, 5.0)

            t_new_ohr = _median_ms(lambda: SpeakerCleanup._owner_has_records(db, {"project_id": self.pid, "id": self.uid}), iters=9)
            self.assertLess(t_new_ohr, 2.0)

            t_new_res = _median_ms(lambda: db.execute(
                f"SELECT id, data FROM records WHERE {WB_OBS_ART_MTOK_WHERE}"
                " AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.owner')=?"
                " AND json_extract(data,'$.meeting_token')=? AND instr(data,?)>0"
                " AND json_type(data,'$.sources.'||?) IS NOT NULL",
                (self.pid, self.uid, target_tok, "anc04999", "anc04999"),
            ).fetchall(), iters=9)
            self.assertLess(t_new_res, 5.0)

        # (b) Constrained low-cache device (PRAGMA cache_size=-512 -> 512 KiB)
        low_conn = sqlite3.connect(self.db_path)
        try:
            low_conn.execute("PRAGMA cache_size=-512")
            low_conn.execute("PRAGMA temp_store=MEMORY")
            low_ohr_plan = _explain(
                low_conn,
                f"SELECT 1 FROM records INDEXED BY idx_wb_spk_owner_rec WHERE {WB_SPK_OWNER_LOOKUP} LIMIT 1",
                (self.pid, self.uid),
            )
            self.assertIn("idx_wb_spk_owner_rec", low_ohr_plan)
            self.assertIn("SEARCH", low_ohr_plan)
            t_low_mhr = _median_ms(lambda: SpeakerCleanup._meeting_has_records(low_conn, "m-none", self.pid), iters=7)
            # ANALYZE sees a single owner in the partial index. Missing owners
            # must still be index seeks even on a CPU fast enough to hide a scan.
            visits = []
            low_conn.set_progress_handler(lambda: visits.append(1) or 0, 1000)
            try:
                self.assertFalse(SpeakerCleanup._owner_has_records(
                    low_conn, {"project_id": self.pid, "id": self.uid}))
                self.assertFalse(_owner_samples(low_conn, self.pid, self.uid))
            finally:
                low_conn.set_progress_handler(None, 0)
            self.assertEqual(len(visits), 0, "missing owner lookup exceeded 1000 VM steps")
            self.assertTrue(SpeakerCleanup._owner_has_records(
                low_conn, {"project_id": self.pid, "id": "other"}))
            self.assertFalse(SpeakerCleanup._owner_has_records(
                low_conn, {"project_id": self.pid + "-other", "id": "other"}))
            self.assertFalse(_owner_samples(low_conn, self.pid, "other "))
            t_low_ohr = _median_ms(lambda: SpeakerCleanup._owner_has_records(low_conn, {"project_id": self.pid, "id": self.uid}), iters=7)
            t_low_samples = _median_ms(lambda: _active_samples(low_conn, self.pid, state="active"), iters=7)
            self.assertLess(t_low_mhr, 10.0)
            self.assertLess(t_low_ohr, 5.0)
            self.assertLess(t_low_samples, 10.0)
            self.assertEqual(len(_active_samples(low_conn, self.pid, state="active")), 20)
        finally:
            low_conn.close()

        # (c) Concurrent interleaved readers & writers across Ask / Obsidian / SpeakerCleanup
        errors = []

        def reader_worker(idx):
            try:
                for step in range(15):
                    with self.store.read_transaction(fenced=True) as db:
                        SpeakerCleanup._meeting_has_records(db, f"m-{(idx + step) % 500:04d}", self.pid)
                        SpeakerCleanup._owner_has_records(db, {"project_id": self.pid, "id": self.uid})
                        _active_samples(db, self.pid, state="active")
                    self.wb.speaker_cleanup.owner_available(self.owner)
            except Exception as exc:
                errors.append(exc)

        def writer_worker():
            try:
                for step in range(8):
                    with self.store.transaction() as db:
                        mid = f"m-{step:04d}"
                        self.wb.meeting_ask.purge_segments(db, mid, self.pid, {f"seg-{k}": 1 for k in range(5)})
                        obsidian_preserve(db, mid, self.pid)
            except Exception as exc:
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=5) as pool:
            futs = [pool.submit(reader_worker, i) for i in range(4)]
            futs.append(pool.submit(writer_worker))
            for fut in futs:
                fut.result()
        self.assertEqual(errors, [])

        # (d) Transaction rollback atomicity & B-tree index integrity after mid-tx failure
        with self.store.read_transaction(fenced=True) as db:
            before_turn = self.store._get(db, "wb_ask_turn", "sess-0499:t-04999")
            before_art_cnt = db.execute("SELECT COUNT(*) FROM records WHERE kind=?", (ART,)).fetchone()[0]

        with self.assertRaises(RuntimeError):
            with self.store.transaction() as db:
                self.wb.meeting_ask.purge_meeting(db, "m-0499", self.pid)
                VaultService.forget_meeting(db, "m-0499", self.pid)
                raise RuntimeError("simulated mid-transaction crash")

        with self.store.read_transaction(fenced=True) as db:
            after_turn = self.store._get(db, "wb_ask_turn", "sess-0499:t-04999")
            after_art_cnt = db.execute("SELECT COUNT(*) FROM records WHERE kind=?", (ART,)).fetchone()[0]
            self.assertEqual(after_turn, before_turn)
            self.assertEqual(after_art_cnt, before_art_cnt)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_07_owner_has_records_falls_back_on_incompatible_index_no_query_solution(self):
        with self.store.transaction() as db:
            self.store._put(
                db,
                SPEAKER_GRANT,
                "m-incompat-1",
                {"project_id": self.pid, "owner_id": self.uid, "enabled": True, "version": 1},
            )
            # Replace idx_wb_spk_owner_rec with an incompatible predicate so SQLite raises
            # OperationalError("no query solution") whose message omits the index name.
            db.execute("DROP INDEX IF EXISTS idx_wb_spk_owner_rec")
            db.execute(
                """CREATE INDEX idx_wb_spk_owner_rec
                   ON records(json_extract(data,'$.project_id'), json_extract(data,'$.owner_id'))
                   WHERE kind='wb_speaker_grant' AND json_extract(data,'$.enabled')=1"""
            )

        with self.store.read_transaction() as db:
            with self.assertRaises(sqlite3.OperationalError) as ctx:
                db.execute(
                    f"SELECT 1 FROM records INDEXED BY idx_wb_spk_owner_rec WHERE {WB_SPK_OWNER_LOOKUP} LIMIT 1",
                    (self.pid, self.uid),
                ).fetchone()
            err_msg = str(ctx.exception).lower()
            self.assertIn("no query solution", err_msg)
            self.assertNotIn("idx_wb_spk_owner_rec", err_msg)

            self.assertIsNotNone(
                SpeakerCleanup._owner_has_records(db, {"project_id": self.pid, "id": self.uid})
            )
            self.assertIsNone(
                SpeakerCleanup._owner_has_records(db, {"project_id": self.pid, "id": "missing-owner"})
            )

        # End-to-end through owner_available() and /live/v2/home must succeed (no HTTP 500)
        self.assertTrue(self.wb.speaker_cleanup.owner_available(self.owner))
        resp = self.client.get("/live/v2/home", headers=self.owner_h, environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["capabilities"].get("speaker_cleanup_available"))

        # Missing index ("no such index: idx_wb_spk_owner_rec") also falls back cleanly
        with self.store.transaction() as db:
            db.execute("DROP INDEX IF EXISTS idx_wb_spk_owner_rec")
        with self.store.read_transaction() as db:
            self.assertIsNotNone(
                SpeakerCleanup._owner_has_records(db, {"project_id": self.pid, "id": self.uid})
            )
            self.assertIsNone(
                SpeakerCleanup._owner_has_records(db, {"project_id": self.pid, "id": "missing-owner"})
            )

        # Unrelated OperationalError (e.g., missing records table) must still propagate
        mem = sqlite3.connect(":memory:")
        try:
            with self.assertRaises(sqlite3.OperationalError):
                SpeakerCleanup._owner_has_records(mem, {"project_id": self.pid, "id": self.uid})
        finally:
            mem.close()


if __name__ == "__main__":
    unittest.main()
