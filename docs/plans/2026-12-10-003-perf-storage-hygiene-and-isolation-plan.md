# Storage Hygiene, Cold Payload Split, and Worktree Data Isolation

> Branch: `feat/storage-hygiene-and-isolation`
> Base Commit: `a6970a3` (`v0.2.3 build 74`)

## 1. Problem Statement & Verified Production Baseline (`ce-debug` Grounding)

### Verified Storage & Isolation Audit Findings
Read-only inspection of `~/Library/Application Support/ZSJH/Workbench/workbench.sqlite3` (`99.44 MiB` / `104.27 MB`, `PRAGMA user_version = 0`) and `~/Documents/ZSJH/Meetings/` against `main` (`a6970a3`) confirmed six high-leverage storage and performance bottlenecks:

1. **Zero Worktree / Test `.app` Isolation & Missing Ordered Schema Migration Runner**:
   - `DesktopHost.swift` hardcodes `stateDirectory` (`~/Library/Application Support/ZSJH/Workbench`) and `outputRoot` (`~/Documents/ZSJH/Meetings`) without environment overrides, so launching a test or worktree `.app` writes directly into the production database and meeting directories.
   - `PRAGMA user_version` is `0` and `wb_schema` sits at `{"version": 1}` without an ordered migration runner, leaving 7 orphaned ghost tables (`wb_reference_fts` + 5 FTS5 shadow tables + `wb_reference_chunks`) and an empty legacy `~/Documents/ZSJH/Meetings/.zsjh-temporary.sqlite3` (`0` rows).
2. **Historical Inline `result.sources[].text` & Dead Write-Only `wb_question_source_text` (`16.76 MB` UTF-8)**:
   - `334` historical `wb_question` rows still embed full scraped webpage bodies inside `result.sources[].text` (`14.82 MB` UTF-8), causing SQLite overflow-page reads whenever `snapshot()` or `claim()` loads a meeting's questions.
   - `wb_question_source_text` (`29` rows, `1.94 MB` UTF-8) is written in `Workbench.finish()` (`live/workbench.py:2128-2135`) and never read anywhere in runtime or export paths (`claims[].quote` and `wb_document` already store all grounded excerpts).
3. **`wb_meeting` Cold `summary.result` Bloat & Unbounded `index-*.md` Proliferation**:
   - `wb_meeting` embeds `summary["result"]` (`~76.1%` of `wb_meeting` bytes) and full historical `index_paths` (`~13.4%`), forcing `home()`, `update_readiness()`, `utterance()`, and `coordinator_work()` to deserialize multi-page JSON payloads on every poll/write.
   - `publish_index()` creates a new `index-{seq:08d}.md` on every state transition and never prunes superseded snapshots (`2,312` of `3,223` `.md` files in `Meetings/`, `71.7%`).
4. **Unfiltered Meta Table Scans & Repeated `model-usage.sqlite3` Full-Table Scans**:
   - `home()` and `update_readiness()` scan all rows of `wb_question_meta` and `wb_document_meta` in Python instead of filtering via indexed `WHERE meeting_id IN (...)`.
   - `search_meeting()` scans full `records(kind='wb_question')` JSON blobs instead of `wb_question_meta` (`idx_wb_q_meta_mid`), joining `records` only for the matched page.
   - `ModelBudget` lacks an index on `requests(created)`, and `read_historical_ledger()` scans `LIMIT 10000` rows on every `snapshot()` poll of a legacy `outcome_unknown` meeting without timestamp bounds or in-memory caching.
5. **Synchronous FTS5 Double-Write Tax on Hot `wb_segment` Writes**:
   - `LiveStore._put("wb_segment", ...)` fires SQLite trigger `trg_wb_seg_meta_ins_v4` / `upd_v4` (setting `wb_segment_fts_state.dirty = 1`) and then immediately calls `_sync_segment_fts_row()` synchronously (`dirty = 0` + `DELETE`/`INSERT` on `wb_segment_fts`), paying twice per write and 4x across dual-pass live capture (`rev=1` -> `rev=2`).

### Explicit Non-Goals (Rejected Misconceptions from `docs/task1210-1.md`)
1. **Keep Fail-Fast Independent Read Connections**: Do NOT replace `business_memory.py:3469` or `workbench_runtime.py:1401` (`?mode=ro`, `timeout=0.008`) with `LiveStore._read_pool` (`timeout=10`, shared `set_progress_handler`).
2. **Keep Exact Substring Matching on `wb_segment` in `search_meeting()`**: Do NOT replace `instr(lower(...))` on `wb_segment` with `wb_segment_fts` CJK bigrams (would break single-char, punctuation, and version-string literal searches).
3. **Keep `events` Audit / Tail-40 / ASR Gaps & `ops` Table**: Do NOT wipe all `events` for ended meetings or drop `ops`.
4. **Keep `PRAGMA synchronous=FULL` on `LiveStore`**: Do NOT downgrade durability for the primary meeting store.

