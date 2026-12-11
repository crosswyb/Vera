# Curated Memory Proper-Noun Extraction & Zero-Regression Hotword Promotion

> Branch: `feat/memory-hotword-flywheel`
> Base Commit: `9c832e7` (`main`)

## 1. Problem Statement & Audit Findings (`ce-debug` Grounding)

### Observed Production Bottlenecks
Read-only inspection of Vera's database (`234` active `wb_business_memory_entry` records: `70` `term`, `126` `rule`, `38` `verification`, including `14` user-curated `origin="corrected"` entries and `10 / 64` `speech.custom_hotwords`) revealed three concrete disconnects:

1. **Aspect Header Leakage in `collect_speech_hotwords` (`live/transcript_refiner.py:265`)**:
   - For non-trial `kind == "term"` entries, `collect_speech_hotwords` unconditionally calls `add(entry.get("key"))`. In `BusinessMemory`, `entry["key"]` is frequently an aspect/section header (`"核心要素与构建方式"`, `"文档解析项目的能力与部署形态"`, `"OpenCode Go 别名"`, `"业务架构定义"`), wasting the `40`-term / `400`-byte `Qwen3-ASR` hotword slot budget on descriptive phrases rather than proper nouns (while clean technical noun keys like `"混合向量索引"` must remain allowed).
2. **No Title-Relevance Ranking Among Non-Trial `BusinessMemory` Hotwords**:
   - When non-trial `BusinessMemory` entries exceed the remaining `400`-byte ASR budget, `collect_speech_hotwords` iterates in raw ID order rather than prioritizing entries relevant to the current `meeting["title"]` or explicitly pinned/curated entries.
3. **Friction Between Refining Memories (`corrected` / `manual`) and Promoting Proper Nouns to `speech.custom_hotwords`**:
   - Project governance strictly forbids `quality_only=True` trial memories from automatically entering realtime ASR (`tests/test_qwen_local_speech.py:686`), and uncurated `origin="learned"` memories contain ASR mishearings (`"木马"` for `MOMA`, `"LRA"` for `LoRA`, `"力资源纳管"`) plus generic topic words (`"后训练"`, `"节点数"`, `"结构层下来"`).
   - Meanwhile, when the owner manually corrects a typo in `MemorySettingsTab` (e.g., fixing `"MinerU"`, `"IAF"`, `"AIP"`, `"MOMA"`), there is no inline proper-noun extraction or one-click promotion into `speech.custom_hotwords` (`providers.json`), forcing manual copy-paste across settings tabs.

### Explicit Non-Goals & Stability Redlines
1. **Never Bypass `quality_only=True` Automatically**: Keep `if status != "active" or entry.get("quality_only"): continue` in `collect_speech_hotwords()` 100% intact.
2. **Never Touch Realtime Dual-Pass ASR Timing or Concurrency**: Do NOT enable `refiner_work` on `qwen_local` (`rev=2` remains terminal), do NOT consume `MODEL_SLOTS`, do NOT silently rewrite `wb_segment` transcripts, and do NOT mutate historical `wb_segment` records when editing memories.
3. **Never Inject Historical `rule` Conclusions into `summary_work`**: Post-meeting minutes only consume approved `custom_hotwords` as `preferred_terms` spelling anchors, preserving `validate_summary` grounding.
4. **Never Auto-Suggest Uncurated `origin="learned"` Entries on the Memory Home Overview**: Overview hotword suggestions only draw from human-curated (`origin in {"corrected", "manual"}`) entries so raw ASR mishearings (`"木马"`, `"LRA"`) are never suggested.

## 2. Bounded Implementation Units (`ce-plan`)

### `U1` — Backend `collect_speech_hotwords` Aspect-Key Guard & Title-Relevance Ranking
- **Target Files**:
  - `live/transcript_refiner.py`
  - `tests/test_qwen_local_speech.py`
- **Design & Invariants**:
  - Add `_is_hotword_eligible_term_key(value)` to `live/transcript_refiner.py`: allow concise noun keys (such as `"混合向量索引"`, `<= 12` chars, zero conjunctions or aspect suffixes) while rejecting structural aspect headers containing conjunctions/slashes (`"与"`, `"及"`, `"和"`, `"的"`, `"或"`, `"/"`, `"、"`) or meta-descriptor terms (`"定义"`, `"边界"`, `"用途"`, `"作用"`, `"方式"`, `"流程"`, `"区别"`, `"构成"`, `"要素"`, `"范围"`, `"定位"`, `"形态"`, `"含义"`, `"步骤"`, `"分层"`, `"层级"`, `"别名"`, `"编码"`, `"分工"`, `"比喻"`).
  - Sort eligible non-trial `BusinessMemory` entries in `collect_speech_hotwords` by `(title_overlap_desc, pinned_desc, manual_or_corrected_desc, original_index_asc)` so meetings with informative titles prioritize matching domain terms within the `400`-byte cap while preserving deterministic order when no title tokens overlap.

