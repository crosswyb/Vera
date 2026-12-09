# Vera Liquid Glass Frontend Migration Plan (Path B)

> Branch: `feat/liquid-glass-frontend`  
> Base Commit: `4a5b96f` (PR #43 `feat/qwen3-local-asr`)

## 1. Decision & Gate Verification

### Phase 0 Gate: macOS 26 `WKWebView` Compatibility & Stress Probe (PASSED)
Executed real offscreen macOS 26 `WKWebView` (`WebKit WebGL`, `.nonPersistent()` data store matching `DesktopHost.swift`) against the Liquid Glass WebGL2 build:
- `webgl2Supported`: `true` (`WebKit WebGL`), 13 live WebGL2 surfaces mounted at 2x Retina.
- Errors / Rejections / WebGL Context Lost: `0 / 0 / 0`.
- High-frequency transcript mutation + auto-scroll stress (250ms append interval, 278 frames):
  - `avgFrameMs`: `16.67 ms` (60.0 fps), `p95FrameMs`: `18 ms`, `maxFrameMs`: `19 ms`, `jankOver33`: `0`.
- Resize sweep (`1120×760`, `980×680`, `1440×900`): `overflowX: false`.

## 2. Target Architecture

### Build & Serving Pipeline
1. **Frontend Workspace**: `frontend/` using Vite 6 + React 19 + TypeScript 5.8 + Tailwind CSS v4 + `@ui-sdk/core` / `@ui-sdk/react` + `lucide-react` + verbatim MIT Liquid Glass WebGL2 engine (`frontend/src/components/liquid-glass/`, 37 files unmodified).
2. **Deterministic Static Output**: `pnpm --dir frontend build` compiles to `static/app/` with fixed entrypoints (`static/app/workbench.js`, `static/app/workbench.css`, chunk files) and `sourcemap: false` (no local home paths for `tools/release_privacy.py`).
3. **Flask Template**: `templates/workbench.html` mounts `#root` and loads `/static/app/workbench.css` + `<script type="module" src="/static/app/workbench.js"></script>`. Zero inline scripts.
4. **CSP Update (`live_api.py:51`)**: Keep `script-src 'self'` strictly enforced; relax `style-src` to `style-src 'self' 'unsafe-inline'` so Liquid Glass `glass-sweep.ts` runtime style nodes and React dynamic styling operate without WebKit CSP blocks.
5. **Backend & Desktop Packaging**: `tools/build_workbench_backend.sh` automatically builds `frontend/` when Node/pnpm is available (or validates `static/app/workbench.js` exists) before PyInstaller bundles `templates` and `static`.

### Non-Negotiable DesktopHost Contracts (`DesktopHost.swift`)
- Keep `<select id="meeting-select" hidden>` synced with the active `meetingId` (`DesktopHost.swift:1483`).
- Consume and delete `window.__ZSJH_WORKBENCH_ACCESS__`, read `window.__ZSJH_THEME_PREFERENCE__`, `window.__ZSJH_LAYOUT_PREFERENCE__`, `window.__ZSJH_DENSITY_PREFERENCE__`.
- Post `workbenchConnected` on successful auth or `workbenchConnectionFailed` on failure; never fall back to manual login on desktop reload.
- Enforce `DesktopHost.swift:1038-1042` 5-key whitelist across all 28 `action` commands.
- Listen to `zsjh-native-state`, `zsjh-show-recording`, and `zsjh-storage-changed` window events.
- Export `.md` via `blob:` (`text/markdown`) `<a download>` for `WKDownloadDelegate`.

### Feature Parity Matrix (100% Zero Regression)
1. **Global Shell**: Collapsible Sidebar (brand+version, Start/Import/Vera, Workspace nav, Current Meeting, Background Recording live elapsed, Recent 4 meetings, Guide/Settings), 48px `lg` TopBar (`GlassSearch` + `⌘K` live meeting search popover, audio monitor `Popover`, `GlassTabs` `静阅`/`全景`, update pill, theme switcher), `NativeRecoveryBanner`, `GlassToaster` (clear of search bar), LoginView (browser mode only).
2. **MeetingsView (`#meetings`)**: Refresh failure retry, active meeting live banner, demo strip, filter `GlassTabs` (`全部`/`进行中`/`已结束`/`音频导入`), sort toggle, table with live/ended/import durations (`tabular-nums`), row actions menu (Rename/Delete), empty state.
3. **MaterialsView (`#materials`)**: 3-pane catalog + index + preview reader (rendered Markdown + raw Markdown toggle, meeting/status filters, sort, open in meeting, reload on error).
4. **MeetingView (`#meeting/<id>`)**:
   - 40px `md` Command Bar: state badge, title, date, live/final/audio duration clock (`serverOffset` + multi-track epoch dedupe), Start/Pause/Resume listening, `···` `GlassDropdownMenu` (会议信息 / 运行记录 / 会议文件夹), End meeting (`GlassSlideToConfirm`).
   - Audio level meters (system + mic), source selector, mic/system audio permission shortcuts.
   - Conditional notices: Import progress (continue/restart/export `.md`), Speech authorization & revoke, Speech gaps (cause chain + open recording + add text), Research warning & authorize, Coordinator warning & retry, Detection recovery (dismiss/retry/locate/open question), Demo controls.
   - Automation toggle (`暂停/恢复自动查证`) + 4 tabs (`实时转写`/`纪要`/`查证问题`/`会议文件`).
   - TranscriptPane (follow latest, older/latest paging, inline verification notes, click-to-open `TranscriptSourceDialog` for audio relisten & correction, bottom compose + `问 Vera`).
   - MeetingSearchPane (full in-meeting search with 全部/转写/查证问题 filters & pagination).
   - QuestionsPane (4 queue filters) + DossierPane (Answer/Sources/Markdown tabs, failure diagnostics, trigger/locate/original source, action menu, live research progress & streaming draft & thinking, related business memory actions, `.md` export).
   - MeetingFilesPane (archive retry, `合成完整音频`, regenerate summary, open track/merged audio, retranscribe from recording, inline preview with `修订纪要` & `反馈写法`).
5. **VeraChatView (`#vera`)**: Collapsible sessions sidebar, multi-turn conversation, candidate meeting picker, one-time send approval preview, citations opening `TranscriptSourceDialog` / `SummaryRevisionDialog`, answer feedback, scope picker popover with search, model & reasoning effort picker (`RangeSlider`), IME-safe Enter submit.
6. **GuideView (`#guide`)**: Onboarding entry, 3-step workflow, quick actions, import & privacy guidance.
7. **SettingsView (`#settings/*`)**: 7 tabs (`首次使用` / `语音转写` / `模型与搜索` / `记忆` / `输出样式` / `飞书同步` / `通用`) with full API wiring and sticky save toolbar for `ai` and `audio`.
8. **All 16 Dialogs**: Start Meeting, Import Audio, Speech Consent, Permissions, End Meeting (`GlassSlideToConfirm`), Switch Meeting, Rename Meeting, Delete Meeting, Meeting Info, Activity Log, Summary Revision (prefill + live diff + restore + withdraw + save), Transcript Source (relisten + locate + edit), Question Add/Edit, Public Search Query, Memory Feedback, Business Memory Confirm (with history multi-select & word/time estimate).

## 3. Verification & Stress Plan
1. `pnpm --dir frontend build` (TypeScript strict + Vite production bundle) — 0 errors.
2. `pnpm --dir frontend test` (Vitest regression suite covering all legacy UI invariants) — 100% pass.
3. Full Python test suite (`unittest discover -s tests`) including migrated frontend contract & release tests — 100% pass.
4. `tools/release_privacy.py --source-root .` — 0 findings.
5. Real Flask backend + real macOS 26 `WKWebView` end-to-end functional + high-frequency live meeting stress test + Light/Dark visual inspection — 0 JS errors, 60 fps target, 0 visual regressions.
6. Independent Code Review pass before reporting ready to launch the APP.
