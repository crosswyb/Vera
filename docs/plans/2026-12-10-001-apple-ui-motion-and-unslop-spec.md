# Vera Liquid Glass Frontend — Apple UI Motion Spec, Unslop Audit & PR #43 Integration

> Branch: `feat/liquid-glass-frontend` (rebased onto PR #43 `4a5b96f`)
> Scope: Full React 19 + Liquid Glass WebGL2 compatibility with PR #43 (`Qwen3-ASR`), Apple UI Motion numeric calibration, and 9-pass CJK Unslop refinement.

## 1. Unslop 5-Line Product Direction

- **Product:** A macOS native meeting verification workbench that transcribes speech locally and grounds live questions in verifiable citations.
- **Character:** Calm, exact, understated.
- **World:** Precision studio audio instruments and archival paper dossiers under neutral daylight.
- **Moments:** Tactile Liquid Glass lenses on TopBar controls, segmented mode switches, and the destructive slide-to-end-meeting track; everything around reading surfaces stays quiet and opaque.
- **Signature:** Live pulsing acoustic status dot (`6px`/`8px`) paired with `tabular-nums` elapsed timecode (`00:42:18`).

## 2. Unslop & Apple-UI-Motion Audit (Symptoms -> Fixes)

1. **Off-grid arbitrary control heights (`34px`, `36px`, `28px`, `30px`, `26px`)**: Consolidate strictly onto the Apple 3-tier height scale (`32px` compact controls & nav rows, `40px` primary inputs/selects/TopBar/composer controls, `48px`–`56px` chrome bars) on a 4px grid.
2. **Sub-12px CJK text (`10.5px`, `11px`, `11.5px`) & negative CJK tracking (`-0.02em`)**: Enforce `12px` minimum for all Chinese badges, timestamps, and metadata; remove negative tracking on Chinese headings; remove `italic` on interim Chinese transcript segments; remove `uppercase tracking-wide` on Chinese subheadings.
3. **Decorative AI clichés (`<Sparkles>` on `问 Vera`, `<BrainCircuit>` on Memory confirm, 40×40 colored icon boxes in all 16 modal headers)**: Replace `<Sparkles>` with clean `MessageSquarePlus`, replace `<BrainCircuit>` with `BookMarked`, and strip redundant 40×40 colored icon squares from modal `SheetHeader`s so sheets read like native macOS Tahoe sheets.
4. **Surface hue washes & colored button glows (`--chrome-wash` diagonal blue gradient, blue/red drop shadows on `.mac-btn-primary` / `.mac-btn-danger` / `QuestionsPane`)**: Replace diagonal blue surface wash with flat neutral surfaces (`#FFFFFF` / `#EFEFF4` light; `#14161B` / `#0D0F12` dark) and neutral physical contact shadows (`0 1px 2px rgba(0, 0, 0, 0.08)`).
5. **Copy & naming bloat**: Name `qwen_local` strictly **`Qwen3-ASR`** across every picker, card, dialog, and notice (zero occurrences of `"本机高精度"` or `"高精度模型"`). Replace `"浅色纸墨"` / `"暗色石墨"` with plain `"浅色"` / `"深色"`, and `"思考中…"` with `"正在整理…"`.

## 3. Numeric Design & Motion Specification (`apple-ui-motion-spec`)

### Surface & Color Ramp
- **Light Mode (Apple Neutral Daylight)**:
  - Outer Canvas (`--canvas`): `#EFEFF4`
  - Settings / Reading Inset (`--settings-canvas`, `--panel`): `#F5F5F7`
  - Primary Surface & Cards (`--surface`, `--raised`, `--control-bg`): `#FFFFFF`
  - Recessed Input Field (`--field`): `#F2F3F7`
  - Text Roles: Primary `--text: #1D1D1F`, Secondary `--body-ink: #3C424D`, Muted `--muted: #6E7582`
  - Hairline Borders: `--line: rgba(29, 29, 31, 0.08)`, `--border: rgba(29, 29, 31, 0.14)`
  - Single Accent: `--accent: #0071E3` (button fill `#0071E3`, ink `#005BB5`, soft `rgba(0, 113, 227, 0.10)`)
- **Dark Mode (Graphite Studio)**:
  - Outer Canvas (`--canvas`): `#0D0E11`
  - Settings / Inset (`--settings-canvas`, `--field`): `#111317`
  - Primary Surface (`--surface`): `#15181E`
  - Raised Card (`--raised`): `#1B1F27`, Control (`--control-bg`): `#242934`
  - Text Roles: Primary `--text: #F2F3F5`, Secondary `--body-ink: #B5BCC9`, Muted `--muted: #7D8594`
  - Hairline Borders: `--line: rgba(242, 243, 245, 0.08)`, `--border: rgba(242, 243, 245, 0.14)`
  - Single Accent: `--accent: #3291FF`, `--accent-solid: #0A84FF`

### Control Height Tiers, Radii & Glass Spacing
- **Tier S (`32px`)**: Sidebar nav rows (`32px` height, `8px` radius, `2px` intra-group gap, `20px` inter-group gap), compact toolbar buttons (`.mac-btn-sm`: `32px` height, `8px` radius, `12px` horizontal padding, `12px` text).
- **Tier M (`40px`)**: TopBar Liquid Glass controls (`GlassInput`, audio monitor pill, `GlassTabs`, theme button), bottom transcript composer, standard form fields (`.mac-field`, `.mac-select`: `40px` height, `10px` radius), standard dialog/page CTAs (`.mac-btn-primary`, `.mac-btn-secondary`, `.mac-btn-danger` in primary slots, `36px`–`40px` tier-aligned).
- **Tier L (`48px` / `56px`)**: TopBar (`56px` = `40px` controls + `8px` top/bottom padding), Meeting Command Bar (`56px` min height).
- **Glass Separation**: Minimum `8px` (`gap-2` / `gap-2.5`) between adjacent Liquid Glass hosts so refraction rims never touch or fuse.
- **Nested Border Radius (`inner = max(4, outer - padding)`)**: Outer shell `16px`, modal sheets `20px`, cards `14px`–`16px`, inner banners `10px`–`12px`, controls `8px`–`10px`.

### Motion Physics & One-Component-One-Verb Rule
- **CSS Easing & Timing**: `--ease-apple: cubic-bezier(0.22, 1, 0.36, 1)`; hover/press `140ms` (`transform: scale(0.985)` on active press), panel/sheet transitions `220ms`; strictly transition `background-color`, `border-color`, `color`, `opacity`, `transform` (zero `transition-all`, zero card `hover:scale`).
- **Liquid Glass Springs**: Press spring `omega = 16, zeta = 0.6`; decoupled X/Y hover dynamics (`X: omega = 17, zeta = 0.42`; `Y: omega = 12, zeta = 0.34`), zero GPU loop at rest.
- **One Verb per Control**: Button -> press; `GlassTabs` -> slide lens; `Switch` -> flip; `RangeSlider` -> magnify on hold; `GlassInput` -> pinch clear button; `GlassSlideToConfirm` -> drag to end.

## 4. PR #43 (`4a5b96f`) Backend & Native Compatibility Matrix

1. **Native Bridge (`nativeBridge.ts`)**: Support all 34 `DesktopHost.swift` actions including `checkQwenModel`, `installQwenModel`, `importCachedQwenModel`, `cancelQwenDownload`, `verifyQwenModel`, `removeQwenModel`, preserving the 5-key payload whitelist.
2. **Event Push & Fast Dual-Pass Refresh (`useNativeState.ts`, `App.tsx`)**:
   - Handle `zsjh-meeting-dirty` (`55ms` debounced fast snapshot refresh with in-flight request coalescing).
   - Handle `zsjh-speech-settings-changed` (reload `/live/v2/settings` and `/live/v2/home` when `removeQwenModel` reverts `qwen_local` to `apple_local`).
   - Run `320ms` hot-pipeline snapshot polling (`>= 280ms` gap) whenever active meeting has `pending_refinement` segments, active coordinator, or running research.
3. **Speech Settings & Local Zero-Upload Consent (`AudioSettingsTab.tsx`, `speechConsent.ts`)**:
   - Treat both `apple_local` and `qwen_local` as local-only (`requiresConsent: false`); pure-local provider switches `PUT /live/v2/settings/speech` without cloud `provider`/`config`/`test_ids`.
   - Full `Qwen3-ASR` lifecycle UI: status badge, resumable download progress (`GB`, `%`, `MB/s`, active mirror source), HF local cache import, SHA-256 verification state, low-memory notice (`< 16 GB`), sample probe self-check (`ms` + peak `MB`), and disk space release.
4. **Dual-Pass Transcript & Fencing Diagnostics (`TranscriptPane.tsx`, `DossierPane.tsx`, `MeetingView.tsx`, `MeetingDialogs.tsx`)**:
   - Render `精修中` on `asr_state === 'pending_refinement'` segments and always-visible `转写有分歧 · 查看依据` on `transcript_disputed` segments.
   - Render PR #43 local `LiveError` failure diagnostics (`label`, `message`, `suggestion`) and `outcome_unknown` / `context_invalid` question states.
   - Guard `StartListening` and `ImportAudioDialog` (including local retranscription) against uninstalled/mutating `Qwen3-ASR` or `Apple 中文识别` models.