## 2. Bounded Implementation Units (`ce-plan`)

### `U1` — Environment / Worktree Data Isolation & Ordered Schema Migration Runner
- **Target Files**:
  - `native/Sources/DesktopHost/DesktopHost.swift`
  - `live/workbench_cli.py`
  - `live/store.py`
  - `live/workbench.py`
- **Design & Invariants**:
  - Support `VERA_WORKBENCH_STATE_DIR` / `ZSJH_WORKBENCH_STATE_DIR` and `VERA_WORKBENCH_OUTPUT_ROOT` / `ZSJH_WORKBENCH_OUTPUT_ROOT` in both `DesktopHost.swift` (including `childEnvironment` forwarding and `~` expansion) and `live/workbench_cli.py` CLI defaults, preserving 100% unchanged production defaults when unset.
  - Introduce `SCHEMA_USER_VERSION = 2` (`PRAGMA user_version = 2`) in `LiveStore` (`run_storage_migration_v2(db)`) and `{"version": 2}` in `wb_schema`:
    - Drop the 7 orphaned ghost tables (`wb_reference_fts`, shadow tables `_config/_content/_data/_docsize/_idx`, and `wb_reference_chunks`).
    - In `Workbench` migration v2, inspect `Path(output_root) / ".zsjh-temporary.sqlite3"` and unlink it (plus `-wal`/`-shm`) strictly when `temporary_files` is absent or has `0` rows.

### `U2` — Retire Write-Only `wb_question_source_text` & Strip Cold `result.sources[].text`
- **Target Files**:
  - `live/workbench.py`
  - `live/store.py`
  - `tests/test_performance_optimizations.py`
- **Design & Invariants**:
  - Remove `wb_question_source_text` writes from `Workbench.finish()` (`live/workbench.py:2128-2135`), retaining defensive `DELETE` in `edit()` / `delete_meeting()`.
  - In `LiveStore.run_storage_migration_v2(db)`, strip `"text"` from `result.sources[]` across all historical `wb_question` rows while keeping `id`, `url`, `title`, `read_status`, `claims[].quote`, and `wb_document` untouched, and `DELETE FROM records WHERE kind='wb_question_source_text'`.
  - Update `tests/test_performance_optimizations.py` to assert `sources[].text` stripping and `0` rows in `wb_question_source_text`.

### `U3` — `wb_meeting` Cold `summary.result` Split & `index-*.md` Snapshot Pruning
- **Target Files**:
  - `live/store.py`
  - `live/workbench.py`
  - `live/meeting_archive.py`
  - `live/memory_preferences.py`
  - `live/meeting_ask_evidence.py`
- **Design & Invariants**:
  - Split `summary["result"]` into `records(kind='wb_meeting_summary', id=mid)`:
    - Preserve exact 3-state semantics between persisted `wb_meeting` and hydrated `m`:
      1. `"result"` never set (e.g., fresh `pending`/`local_only` summary): persisted `summary` omits `"has_result"` and `"result_hash"`, any prior `wb_meeting_summary` row is deleted, and hydration leaves `"result"` absent.
      2. `"result"` explicitly `None` (e.g., `finish_summary` after revocation/failure): persisted `summary` stores `"has_result": False` (without `"result"`), deletes `wb_meeting_summary`, and hydration sets `summary["result"] = None`.
      3. `"result"` is a dict: compute `result_hash = sha256(encode(result))`, write `wb_meeting_summary` only when `summary.get("result_hash") != result_hash or summary.get("has_result") is not True`, persist `"has_result": True, "result_hash": result_hash` without `"result"` in `wb_meeting`, keep `"result"` in caller's in-memory `m`, and hydrate from `wb_meeting_summary` on single-meeting summary readers (`snapshot`, `archive_meeting`, `summary_work`, `finish_summary`, `retry_summary`, `meeting_file`, `memory_learning_sources`, `summary_revisions`, `edit_summary_revision`, `MeetingAskEvidence._select` when `overview=True`).
      4. When `"result"` is absent on `m["summary"]` and `summary.get("has_result") is True` (lightweight meeting updates such as `utterance`, `rename_meeting`, `coordinator_work`), `_save()` leaves `wb_meeting_summary` untouched with zero extra SQL writes.
    - Cascade-delete `wb_meeting_summary` in `delete_meeting()`, and check `summary.get("result") or summary.get("has_result")` in `recover()` and `MemoryPreferences.feedback()`.
  - Prune superseded `index-*.md` files:
    - Active meetings retain up to the latest `4` snapshots (`MAX_ACTIVE_INDEX_SNAPSHOTS = 4`).
    - Ended meetings retain only the single latest `m["index_path"]` (`1` snapshot), unlinking older `index-*.md` files only after verifying `writer.path(m["index_path"]).is_file()`.
    - Run historical `index-*.md` pruning in `Workbench` migration v2 and on `ended` transition (`archive_meeting` / `publish_index`).

