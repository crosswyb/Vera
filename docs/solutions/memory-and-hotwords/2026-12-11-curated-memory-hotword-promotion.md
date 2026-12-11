---
title: "Curated BusinessMemory Proper-Noun Promotion to Local Custom Hotwords Without Realtime Regression"
category: "memory-and-hotwords"
date: "2026-12-11"
tags:
  - business-memory
  - custom-hotwords
  - qwen3-asr
  - zero-regression
  - human-in-the-loop
---

# Curated BusinessMemory Proper-Noun Promotion to Local Custom Hotwords Without Realtime Regression

## Context & Problem
After 200+ accumulated `BusinessMemory` entries in daily meeting usage, users want human-refined memories to feed back into real-time speech transcription (`Qwen3-ASR` / cloud ASR) and post-meeting minutes spelling without degrading Vera's tuned real-time timeliness and stability (`4.8/5.0`).

Auditing real production storage revealed four structural failure modes if memory entries were blindly wired into live ASR or background rewriting:
1. **`quality_only=True` Governance & Hallucination Boundary**: `97.0%` of learned/corrected entries under the `memory_learning_quality_trial` pipeline carry `quality_only=True`. Bypassing the `not entry.get("quality_only")` gate in `collect_speech_hotwords()` would violate project redlines (`tests/test_qwen_local_speech.py`) and auto-inject unapproved words into acoustic biasing.
2. **Uncurated `origin="learned"` ASR Typos**: Raw learned entries preserve upstream ASR mishearings (`"木马"` for `MOMA`, `"LRA"` for `LoRA`, `"力资源纳管"`). Auto-feeding uncurated `learned` entries into hotwords creates an error-amplification loop.
3. **Hotword Budget Dilution (`Top-40` / `<= 400 UTF-8 bytes`)**: Many `term` entries store verbose aspect headers in `key` (e.g., `"核心要素与构建方式"`, `"文档解析项目的能力与部署形态"`) or generic business clauses in `subject` (`"结构层下来"`). Injecting long explanatory keys crowds out genuine proper nouns (`MinerU`, `IAF`, `AIP`, `MOMA`).
4. **Realtime Concurrency & Anchor Stability**: Running background LLM transcript refinement (`refiner_work`) on `qwen_local` segments would compete for `MODEL_SLOTS(3)` and trigger `source_revision_stale` (`409`) re-queues on in-flight verification cards.

## Solution Architecture
Instead of altering the realtime ASR concurrency pipeline or relaxing `quality_only=True`, we built a **static human-in-the-loop compilation bridge** from curated `BusinessMemory` entries into `providers.json -> speech.custom_hotwords`:

1. **Deterministic Proper-Noun Candidate Extractor (`frontend/src/lib/memoryHotwords.ts`)**:
   - Accepts true proper nouns, acronyms, model/product identifiers (`MinerU`, `MOMA`, `LoRA`, `IAF`, `AIP`, `Agent One`), and concise non-generic terms.
   - Splits compound subjects (`"IAF与AIP人员调整"` -> `["IAF", "AIP"]`) while rejecting generic CJK stopwords, colloquial clauses (`"结构层下来"`), and explanatory suffixes (`*定义`, `*方式`, `*形态`, `*口径`, `*调整`).
   - Restricts Memory Home overview suggestions (`collectCuratedMemoryHotwordSuggestions`) strictly to human-curated entries (`origin === 'corrected' || origin === 'manual'`), guaranteeing zero raw `learned` typo suggestions.
   - Prioritizes newly edited proper nouns during inline editing (`extractDraftHotwordCandidates` diffing against `originalEntry`), so correcting `"木马"` -> `"MOMA"` immediately surfaces `+ MOMA`.

2. **Three Zero-Clutter Promotion Surfaces (`MemorySettingsTab.tsx` & `SettingsView.tsx`)**:
   - **Memory Home (`#memory-hotwords-bridge`)**: Displays `已精调记忆可加入热词：` with one-click `+ <term>` pills and `全部加入` batch promotion when curated proper nouns are not yet in `speech.custom_hotwords`. Auto-hides when 0 candidates remain.
   - **Library Inline Editor & Manual Form (`#inline-edit-hotword-candidates`)**: Offers `顺手沉淀到常驻热词：` `+ <term>` pills and `已在热词` check badges while editing or creating an entry, updating `PUT /live/v2/settings/speech` and notifying native Swift via `postNative({ action: 'refreshSpeechSettings' })`.
   - **Curated Detail Read Card (`#detail-curated-hotword-candidates`)**: Available only on `corrected`/`manual` entries; unedited `learned` read cards render zero promotion buttons.

3. **Backend Hotword Aspect-Key Guard & Title-Relevance Ranking (`live/transcript_refiner.py`)**:
   - Added `_is_hotword_eligible_term_key()` to filter out explanatory aspect headers (`"核心要素与构建方式"`, `"文档解析项目的能力与部署形态"`) while preserving concise noun keys (`"混合向量索引"`).
   - Ranked eligible non-trial (`not quality_only`) `BusinessMemory` entries by meeting-title token overlap, `pinned`, and curated `origin` before slicing to the `40`-term / `400`-byte acoustic budget.

## Key Invariants Preserved
- `quality_only=True` entries remain strictly excluded from automatic `collect_speech_hotwords()` injection; only user-clicked terms explicitly written to `speech.custom_hotwords` enter Priority-1 acoustic biasing and post-meeting `preferred_terms`.
- Zero changes to `qwen_local` dual-pass hold timers, `MODEL_SLOTS(3)` concurrency, or `validate_summary` grounding.
- All user-specific hotwords persist exclusively in local `providers.json` (`0600`), keeping the open-source repository free of private organizational vocabulary (`tools/release_privacy.py`).