### `U2` — Deterministic Proper-Noun Extraction Engine for Curated Memories
- **Target Files**:
  - `frontend/src/lib/memoryHotwords.ts`
  - `frontend/src/__tests__/memoryHotwords.test.ts`
- **Design & Invariants**:
  - Implement pure, zero-LLM candidate extraction tailored to Vera's memory schema:
    - Extract clean proper-noun candidates from `subject`, `aliases`, and embedded ASCII/mixed-script acronyms or brand compounds (e.g., splitting `"IAF与AIP人员调整"` into `["IAF", "AIP"]`, keeping `"MinerU"`, `"MOMA"`, `"LoRA"`, `"StarMesh"`, `"梧桐大脑"`, `"星桥卫士"`).
    - Reject generic Chinese tech/business stopwords (`大模型`, `智能体`, `工作流`, `评测框架`, `评测体系`, `后训练`, `节点数`, `知识体`, `本体模型`, `治理`, `快照`, `分库`, `研发费用`, `运维费用`, `生产要素` etc.), colloquial/clause fragments (`结构层下来`, `北区交付`, `公有云开服`, `组织数据权限`), and aspect-header keys.
    - Support `extractDraftHotwordCandidates(draft, existingHotwords, originalEntry)`: prioritize newly edited/added proper nouns when the user modifies an entry (e.g. changing `"木马"` -> `"MOMA"` or `"LRA"` -> `"LoRA"`), and classify candidates into `toAdd` (not yet in `custom_hotwords`) vs. `alreadySaved` (already in `custom_hotwords`).
    - Support `collectCuratedMemoryHotwordSuggestions(entries, existingHotwords, limit = 8)`: scan strictly active/ready entries with `origin === 'corrected' || origin === 'manual'` (never unedited `origin === 'learned'`), returning deduplicated one-click promotion candidates.

### `U3` — Human-in-the-Loop One-Click Hotword Promotion UI in `MemorySettingsTab`
- **Target Files**:
  - `frontend/src/components/settings/SettingsView.tsx`
  - `frontend/src/components/settings/MemorySettingsTab.tsx`
  - `frontend/src/__tests__/components.test.tsx`
- **Design & Invariants**:
  - Pass `customHotwords={settings?.speech?.custom_hotwords ?? []}` and `onPromoteCustomHotwords={(terms) => ...}` from `SettingsView.tsx` to `MemorySettingsTab.tsx`, persisting via `PUT /live/v2/settings/speech` (preserving `revision`, `live_provider`, `file_provider`, `fallback_to_apple`), calling `onSettingsUpdated(updated)` and `postNative({ action: 'refreshSpeechSettings' })`.
  - **Surface 1 (`#memory-hotwords-bridge` on Memory Home)**:
    - Keep the lightweight count pill (`已配置 X 个`) and `去语音转写管理` jump button.
    - When `curatedHotwordSuggestions.length > 0` and slots remain (`< 64`), render a compact single-row suggestion bar with `+ <term>` pill buttons (and `全部加入` when 2+ suggestions fit) for one-click promotion.
  - **Surface 2 (Library Entry Detail & Inline Edit / Manual Create Form)**:
    - When viewing a `corrected`/`manual` entry or actively editing any entry (`activeInlineDraft`, including fixing a `learned` entry like `"木马"` -> `"MOMA"`), display clean `+ <term>` promotion chips for `toAdd` proper nouns and subtle `已在常驻热词` / `已在热词` indicators for `alreadySaved` proper nouns; render nothing when an entry yields zero proper-noun candidates (subtraction principle).

### `U4` — Frontend Build, Full Test Gate & Live `cua-driver` Browser Verification
- **Verification Gates**:
  1. Run Vitest (`npm test`) and `npm run build` in `frontend/` to update `static/app/*`.
  2. Run Python `unittest` suite (`test_qwen_local_speech.py`, `test_business_memory_lifecycle.py`, `test_workbench_frontend_contract.py`, and `tools/release_privacy.py --source-root .`).
  3. Launch an isolated local Workbench server (`--state-dir /tmp/vera-cua-mem-test/state` / `--output-root /tmp/vera-cua-mem-test/meetings`) seeded with realistic `learned` typo entries (`"木马"`) and `corrected` entries (`"MinerU"`, `"IAF与AIP人员调整"`, `"结构层下来"`), and drive the real browser via `cua-driver` MCP (`browser_prepare`, `browser_navigate`, `browser_click`, `browser_type`, `get_browser_state`) to verify one-click promotion, inline edit promotion (`"木马" -> "MOMA"`), batch promotion (`全部加入`), noise rejection (`"结构层下来"` absent), and cross-tab sync in `语音转写`, then clean up `/tmp/vera-cua-mem-test`.
