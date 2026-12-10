---
title: SQLite Cold Payload Split, Deferred FTS5 Sync, and Worktree Data Isolation
category: storage-and-sqlite
date: 2026-12-10
tags:
  - sqlite
  - storage-hygiene
  - fts5
  - schema-migration
  - worktree-isolation
  - desktop-host
---

# SQLite Cold Payload Split, Deferred FTS5 Sync, and Worktree Data Isolation

## Problem & Symptoms

Read-only storage auditing against Vera's production workspace (`~/Library/Application Support/ZSJH/Workbench/workbench.sqlite3` at `99.44 MiB` / `104.27 MB` and `~/Documents/ZSJH/Meetings/` with `3,223` `.md` files) exposed five structural bottlenecks alongside four plausible-sounding optimizations that would have violated core runtime invariants if applied blindly:

1. **Zero `.app` Data Isolation Across Worktrees**: `DesktopHost.swift` hardcoded `stateDirectory` and `outputRoot` without environment overrides, causing worktree test `.app` builds to write directly into production SQLite and meeting folders.
2. **Overflow-Page Payload Bloat in Hot Tables**:
   - `334` historical `wb_question` rows still embedded scraped webpage bodies inside `result.sources[].text` (`15.06 MB` UTF-8), while `Workbench.finish()` wrote a dead write-only `wb_question_source_text` record (`29` rows, `1.94 MB`) with zero readers across the entire codebase.
   - `wb_meeting` inline `summary["result"]` accounted for `~76.1%` of `wb_meeting` bytes and accumulated unbounded `index_paths` (`2,312` `index-*.md` files, `71.7%` of all `.md` files in `Meetings/`), forcing `home()`, `update_readiness()`, `utterance()`, and `coordinator_work()` to parse multi-page JSON blobs on every poll/write.
3. **Synchronous FTS5 Double-Write on Hot `wb_segment` Captures**: `LiveStore._put("wb_segment", ...)` fired SQLite trigger `trg_wb_seg_meta_ins_v4` / `upd_v4` (`dirty = 1`) and immediately ran `_sync_segment_fts_row()` (`dirty = 0` + FTS5 `DELETE`/`INSERT`), paying twice per write and 4x across dual-pass live ASR (`rev=1` -> `rev=2`).
4. **Unfiltered Meta Table Scans & Repeated `model-usage.sqlite3` Scans**: `home()` and `update_readiness()` scanned all rows of `wb_question_meta` / `wb_document_meta` in Python; `search_meeting()` scanned full `wb_question` JSON blobs instead of `wb_question_meta`; and `read_historical_ledger()` scanned `LIMIT 10000` rows without an index on `requests(created)` or in-memory caching.

## Root Cause & Critical Guardrails Discovered

1. **JSON Document Table Without Hot/Cold Columnar Boundaries**:
   - Treating `records(kind, id, data)` as a single JSON store worked well for small metadata, but embedding multi-kilobyte `summary.result` and multi-megabyte `sources[].text` inside frequently polled parent entities pushed records past SQLite's 4 KB page threshold into overflow chains.
2. **Filesystem Migration Fence Hazard on Cloned Databases**:
   - `wb_storage` and `wb_meeting` persist absolute `output_root` paths inside SQLite rows. Any startup or compaction routine that blindly follows `m["output_root"]` from a cloned database in `/tmp` will mutate or delete real production files in `~/Documents/ZSJH/Meetings/`.
3. **Audit-Immutability Invariant on Historical Failure Diagnostics**:
   - `snapshot()` enriches legacy `failed` / `outcome_unknown` questions from `model-usage.sqlite3` under an explicit read-only contract (`test_legacy_read_timeout_is_explained_without_mutation_or_new_calls`). Persisting backfilled `error_details` back into `wb_question` during `snapshot()` violates historical state immutability.
4. **Why Four Common SQLite "Optimizations" Must Be Rejected Here**:
   - *Sharing `LiveStore._read_pool` (`timeout=10`) with fail-fast background readers (`timeout=0.008`)*: blocks realtime question detection behind writes and leaks `set_progress_handler` across pooled threads.
   - *Replacing `search_meeting()` `wb_segment` `instr()` with `wb_segment_fts` CJK bigrams*: breaks single-character, punctuation, and version-string (`v0.2.3`) literal searches.
   - *Wiping all `events` on ended meetings or dropping `ops`*: breaks `snapshot()` tail-40 `activity`, `_speech_gaps()`, `resume_import`, and V1 store contracts.
   - *Downgrading `LiveStore` `PRAGMA synchronous=FULL` to `NORMAL`*: sacrifices crash durability on the primary single-writer transcript/research store.

