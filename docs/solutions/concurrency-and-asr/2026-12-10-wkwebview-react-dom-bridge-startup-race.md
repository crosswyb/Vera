---
title: WKWebView EvaluateJavaScript vs. React 19 Async DOM Commit Race on Audio Import & Live Capture Startup
category: concurrency-and-asr
date: 2026-12-10
tags:
  - wkwebview
  - react-19
  - flushSync
  - desktop-host
  - audio-import
  - race-condition
---

# WKWebView `evaluateJavaScript` vs. React 19 Async DOM Commit Race on Audio Import & Live Capture Startup

## Problem & Symptoms

When creating an audio-import meeting (`ImportAudioDialog` -> `POST /live/v2/meetings` -> `navigateTo('meeting', created.id)` -> `postNative({ action: 'importAudioFile', meetingId: created.id, fileId })`), Vera intermittently created an `input_kind: "audio_file"` meeting that never emitted `import.started`, never copied `01-原始音频-*`, produced `0` transcript segments, and silently stalled while showing an optimistic toast (`"已开始导入并转写音频"`).

## Root Cause

1. **Cross-Runtime Bridge Timing Mismatch**:
   - `DesktopHost.swift` validates that the native command targets the currently displayed meeting by reading `document.getElementById('meeting-select')?.value || ''` via `webView.evaluateJavaScript(...)`.
   - In the legacy vanilla-JS workbench (`static/workbench.js`), `#meeting-select.value` was mutated synchronously before calling `window.webkit.messageHandlers.workbench.postMessage(...)`.
   - After migrating the frontend to React 19 (`frontend/src/App.tsx`), `navigateTo('meeting', created.id)` called `setActiveMeetingId(created.id)` and `postNative(...)` back-to-back in the same async handler. Because React 19 batches state commits asynchronously—and HTML `<select>` coerces `.value` to `""` whenever a matching `<option value={activeMeetingId}>` has not rendered yet—`DesktopHost`'s first `selectedMeeting()` read intermittently observed `""` or the previous meeting ID and aborted before calling `/internal/live/v2/meetings/<id>/audio-import`.
2. **Silent Pre-Registration Failure & Schema Drift**:
   - When `beginFileImport` threw prior to `registered = true`, no `audio_import` object existed in SQLite, `captureFinishMeetingId` remained unset, `selectedAudio` was cleared (`nil`), and the React UI had no banner for pre-registration native errors.
   - `MeetingView.tsx` also checked stale state names (`running`/`importing`/`paused`) instead of backend `audio_import.state` (`processing`/`completed`/`failed`/`cancelled`/`interrupted`) and expected nonexistent `progress` / `can_resume` fields instead of `processed_ms` / `duration_ms`.

## Solution & Defense-in-Depth Invariants

1. **Frontend Synchronous DOM Fence (`frontend/src/App.tsx`)**:
   - Render a fallback `<option value={activeMeetingId}>` inside `<select id="meeting-select">` whenever `activeMeetingId` is non-empty and not yet present in `home.meetings`, preventing HTML `<select>` value coercion to `""`.
   - Wrap `navigateTo('meeting', targetMeetingId, { skipSwitchCheck: true })` inside `flushSync(...)` (`commitMeetingSelection`) immediately before dispatching `postNative` for `importAudioFile`, `startCapture`, `resumeAudioImport`, `retranscribeAudioFile`, and `stopCapture`.
2. **Native Bounded Startup Selection Waiter (`native/Sources/DesktopHost/DesktopHost.swift`)**:
   - At the entry of `beginFileImport` and JS-initiated `beginCapture(expectedMeeting:)` (`expectedMeeting != nil`), call `awaitSelectedMeeting(expected:mismatchMessage:)` (`resolveStartupSelectedMeeting`, polling every `25ms` up to `750ms`) so transient microtask/frame scheduling jitter in WebKit never aborts valid startups.
   - Keep menu-bar `startCapture` (`expectedMeeting == nil`) and post-preflight checks (`selectedMeeting() == meeting` after `validateCaptureMeeting` / `QwenASRClient.shared.shutdown()`) immediate so genuine user navigation mid-preflight still cancels startup promptly.
3. **Pre-Registration Error Attribution & Selection Retention**:
   - When `beginFileImport` fails before `registered == true` (and is not cancelled), record `captureFinish = "failed"`, `captureFinishMeetingId = meeting`, `captureState = "error"`, and `selectedAudioError = error.localizedDescription`, while **preserving `selectedAudio`** so the user can retry immediately without re-picking the file in Finder.
4. **`audio_file` Lifecycle & Localization Parity (`MeetingView.tsx`, `TranscriptPane.tsx`)**:
   - Localize all backend `audio_import.state` values (`processing`, `completed`, `cancelled`, `failed`, `interrupted`) with zero raw English enum fallback, compute progress from `processed_ms / duration_ms`, compute cloud resume eligibility (`dashscope` / `deepseek` + saved/partial file recording), and replace live `"开始收听"` on `audio_file` meetings with `"停止导入"` / `"选择音频导入"`.

## Prevention Rules for Future WKWebView <-> React Bridges

- Never read React-controlled DOM nodes from `WKScriptMessageHandler` assuming synchronous mutation unless the JS caller commits via `flushSync` **and** the native side bounds initial state-settle reads against an explicit expected identifier passed in the message payload.
- Never fire optimistic `"已开始..."` toasts before an asynchronous native bridge task has registered durable state or surfaces pre-registration errors attributed to the target entity ID.
