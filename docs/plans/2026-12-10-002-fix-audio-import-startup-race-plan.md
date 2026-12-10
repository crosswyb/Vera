# Fix Audio Import & Live Capture Startup DOM Race and Audio-Import Lifecycle Parity

> Branch: `fix/audio-import-startup-race`
> Base Commit: `e93ff03` (`v0.2.3 build 72`)

## 1. Problem Statement & Causal Chain (`ce-debug` Grounding)

### Observed Production Failure
When importing an audio file from the Workbench (`MeetingsView` / `Sidebar` -> `ImportAudioDialog` -> `handleImportAudio`), Vera intermittently creates an `input_kind: "audio_file"` meeting that never triggers `import.started`, never copies `01-原始音频-*`, produces `0` transcript segments, and sits idle while toasting `"已开始导入并转写音频"`.

### Confirmed Root Causes
1. **React Async Render vs. `DesktopHost` `#meeting-select` DOM Fence Race (`App.tsx:868-871`, `DesktopHost.swift:1543, 1971, 2133`)**:
   - `handleImportAudio` (and `handleStartMeeting` for live capture) calls `navigateTo('meeting', created.id)` (`setActiveMeetingId(created.id)`) and synchronously invokes `postNative({ action: 'importAudioFile' | 'startCapture', meetingId: created.id, ... })` on the next JS statement.
   - Because React 19 batches state updates asynchronously—and `<select id="meeting-select" value={activeMeetingId}>` only renders `<option>` children from `home?.meetings`—`document.getElementById('meeting-select')?.value` can still read `""` or the previous meeting ID when `DesktopHost` evaluates `selectedMeeting()` at `t = 0ms`, throwing `"请先在应用选择一场进行中的会议。"` or `"会议已切换，请重新导入。"` before `/internal/live/v2/meetings/<id>/audio-import` is ever called.
2. **Pre-Registration Error Swallowing & Premature Optimistic Toast (`DesktopHost.swift:2096-2115`, `App.tsx:871`)**:
   - `App.tsx` immediately fires `notify('已开始导入并转写音频')` before native registration.
   - When `beginFileImport` fails prior to `registered == true`, `wb_meeting` has no `audio_import` record, `DesktopHost` leaves `captureFinishMeetingId` unset and clears `selectedAudio = nil`, and the React UI never surfaces `nativeState.captureState === 'error'` / `nativeState.status`.
3. **`audio_file` Lifecycle & Schema Mismatch in React Migration (`MeetingView.tsx:221-223, 303-336, 443-493`)**:
   - Backend `audio_import.state` uses `'processing' | 'completed' | 'failed' | 'cancelled' | 'interrupted'` and integer `processed_ms` / `duration_ms`. `MeetingView.tsx` checked `['running', 'importing', 'paused', 'failed', 'cancelled']` (hiding the progress bar during active `'processing'` and `'interrupted'` imports) and read nonexistent `audioImport.progress` / `audioImport.can_resume`, leaking raw English enum strings (`failed` / `cancelled`) when `progress` was undefined.
   - Active `audio_file` meetings rendered the live-capture `"开始收听"` button (`startCapture`, rejected for `audio_file`) instead of `"停止导入"` / `"选择音频导入"`, and `onContinueImport` failed when `nativeState.audioFile` had been cleared after failure.

## 2. Bounded Implementation Units (`ce-plan`)

### `U1` — Synchronous `#meeting-select` DOM Commit & Native Startup Lifecycle (`frontend/src/App.tsx`)
- **Scope & Target Files**:
  - `frontend/src/App.tsx`
