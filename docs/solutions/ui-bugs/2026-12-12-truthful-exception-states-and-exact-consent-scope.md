---
title: "Truthful Exception-State Reporting, Queued Gap Backfill, and Exact Cloud Consent Equality"
category: "ui-bugs"
date: "2026-12-12"
tags:
  - exception-path-truthfulness
  - system-sleep-save-state
  - transcript-gap-queue
  - cloud-consent-equality
  - summary-503-recovery
  - business-memory-pause
---

# Truthful Exception-State Reporting, Queued Gap Backfill, and Exact Cloud Consent Equality

## Context & Problem
A follow-up re-audit of the Build 77 stability branch identified five exception-path mismatches where happy-path recovery succeeded, yet boundary or failure states could present inaccurate status copy or incomplete controls:

1. **Unconditional "Recording Saved" Copy on Sleep Interruption**: Pre-seal `DesktopHost.audioLine` and `MeetingView` assumed a saved recording whenever `system_sleep` occurred, even when a round slept before capturing audio (`no_audio` / `missing`), was still sealing (`stopping`), failed outbox sealing (`failed` while individual tracks remained `recording`), or saved only one of two dual-source tracks (`system` saved, `microphone` missing under a `with_gaps` round).
2. **Disjoint >120 Transcript Window Jumps & Retracted Segment Pruning**: While `olderPage` preserved segments sliding out of overlapping 120-segment snapshot tails, a backgrounded tab receiving more than 120 new events in a single poll interval left an unbridged sequence gap between `after` and `before` (including when an older segment was revised to a newer `event_seq` while retaining its `segment_id`, or while the initial older-page fetch was still in flight), and segments marked `transcript.retracted` were not pruned out of `olderPage`.
3. **Cloud Informed Consent Completeness & Source Narrowing**: `CloudUploadConsentBox` disclosed custom hotword synchronization count without showing the DashScope vocabulary customization HTTP endpoint (`/api/v1/services/audio/asr/customization`), `SpeechConsentDialog` lacked an explicit opt-in checkbox, and subset matching (`sources <= scope.sources` or empty-source fallback) allowed mid-meeting narrowing from dual-source (`both`) to single-source (`system` or `microphone`) or malformed empty-source import resume without re-confirming the exact upload scope.
4. **Negative Empty-String Caching & Polling Timer Starvation on Transient Summary Read Errors**: Catching non-404 errors (such as HTTP 503 during summary file contention) and storing `content: ''` under the current `revisionKey` caused `MeetingView` to display `"会议纪要尚未生成"`, while depending on the raw `activeSnapshot` object reference in the retry `useEffect` reset the 1.5s retry timer on every 1s background poll.
5. **Ambiguous Resume Control & Raw Error Codes on Memory Learning Jobs**: `MemorySettingsTab` rendered a `继续` button (`action: 'resume'`) for all `paused` source jobs even when `paused_by_user === false` (system-paused when auto-learning was turned off or business memory was disabled), and displayed raw internal error codes such as `stopped` on cancelled jobs.

## Solution Architecture

### 1. Four-State Per-Epoch & Track-First Recording Save Attribution
- **Native Pre-Seal vs. Post-Seal Copy (`native/Sources/DesktopHost/DesktopHost.swift`)**: Pre-seal `audioLine` emits neutral interruption copy without claiming saved files. `drainOutbox` preserves `"no_audio"` verbatim (while `applicationShouldTerminate` includes `"no_audio"` alongside `"complete"` and `"with_gaps"`), and `resolvedInterruptionProblem(code:finishState:)` rewrites `captureProblem` only after `capture/finish` settles (`complete`/`with_gaps` vs `no_audio` vs `failed`).
- **Epoch-Scoped Banner & Track-First Per-Gap Precedence (`live/workbench.py`, `live/speech_workbench.py`, `MeetingView.tsx`)**: `capture.interrupted_epoch` binds the exact interrupted round, and `_speech_gaps` enriches each gap with derived `epoch_state` and `recording_state` (keeping stored 4-key epoch gaps untouched). In `resolveInterruptedCaptureSaveState`, `targetEpoch?.state === 'failed'` is checked before `recording`/`stopping` track states (since a failed seal can leave individual tracks marked `recording`), and `nativeState.captureFinish === 'failed'` is fenced by `captureFinishMeetingId === meeting.id`. For per-gap labels, `sleepRecordingMessage(track, epoch, recordingId)` evaluates track-level terminal truth (`missing`/`no_audio` -> `failed` -> `saved`/`partial`/`recordingId`) before falling back to `epoch`, accurately distinguishing asymmetric dual-source sleeps.