## Solution & Defense-in-Depth Invariants

1. **Environment Overrides & Fenced Schema Migration v2 (`DesktopHost.swift`, `workbench_cli.py`, `store.py`, `workbench.py`)**:
   - Added `VERA_WORKBENCH_STATE_DIR` / `ZSJH_WORKBENCH_STATE_DIR` and `VERA_WORKBENCH_OUTPUT_ROOT` / `ZSJH_WORKBENCH_OUTPUT_ROOT` resolution (with `~` expansion and `childEnvironment` forwarding) while keeping production defaults unchanged.
   - Added idempotent `LiveStore.run_storage_migration_v2(db)` (`PRAGMA user_version = 2`) to drop all 7 orphaned `wb_reference_*` ghost tables, strip historical `wb_question` inline `result.sources[].text`, purge `wb_question_source_text`, and split historical `wb_meeting` `summary.result` into `wb_meeting_summary`.
   - Fenced `Workbench._migrate_workbench_v2(db, configured_root)` so filesystem cleanup (`index-*.md` pruning and empty `.zsjh-temporary.sqlite3` removal) only touches paths whose `output_root` matches `configured_root`, and kept `compact_database(database)` strictly database-only.
2. **3-State Bijection for `wb_meeting_summary` Cold Split & Rolling `index-*.md` Cap**:
   - `Workbench._save()` offloads non-null `summary["result"]` to `records(kind='wb_meeting_summary', id=mid)` gated by `result_hash = sha256(encode(result))`, tracks `"has_result": True | False` vs. absent key so `_hydrate_meeting_summary()` reproduces exact pre-split dict semantics (`None` on revoked summaries vs. absent on unstarted summaries), and leaves `wb_meeting_summary` untouched on lightweight meeting saves where `"result"` is absent and `has_result` is `True`.
   - Capped active meeting `index-*.md` files at `MAX_ACTIVE_INDEX_SNAPSHOTS = 4` and pruned ended meetings down to `1` latest `index_path` (only after verifying `writer.path(index_path).is_file()`).
3. **Deferred `wb_segment` FTS5 Sync with Microsecond Partial-Index Check (`store.py`, `meeting_archive.py`, `meeting_ask_evidence.py`)**:
   - Removed synchronous `_sync_segment_fts_row` from `LiveStore._put("wb_segment")`; SQL triggers mark `wb_segment_fts_state.dirty = 1`.
   - `LiveStore.flush_dirty_segment_fts()` checks `SELECT 1 FROM wb_segment_fts_state WHERE dirty=1 LIMIT 1` via partial index `idx_wb_seg_fts_dirty` on a read-only transaction (`0` write locks when clean) and batch-syncs dirty rows at meeting end and lazily before live `MeetingAskEvidence.candidates()` / `global_candidates()`.
4. **Indexed Meta Filtering, Timestamp-Bounded Historical Ledger Lookup, & Ended-Event Compaction**:
   - Added `WHERE meeting_id IN (...)` in `home()` / `update_readiness()`, switched `search_meeting()` question search to `wb_question_meta`, added `idx_requests_created` on `ModelBudget`, bounded `read_historical_ledger()` by `[min_created, max_created]` with an in-memory cache on `Workbench`, and upgraded `compact_database()` to prune ended-meeting `coordinator.processed`, `transcript.retracted`, and `audio.level` events strictly older than the tail-40 `activity` window before `VACUUM`.
   - Verified on an isolated `/tmp` clone of production `workbench.sqlite3`: `99.44 MiB` -> `70.71 MiB` (`-28.73 MiB` / `-28.9%`), `PRAGMA integrity_check = ok`, `24/24` hydrated summaries intact.

## Prevention Rules

- Never store unbounded text/HTML or multi-kilobyte cold deliverables inline on entity rows that are scanned by `home()`, `update_readiness()`, or live capture cursors; store a content hash + boolean presence flag on the hot row and hydrate the cold `records` kind only on single-entity detail/export paths.
- Never follow persisted filesystem paths (`output_root`) inside database migrations or `compact_database()` unless they match the caller's explicitly configured runtime root—otherwise testing against a `/tmp` DB clone can mutate live user directories.