- **Invariants & Edge Cases**:
  - Preserve `<select id="meeting-select" hidden>` contract required by `DesktopHost.swift` and `tests/test_workbench_frontend_contract.py`.
  - Guarantee `<select id="meeting-select">` always contains an `<option value={activeMeetingId}>` even before `home.meetings` includes `activeMeetingId`, preventing HTML `<select>` from coercing `.value` to `""`.
  - Commit navigation state (`route = 'meeting'`, `activeMeetingId = targetId`) synchronously via `flushSync` before dispatching `postNative('importAudioFile' | 'startCapture' | 'resumeAudioImport' | 'retranscribeAudioFile')`.
  - Remove false optimistic success toast on `importAudioFile`; monitor `nativeState` transitions so native startup/capture errors (`captureState === 'error'`) surface a clear toast once per distinct failure signature and trigger snapshot refresh on `captureFinish`.
  - Support cloud-import resume (`onContinueImport`) when `nativeState.audioFile` was cleared after a prior failure by loading the saved `source === 'file'` recording via `useMeetingAudio` and dispatching `resumeAudioImport` once `nativeState.audioFile` resolves.
  - Ensure `EndMeetingDialog` and `SwitchMeetingDialog` stop active file imports (`captureState === 'importing' | 'starting'`) as well as `'listening'` before ending or switching.
- **Test Scenarios**:
  - Creating/importing a meeting commits `#meeting-select.value === created.id` synchronously before `postNative` is called, even when starting from `#meetings` with an empty initial selection.
  - Cloud resume triggers `useMeetingAudio` -> `resumeAudioImport` when `nativeState.audioFile` is initially `null`.

### `U2` — Native `DesktopHost` Startup Selection Settle Fence & Pre-Registration Failure Attribution (`native/Sources/DesktopHost/DesktopHost.swift`)
- **Scope & Target Files**:
  - `native/Sources/DesktopHost/DesktopHost.swift`
- **Invariants & Edge Cases**:
  - Add a bounded startup selection waiter (`resolveStartupSelectedMeeting` / `awaitSelectedMeeting`, polling up to 750ms at 25ms intervals when an explicit `expectedMeeting` is provided) at the entry of `beginFileImport` and `beginCapture(expectedMeeting:input:)`.
  - Keep menu-bar `startCapture` (`expectedMeeting == nil`) immediate, and keep post-preflight fences (`selectedMeeting() == meeting` after `validateCaptureMeeting` / `QwenASRClient.shared.shutdown()`) strict so user-initiated mid-preflight navigation still cancels startup.
  - When `beginFileImport` fails before `registered == true` (and is not cancelled): bind `captureFinish = "failed"` and `captureFinishMeetingId = meeting`, populate `selectedAudioError = error.localizedDescription`, and **retain `selectedAudio`** so the user does not have to re-pick the file from Finder; clear `selectedAudio` only once `registered == true` or cancelled.
  - When `beginCapture(expectedMeeting:)` fails with a non-nil `expectedMeeting`, record `captureFinish = "failed"` and `captureFinishMeetingId = expectedMeeting`.
  - Align `DesktopHost.swift` Qwen3-ASR wording with project naming rules (`Qwen3-ASR 模型`, removing `"本机高精度"`).
- **Test Scenarios**:
  - Native smoke test (`CaptureFinishSmoke.swift`): delayed DOM selection settling within budget succeeds; mismatched selection exceeding timeout throws localized switch error; pre-registration import failure retains `selectedAudio`, sets `captureFinish == "failed"`, `captureFinishMeetingId == meeting`, and populates `selectedAudioError`.

### `U3` — `audio_file` Meeting UI Parity, Localization & Native Failure Banner (`frontend/src/components/meeting/MeetingView.tsx`, `frontend/src/components/meeting/TranscriptPane.tsx`, `frontend/src/lib/types.ts`)
- **Scope & Target Files**:
  - `frontend/src/components/meeting/MeetingView.tsx`
  - `frontend/src/components/meeting/TranscriptPane.tsx`
  - `frontend/src/lib/types.ts`