### 2. Pure Window Advancement & Queued Open-Interval Gap Backfill
- **Bounded `(after, before)` Endpoint & Partial Retraction Index (`live/store.py`, `live/workbench.py`, `live/workbench_api.py`)**: `GET /live/v2/meetings/<mid>/segments?before=<seq>&after=<seq>` queries `wb_segment_meta` over `sm.event_seq > after AND sm.event_seq < before` up to `TRANSCRIPT_GAP_BACKFILL_LIMIT` (1,200 segments). `idx_wb_seg_meta_retracted` (`WHERE type='transcript.retracted'`) lets `snapshot` expose `transcript_page.retracted_ids` in $O(R)$ time without altering the 3-key `transcript_page.changes` contract.
- **Pure Reducer + `TranscriptGap[]` Queue (`frontend/src/App.tsx`, `MeetingView.tsx`)**: `TranscriptHistory` maintains `{ meetingId, segments, nextBefore, hasMore, gaps }`, decoupled from the manual older-history cursor `nextBefore`. Pure helper `advanceTranscriptWindow(history, previous, current)` establishes continuity strictly via raw `event_seq` (`before > after + 1`) rather than `segment_id` overlap (surviving in-place revisions and full-window retractions), and is reused identically when the first older-page fetch resolves after concurrent polls. An `AbortController`-backed `useEffect` drains `pendingGap = activeOlderPage?.gaps[0]` sequentially (splitting multi-page gaps via `gaps.unshift({ after, before: next, failures: 0 })`), retries once after 1s on transient error, and exposes `"历史发言未补齐，重试补齐发言"` after two consecutive failures.

### 3. Exact Cloud Upload Scope Equality & Unified Pure Scope Matcher
- **Vocabulary Endpoint Disclosure**: `SpeechSettings.public()` exposes `providers.dashscope.destinations.vocabulary`, `computeSpeechUploadScope` includes `hotwordDestination` in its `signature` whenever `customHotwordCount > 0`, and `CloudUploadConsentBox` renders the exact HTTPS customization URL.
- **Mandatory Checkbox & 1-to-1 Scope Matching (`speechConsent.ts`, `MeetingDialogs.tsx`, `App.tsx`, `live/speech_workbench.py`)**: `SpeechConsentDialog` embeds `CloudUploadConsentBox` with `disabled={busy || !agreed}` for both `live` and `file` scopes. Pure predicate `matchesAuthorizedSpeechScope(speechAuth, scope)` mirrors `SpeechWorkbench._configured_speech` across both `handleStartListening` and `handleContinueImport` (`state`, `provider`, `kind`, `destination`, exact sorted `sources` set equality, `custom_hotwords`, and `vocabulary_destination`), requiring explicit re-confirmation whenever switching between dual-source and single-source capture or resuming an unconfirmed file import.

### 4. Transient Summary Failure State & Polling-Safe Auto-Retry
- `App.tsx` (`loadSummaryMarkdown`) caches `content: ''` only when `/files/summary` returns HTTP 404 on a meeting without an expected summary (`!base_files.summary` and non-completed summary state). HTTP 503/409 or unexpected read failures populate `summaryError` (rendering `#summary-load-error` with `重试读取`), guarded by `summaryInFlightRef` and a 1.5s single automatic retry `useEffect` keyed on primitive `hasActiveSnapshot = Boolean(activeSnapshot)` so 1s background snapshot polls never cancel the pending retry timer.

### 5. Backend-Aligned `paused_by_user` Discrimination & Error Localization in `MemorySettingsTab`
- `canResumePausedJob(job, snapshot)` directly respects `job.paused_by_user` whenever present as a boolean (allowing manually paused history backfill jobs to resume even when `learning_consent === false`, while hiding the no-op `继续` button on auto-paused jobs where backend cleared `paused_by_user`), and `formatLearningError` localizes internal job error codes (`stopped`, `interrupted`, `collection_limit`, `outcome_unknown`, `request_failed`, `timeout`).

## Reusable Compounding Invariants
1. **Read the Writer Before Coding the Reader**: Before writing any UI branch over persisted or API status fields, inspect the exact backend/native writer transitions (`capture_finish`, `configure`, `control_learning`, `_configured_speech`) to account for asymmetric multi-track states and partial failure residues.
2. **Model Async Gaps as Data + Pure Reducers**: Represent multi-step async reconciliation (such as sliding-window gaps) as explicit queued state transformed by a pure function, rather than fire-and-forget imperative requests that race with pagination or swallow transient errors.
3. **Primitive `useEffect` Dependencies Under High-Frequency Polling**: Never place polled snapshot object references in the dependency array of timer-bearing effects; derive minimal boolean or string primitives so background polls cannot starve delayed retries.
4. **Orthogonal Adversarial Test Matrices (`it.each`)**: Test state machines across orthogonal failure axes (concurrent polling on/off, in-flight initial page, revised IDs, multi-page overflow, asymmetric dual-source tracks, transient vs. repeated 503) to actively falsify hidden assumptions.
