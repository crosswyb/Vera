---
title: "Cloud ASR Hotword Physical Isolation, Meeting-Scoped View Fencing, and Sleep Interruption Recovery"
category: "memory-and-hotwords"
date: "2026-12-12"
tags:
  - cloud-asr-privacy
  - custom-hotwords
  - speech-consent
  - react-state-fencing
  - system-sleep-recovery
  - ci-frontend-gates
---

# Cloud ASR Hotword Physical Isolation, Meeting-Scoped View Fencing, and Sleep Interruption Recovery

## Context & Problem
A full-chain audit of `0.2.3 build 76` surfaced three coupled reliability and privacy failure classes across the React single-page workbench, local Python backend, and native macOS audio host:

1. **Cross-Channel Hotword Scope Creep**: `SpeechWorkbench._collect_hotwords()` delegated directly to `collect_speech_hotwords()`, which was originally designed for on-device `Qwen3-ASR` biasing and post-ASR LLM refinement. When cloud `dashscope` live transcription ran without a fixed `vocabulary_id`, `BusinessMemory` terms (even when `realtime=False`), `memory_preferences`, meeting title tokens, and `COMMON_TECH_HOTWORDS` were uploaded to DashScope's `create_vocabulary` endpoint without disclosure in the cloud audio consent dialog or re-authorization on mid-meeting hotword edits. Similarly, `extract_glossary_terms()` read `BusinessMemory` without checking `realtime=True`.
2. **Unscoped Top-Level Single-Meeting State in `App.tsx`**: Imperative resets inside `navigateTo()` were bypassed on browser `hashchange`/`popstate` navigation, allowing Meeting B's summary or Meeting A's older paginated segments to bleed across meetings. Meanwhile, `summaryContent === null` gating froze the summary tab on `"AI 总结正在等待生成。"` after summary generation completed, and `loadSnapshot()` overwrote the pagination cursor `nextBefore` on every background poll.
3. **Unpersisted Control-Stream `audio.gap` Events on System Sleep**: `AudioCore.swift` emitted `type="audio.gap", code="system_sleep"` on `stream_id="control-<epoch>"` and sealed `partial` CAF recordings before macOS sleep, but `Workbench.audio` only persisted `asr.gap` into `epoch["gaps"]`, leaving `speech_gaps` empty and exposing raw English `system_sleep` strings in `DesktopHost.swift` and `format.ts`.

## Solution Architecture

### 1. Three-Tier Physical Hotword & Glossary Boundary
- **Cloud ASR Vocabulary (`SpeechWorkbench._collect_hotwords` & `_cloud_hotwords_for_scope`)**: Restricted strictly to `settings.speech.custom_hotwords` on `data_scope == "real"` live `dashscope` sessions without a preset `vocabulary_id`. Empty `custom_hotwords` triggers zero vocabulary API calls.
- **Consent Binding & Mid-Meeting Re-Authorization**: `speech_authorize` records `custom_hotwords` in `speech_authorization`, `_configured_speech` enforces `scope.get("custom_hotwords", []) == expected_hotwords` (HTTP 409 on mismatch), and `computeSpeechUploadScope` discloses the exact `customHotwordCount` in `CloudUploadConsentBox` and `SpeechConsentDialog`.
- **Realtime-Gated LLM Refinement vs. On-Device `Qwen3-ASR`**: `collect_speech_hotwords(..., require_realtime_memory=False)` keeps non-`quality_only` `BusinessMemory` available to on-device `qwen_local` when `enabled=True`, while `extract_glossary_terms()` passes `require_realtime_memory=True` so external text-model refinement reads `BusinessMemory` only when both `enabled` and `realtime` are active.

**2026-12-17 implementation note:** The preceding text describes the old pass-2 rule. The text-model refiner now uses meeting-title terms and the common glossary only. A project-wide local vocabulary, including explicit speech hotwords, does not establish permission to send those words to a different text endpoint. On-device biasing and the specifically authorized cloud speech vocabulary are unchanged. Detection and answer synthesis use independently selected, version-checked business memory; historical hints are not search terms or public evidence.

### 2. Meeting-Scoped View State & Sliding-Window Continuity (`frontend/src/App.tsx`)
- **Data-Level `meetingId` Fencing**: Derived `activeSnapshot = snapshot?.meeting.id === activeMeetingId ? snapshot : null` and keyed `olderPage`, `summaryCache`, `filePreview`, and `meetingSearch` by `meetingId` so cross-meeting switches invalidate stale views in the same render frame regardless of navigation trigger (`navigateTo`, `hashchange`, `popstate`, or `MaterialsView` deep links).
- **Revision-Keyed Summary Auto-Refresh**: `computeSummaryRevisionKey` combines `summary.state`, `summary.generation`, and `base_files.summary.{hash,path}` with a monotonic `summaryReqSeqRef` fence, automatically replacing the waiting placeholder as soon as the final summary file lands on disk.
- **Decoupled Older Transcript Cursor**: `olderPage.nextBefore` is never overwritten by `loadSnapshot` tail polls; segments sliding out of the 120-segment snapshot tail during active capture (or while an older-page fetch is in flight) are merged and deduplicated into `olderPage.segments` by `segment_id || id` and highest `revision`.

### 3. Durable `audio.gap` Fan-Out & No-Silent-Capture Resume Banner
- **4-Key Epoch Gap Contract**: `Workbench.audio` fans out `control-<epoch>` `audio.gap` events across `epoch["sources"]` using the strict 4-key schema `{"source", "start_ms", "end_ms", "code"}`, while `SpeechWorkbench._speech_gaps` joins `audio.gap`/`audio.error` diagnostics and links `saved`/`partial` `recording_id` entries.
- **Explicit `capture.interrupted_code` State Machine**: Set on non-empty `audio.gap`, preserved across same-round `audio.status(stopped)`, and cleared deterministically on `start_recording`, `audio.ready`, `audio.status(running|listening|recording)`, `control("end")`, and `recover()`.
- **Manual Resume Only**: On wake, Vera never silently restarts microphone or system capture; `MeetingView` renders `#capture-interrupted-banner` with localized Chinese guidance and an explicit `继续收听` action.

### 4. CI Frontend & Bundle Parity Gate
- `.github/workflows/workbench-checks.yml` installs `pnpm` v10 dependencies with `--frozen-lockfile`, runs `typecheck`, Vitest, `vite build`, and `git diff --exit-code -- static/app`, then runs `CI=true VERA_SKIP_VITEST_SUBPROCESS=1 python tools/verify_meeting_workbench.py --native` (with `verify_meeting_workbench.py` updated to scan `static/app/*.js`).