- **Invariants & Edge Cases**:
  - Map all backend `audio_import.state` values (`processing`, `completed`, `cancelled`, `failed`, `interrupted`) to localized Chinese labels; never leak raw English state tokens (`AGENTS.md` localization mandate).
  - Compute progress ratio and time readout from `processed_ms` and `duration_ms` (falling back to `progress` only if numeric), and display `failed_at_ms` breakpoint timestamp when present.
  - Compute cloud resume eligibility (`dashscope` / `deepseek` + `failed | cancelled | interrupted` + saved/partial `file` recording + active meeting + not currently importing).
  - On `input_kind === 'audio_file'` meetings:
    - Header metadata displays `选定的音频文件` and file speech provider (`audioImport?.provider || fileSpeechProvider`).
    - Header toolbar never displays live `"开始收听"`; displays `"停止导入"` while `DesktopHost` is importing/stopping this meeting, or `"选择音频导入"` when active and unbound.
    - When `audioImport` is absent on an active `audio_file` meeting (or `nativeState.captureState === 'error'` matches this meeting), display an actionable status/error card with `"重新选择音频"` (or immediate re-import if `nativeState.audioFile` was retained).
    - `TranscriptPane` empty state distinguishes active audio import (`正在转写音频，识别结果会逐段显示在这里。`) from unstarted/empty import (`暂未识别到转写发言，可在上方选择音频导入或手动补充。`).
  - On `live` meetings: surface `nativeState.captureState === 'error'` (`captureProblem` / `status`) for the current meeting with direct permission settings buttons when `captureProblemCode` indicates mic/system audio denial.
- **Test Scenarios**:
  - Component tests in `frontend/src/__tests__/components.test.tsx`:
    1. Active `audio_file` meeting with `audio_import.state === 'processing'` (`processed_ms: 90_000, duration_ms: 180_000`) renders localized `正在转写`, `01:30 / 03:00` (`50%`), `"停止导入"` button, and zero `"开始收听"` button or raw English state strings.
    2. Pre-registration native import failure (`audio_import` undefined, `nativeState.captureState === 'error'`, `captureFinishMeetingId === meeting.id`) renders the native failure message and `"重新选择音频"` action without raw enum leakage.
    3. Failed cloud `dashscope` import with saved file recording renders `"继续导入（从 01:15）"`, whereas failed local `qwen_local` import hides `"继续导入"` and offers `"重新选择音频"`.

### `U4` — Build Sync, Verification Gates & Compounding Learning
- **Scope & Target Files**:
  - `frontend/src/__tests__/components.test.tsx`
  - `native/scripts/CaptureFinishSmoke.swift`
  - `static/app/*` (via `pnpm --dir frontend build`)
  - `docs/solutions/concurrency-and-asr/2026-12-10-wkwebview-react-dom-bridge-startup-race.md`
- **Verification Gates**:
  1. `pnpm --dir frontend test` (Vitest suite)
  2. `pnpm --dir frontend build` (TypeScript `tsc -b` + Vite bundle to `static/app/`)
  3. `python3 -m unittest discover -s tests` (including `test_workbench_frontend_contract.py`)
  4. `bash native/scripts/test-capture-finish.sh` (real `DesktopHost.swift` compile + native smoke verification)
  5. `python3 tools/release_privacy.py --source-root . --git-ref HEAD`

## 3. Automatic Confidence Check
- **Cross-PR Merge Compatibility**: Checked active open PRs (`#45`, `#46`, `#47`). PR `#46` modifies `navigateTo` switch checks and `monitorMeeting`/`stopRequestedCapture`; keeping `U1` focused on a dedicated `commitMeetingSelection` helper + `#meeting-select` fallback option and keeping `U2` inside `beginFileImport`/`beginCapture` avoids structural conflicts.
- **Privacy & Cloud Consent Gate**: No change weakens `CloudUploadConsentBox` or `SpeechConsentDialog`; re-importing or resuming cloud file ASR continues to enforce authorized `speech-authorization` scopes.
- **Irreversible Migrations / Schema Changes**: None. SQLite schema and REST endpoints remain 100% unchanged and backward-compatible.
