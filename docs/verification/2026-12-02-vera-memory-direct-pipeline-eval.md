# Vera Memory Direct Pipeline Verification (`REVIEW_PIPELINE = 10`)

Date: 2026-12-02
Branch: `codex/vera-memory-learning-quality`
Scope: Anonymized verification of the refactored memory learning pipeline (`REVIEW_PIPELINE = 10`: single-call full-meeting direct extraction for meetings ≤ 28,000 chars, sequential chapter map-reduce for meetings > 28,000 chars) against the same 5 frozen real meetings (`m1`–`m4` dev + untouched `m6` holdout) previously evaluated under `REVIEW_PIPELINE = 9` in [2026-12-02-vera-memory-topic-pipeline-eval.md](2026-12-02-vera-memory-topic-pipeline-eval.md).

> Privacy note: This report contains only anonymized meeting aliases (`m1`–`m4`, `m6`), aggregate counts, latency, and citation-coverage ratios. No raw transcript prose, speaker names, meeting titles, local paths, or credentials are included.

## 1. Architecture Change Summary (`v9 -> v10`)

- **Pipeline simplification**: Replaced the 5-layer topic pipeline (`collect` -> `group_learning_topics` -> `review` -> `review_correction` -> `evidence_assessment`, which issued 139 requests across 5 meetings and completed 0/5) with:
  - **Direct Full-Meeting Extraction** (`total_chars <= 28,000`): 1 `direct_extract` call (`memory_phase="review"`, `thinking=enabled, reasoning_effort=high`) with chronological numbered transcript segments, optional summary hints, and confirmed manual summary revisions (`owner_summary_revision`).
  - **Chapter Map-Reduce** (`total_chars > 28,000`): sequential 22,000-char `chapter_extract` calls (`memory_phase="collect"`) followed by 1 `chapter_reduce` call (`memory_phase="review"`).
- **Schema & capacity**: Widened `MemoryItem.text` to 400 chars and `LearnedMemory.sources` / `evidence_ids` to 8 quotes (`DIRECT_MAX_EVIDENCE = 8`), supporting multi-condition decisions and verification methods without truncation.
- **Zero-false-positive hard guardrails**: Retained deterministic hard checks (`credential_instruction`, `unresolved_reference`, `quote_not_in_source`, `quantity_mismatch`, `project_mismatch`, `current_order_conflict`, `effective_date_not_supported`) with per-entry isolation; fixed `project_mismatch` false positives on generic phrases (e.g. "这个项目") when `subject` is already quoted, and added Chinese-numeral & equivalent-comparator normalization (`三个月`/`3个月`, `不超过`/`≤`, `百分之八十`/`80%`) so ASR numeral spelling does not trigger false `quantity_mismatch` rejections while genuine number/unit/comparator changes remain blocked.
- **Preserved invariants**: `QUALITY_REVISION = 10` / `quality_only` isolation, active-meeting deferral, `outcome_unknown` fail-closed non-auto-retry, grant/revocation/exclusion pruning, manual-revision invalidation, and unchanged realtime detection/verification payloads.

## 2. Five-Meeting Replay Comparison (`v9` vs `v10`)

All 5 meetings were replayed through the real product code path (`Workbench` -> `BusinessMemory.claim()` -> `WorkbenchRuntime._learn()` -> `_publish_direct()`) in isolated temporary SQLite databases using the configured provider (`deepseek-v4.1-flash` via OpenCode Go).

| Metric (5 Meetings: `m1`–`m4` + Holdout `m6`) | `v9` Topic Pipeline | `v10` Direct Pipeline | Delta |
| --- | --- | --- | --- |
| Completion rate (`status=done`) | 0 / 5 (0%) | **5 / 5 (100%)** | +100% |
| Total model requests | 139 | **5** (1 per meeting) | **-96.4%** |
| Total wall-clock time | ~160+ min | **13.1 min** (112s–185s / meeting) | **>12x faster** |
| Published ready entries | Incomplete / partial | **46** (all 3 kinds in every meeting) | Stable |
| Single-entry 100% exact citation hits (15 core targets) | 0 / 15 | **5 / 15** (Holdout `m6`: **3 / 3**) | +5 |
| Single-entry near (±2 segs) full hits (15 core targets) | 0 / 15 | **8 / 15** | +8 |
| Across-all 100% exact citation hits (15 core targets) | — | **7 / 15** | — |
| Core targets with ≥1 exact citation hit | — | **14 / 15** | — |

### Per-Meeting Breakdown (`v10` Final Replay)

| Meeting | Split | Status | Reqs | Elapsed | Ready Entries (`term`/`rule`/`verif`) | Guardrail Rejections | `term` (exact / near / all) | `decision` (exact / near / all) | `verify` (exact / near / all) | `discard` (exact) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `m1` | Dev | `done` | 1 | 129.2s | 8 (2 / 5 / 1) | none | 1/3 / 2/3 / 2/3 | 2/3 / **3/3** / 2/3 | 1/3 / 2/3 / 1/3 | 0/2 |
| `m2` | Dev | `done` | 1 | 179.2s | 10 (3 / 5 / 2) | `quantity_mismatch: 2` | **2/2** / **2/2** / **2/2** | **2/2** / **2/2** / **2/2** | 0/2 / 0/2 / 0/2 | 0/2 |
| `m3` | Dev | `done` | 1 | 179.2s | 10 (2 / 7 / 1) | `quantity_mismatch: 1` | 1/3 / 2/3 / 1/3 | 2/3 / 2/3 / 2/3 | 3/4 / **4/4** / 3/4 | 2/3* |
| `m4` | Dev | `done` | 1 | 185.5s | 7 (3 / 3 / 1) | none | 2/3 / 2/3 / **3/3** | 3/4 / 3/4 / **4/4** | 2/3 / **3/3** / 2/3 | 0/4 |
| `m6` | **Holdout** | `done` | 1 | 112.3s | 11 (2 / 7 / 2) | none | **1/1** / **1/1** / **1/1** | **4/4** / **4/4** / **4/4** | **2/2** / **2/2** / **2/2** | 1/3 |

\* Note on `m3` `discard` (2/3): In the frozen dataset, all 3 `m3` `discard` evidence segments are shared with `m3` core targets (`shared_with_core = 3/3`), so citation overlap reflects the valid `verification` entry citing those shared segments rather than publishing a discarded proposal.

## 3. Ask & Product Integration Verification

- `tests/test_memory_learning_quality_product_replay.py`: Passed end-to-end paired Ask replay, alias hint expansion, revocation-before/after-dispatch handling, and frozen blind-comparison pipeline checks.
- Verified `BusinessMemory.ask_replay_aliases()` compatibility against all 5 `v10` replayed databases (respecting `REVIEW_PIPELINE = 10`, scope gating, and source-grant checks).

## 4. Engineering Verification

- `tests/test_memory_direct_pipeline.py` (5 tests) + `tests/test_memory_learning_quality_runtime.py` (30 tests): **35 / 35 passed**.
- Full verification suite (`tools/verify_meeting_workbench.py --native`): verified Python unit tests, JS syntax checks, tracked diff whitespace, and native desktop smoke checks.

## 5. Handoff Status & Remaining Boundaries

- **Ready for review / PR handoff** on branch `codex/vera-memory-learning-quality`.
- **Not performed (by design)**: No formal packaging, signing, notarization, or replacement of `/Applications/真实交互.app`; realtime memory experiments remain disabled; `quality_only` isolation remains intact.
- **Known residual gap**: `m2` `verify` (0/2) remains missed in automated single-pass extraction and can be revisited if a larger real Ask question set is frozen later.