### `U4` — Indexed `WHERE` Filtering & Bounded Historical Failure Ledger Lookup
- **Target Files**:
  - `live/workbench.py`
  - `live/model_budget.py`
  - `live/failure_diagnostics.py`
- **Design & Invariants**:
  - Filter `wb_question_meta` and `wb_document_meta` via `WHERE meeting_id IN (...)` (chunked by 200) in `home()` and `update_readiness()`.
  - Switch `search_meeting()` question search to `wb_question_meta` (`WHERE qm.meeting_id=? AND qm.state!='superseded' AND instr(lower(qm.title), lower(?))>0`), joining `records` only for the `LIMIT 21 OFFSET ?` page.
  - Add `CREATE INDEX IF NOT EXISTS idx_requests_created ON requests(created)` in `ModelBudget`.
  - Preserve `snapshot()` read-only invariant (`test_legacy_read_timeout_is_explained_without_mutation_or_new_calls`): add optional `[min_created, max_created]` range filtering to `read_historical_ledger()`, skip opening `model-usage.sqlite3` when no `research.synthesizing` failure window exists, and cache computed legacy failure diagnostics in memory on `Workbench` keyed by `(qid, version, generation, updated_at, state, ledger_mtime_ns)`.

### `U5` — Defer `wb_segment` FTS5 Sync Out of Hot `_put` Writes
- **Target Files**:
  - `live/store.py`
  - `live/meeting_archive.py`
  - `live/meeting_ask_evidence.py`
- **Design & Invariants**:
  - Remove synchronous `LiveStore._sync_segment_fts_row(db, key, data)` from `LiveStore._put()`.
  - Add `LiveStore.flush_dirty_segment_fts()` using fast read-only partial-index check (`SELECT 1 FROM wb_segment_fts_state WHERE dirty=1 LIMIT 1` via `idx_wb_seg_fts_dirty`) followed by `sync_dirty_segment_fts(db)` only when dirty rows exist.
  - Flush dirty segment FTS in `MeetingArchive.archive_meeting()` when `m["state"] == "ended"` (plus `optimize_segment_fts` on meeting end) and lazily at the entry of `MeetingAskEvidence.candidates()` / `global_candidates()` when `self.archive is None`.

### `U6` — Upgraded `compact_database`, Isolated Production Clone Dry-Run & `ce-compound`
- **Target Files**:
  - `live/workbench_cli.py`
  - `tests/test_storage_hygiene.py`
  - `docs/solutions/storage-and-sqlite/2026-12-10-sqlite-payload-split-and-worktree-isolation.md`
- **Design & Invariants**:
  - Upgrade `compact_database()` to report and execute:
    1. `LiveStore.run_storage_migration_v2(db)` (ghost table drop, `wb_question` inline `sources[].text` strip, `wb_question_source_text` purge, `wb_meeting` cold `summary.result` split, `sync_dirty_segment_fts` + `optimize_segment_fts`),
    2. Legacy `transcript.interim` deletion,
    3. Ended-meeting obsolete operational event pruning (`coordinator.processed`, `transcript.retracted`, `audio.level` strictly older than each ended meeting's tail-40 `activity` window, keeping active meetings and all `transcript.final`, `asr.*`, `research.*`, `question.*`, `document.*`, `import.*`, `recording.*`, `meeting.*`, `summary.*`, `coordinator.failed` events 100% intact),
    4. `PRAGMA wal_checkpoint(TRUNCATE)` + `VACUUM`.
  - Rehearse on an isolated `/tmp` clone of production `workbench.sqlite3` (never touching live production files) and delete `/tmp` clone after recording exact before/after metrics.
