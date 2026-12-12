# Consolidated Design Review: Vera Build 77 复审收尾方案 (`2026-12-12-002`)

* Target Document: `docs/plans/2026-12-12-002-fix-build77-recheck-closure-plan.md`
* Semantic Split:
  * `FeatureRange`: Lines 1..192 (`Overview` through `Risks and Mitigations`)
  * `DetailedRange`: Lines 193..308 (`Detailed Implementation Plan` through `Verification Plan`)
* Execution Mode: 5 Zero-Context Goldfish Subagents via Local Antigravity CLI (`egm-comprehension`, `egm-zoom-out`, `egm-design`, `egm-implementation-readiness`, `egm-codebase-details`)
* Resolution Status: Resolved (`PROPOSE FIX` applied across all valid Blocker/Major/Nit findings)

## Zero-Context Comprehension Check (Verbatim from `egm-comprehension`)

### What this proposes

本方案针对 `fix/build77-stability-audit` 分支复审后遗留的 5 项边界失真与契约缺口（3 项 P1、2 项 P2）进行收尾修复，并补齐自动化回归测试与静态前端包同步。具体包括：（1）将 Mac 休眠、设备切换与缓冲溢出中断时的原生与前端提示改为按采音轮次和录音真实落盘状态四态诚实展示，不再对无音频或落盘失败误报“已保存”；（2）在后端快照新增 `transcript_page.retracted_ids` 并在前端维护历史覆盖序号水位线，实现长会议单次轮询跨度超过 120 条时的自动反向补洞与撤回发言实时清理；（3）补齐阿里云百炼常驻热词定制接口 URL 的前后端披露、会中 `SpeechConsentDialog` 的强制勾选框与双场景文案适配，以及前后端音源变更的严格集合相等重授权校验；（4）移除会议纪要 `/files/summary` 失败时的空字符串负缓存，改为保留旧正文、独立错误态、3 次指数退避自动重试与手动「重试读取」；（5）在业务记忆设置页依据 `paused_by_user` 区分用户手动暂停与自动学习关闭导致的系统暂停，隐藏无效的「继续」按钮并引导「开启自动学习」。

### How the existing system works, per this document

Vera（真实交互）是运行在 Apple Silicon Mac 上的桌面会议工作台，由三层组成：原生 Swift 宿主与采音层（`DesktopHost.swift`、`AudioCore`、`WKWebView`、独立采音子进程 `ZSJHAudioHelper` 与本地事件发件箱 `CaptureEventOutbox`）、监听 `127.0.0.1` 的 Python Flask + SQLite 单写入者后端（维护会议、发言片段 `wb_segment` / 派生索引 `wb_segment_meta`、采音轮次 `capture_epochs`、录音 `recordings`、云端授权 `speech_authorization`、纪要与跨会业务记忆 `BusinessMemory`），以及静态托管的 React 19 + TypeScript 单页前端工作台（以 320ms / 1s / 5s 自适应轮询 `/live/v2/meetings/<id>/snapshot`）。当前系统中：原生层在中断封存前就提前写入“已保存”文案且 `drainOutbox` 把 `no_audio` 折叠为 `complete`，前端横幅与断档原因也静态宣称已保存；前端历史翻页 `olderPage` 仅靠相邻快照差集衔接滑出 120 条尾部窗口的片段，既无法补齐 >120 条的中间断层，也会把撤回片段误并入 `olderPage`；云端百炼转写未披露热词定制接口 URL、会中二次同意框缺少勾选框且音源授权采用子集包含判断；纪要拉取失败会写入空字符串缓存锁死重试并误显示“尚未生成”；业务记忆前端未读取后端已提供的 `paused_by_user` 字段，导致自动学习关闭暂停的任务渲染出点击无效的「继续」按钮。

## Consolidated Findings & Dispositions

### Blockers (All Resolved via `PROPOSE FIX`)

1. **[B1 — `egm-zoom-out`, `egm-design`, `egm-implementation-readiness`, `egm-comprehension`] `event_seq` 为全局稀疏序号，`firstNewSeq > coveredMaxSeq + 1` 会误触发死循环补洞**
   * **Finding**: `live/workbench.py` 中 `event_seq` 取自会议级全局计数器 `meeting["seq"] + 1`，与 `audio.status`、`question.*`、以及已撤回的 `transcript.retracted` 共享同一序列空间；相邻两条 `transcript.final` 的 `event_seq` 天然不连续（差值常 `> 1`）。用 `firstNewSeq > coveredMaxSeq + 1` 判定断层会在每次轮询假阳性触发补洞请求；且前端循环最多 10 次 HTTP 分页复杂度过高。
   * **Disposition (`PROPOSE FIX` — Accepted)**:
     1. **后端单次区间补齐**：扩展 `GET /live/v2/meetings/<mid>/segments?before=<seq>[&after=<seq>]` 与 `Workbench.earlier_segments(principal, mid, before, after=0)`。默认 `after=0` 保持 120 条翻页契约不变；当 `after > 0` 时单次 SQLite 查询返回 `after < event_seq < before` 区间内的 `transcript.final` 片段（硬上限 1200 条 + `has_more`/`next_before`）。
     2. **前端基于窗口交集而非 `+1` 连续性判洞**：仅当同一会议处于 `olderPage` 激活态、上一帧快照 `prevSnap.segments` 与新快照 `data.segments` 均非空、但上一帧存活片段与新快照片段**零 ID 交集**（说明单次轮询跨过了整个 120 条尾部窗口）且 `firstNewSeq > prevMaxSeq` 时，单次调用 `/segments?before=${firstNewSeq}&after=${prevMaxSeq}` 补齐中间滑出区间。彻底消除稀疏序号与边界撤回导致的假阳性循环。

2. **[B2 — `egm-zoom-out`, `egm-design`, `egm-implementation-readiness`] 前端靠扫描 `speech_gaps` 猜测中断轮次在多次休眠场景下不可靠**
   * **Finding**: 一场长会议可能经历多次休眠唤醒（产生多个 `capture_epoch` 与多条 `system_sleep` gap）。让前端在 `MeetingView.tsx` 靠扫描 `speech_gaps` 或 `started_at` 启发式反推本次中断对应的 `capture_epoch`，在首次有录音而第二次零音频休眠时会误命中旧轮次并误报“已保存”。
   * **Disposition (`PROPOSE FIX` — Accepted)**:
     1. 后端 `Workbench.audio` 在写入 `capture.interrupted_code` 的同一位置同步记录 `capture.interrupted_epoch = value.capture_epoch`（在 `audio.ready` / 恢复 `running|listening|recording` 或 `MeetingArchive.start_recording` 时一并清空）。
     2. 后端 `SpeechWorkbench._speech_gaps` 在构造每条断档记录时直接附带所属轮次的 `epoch_state` 与对应音源的 `recording_state`。
     3. 前端横幅直接读取 `meeting.capture.interrupted_epoch` 对应的 `capture_epochs[epochId]`（无该字段的旧快照才回退最新匹配轮次），断档列表直接读取每条 gap 自带的 `recording_state` / `epoch_state`，并校验 `nativeState.captureFinishMeetingId === meeting.id` 防止跨会议错误污染。

3. **[B3 — `egm-design`, `egm-comprehension`, `egm-zoom-out`, `egm-implementation-readiness`] `hotwordDestination` 仅写入弹窗 `signature` 而未纳入前后端授权放行校验**
   * **Finding**: 方案 `Goals` 承诺热词定制接口地址变更时重新授权，但实现层仅把 `hotwordDestination` 放入弹窗 UI `signature`，前后端 `speech_authorize` / `_configured_speech` / `handleStartListening` 均未持久化与比对 `vocabulary_destination`；此外 `base_url` 带尾部斜杠或子路径代理时字符串拼接与主机名反推会产生双斜杠或丢失子路径。
   * **Disposition (`PROPOSE FIX` — Accepted)**:
     1. `SpeechSettings.public()` 使用 `config.base_url.rstrip('/') + DASHSCOPE_VOCABULARY_PATH` 输出 `destinations.vocabulary`。
     2. `SpeechWorkbench` 新增 `_cloud_vocabulary_destination_for_scope`：当百炼实时收听且存在需同步的 `custom_hotwords`（无固定预设 `vocabulary_id`）时计算规范化 `vocabulary_destination`，在 `speech_authorize` 中写入 `scope['vocabulary_destination']`，并在 `_configured_speech` 中与 `sources` 严格相等一并强制校验。
     3. 前端 `App.tsx` 在 `handleStartListening` 中同步比对 `(speechAuth?.vocabulary_destination ?? '') === scope.hotwordDestination`，并在 `handleContinueImport` 中同步比对 `destination` 严格相等。

### Majors & Nits (All Resolved via `PROPOSE FIX`)

4. **[M1 — `egm-design`, `egm-implementation-readiness`, `egm-codebase-details`] `wb_segment_meta` 撤回查询缺少索引且 `slidOut` 为空时跳过 `olderPage` 撤回清理**
   * **Finding**: `wb_segment_meta` 仅有 `(meeting_id, event_seq)` 与 `(meeting_id, source, start_ms)` 索引，每次 `/snapshot` 查询 `type='transcript.retracted'` 会扫描整场片段；同时 `App.tsx:763` 原先仅在 `if (slidOut.length > 0)` 时更新 `olderPage`，若某次轮询无新滑出片段但撤回了 `olderPage` 内旧片段则不会触发清理。
   * **Disposition (`PROPOSE FIX` — Accepted)**: 在 `live/store.py` 新增 SQLite 部分覆盖索引 `idx_wb_seg_meta_retracted ON wb_segment_meta(meeting_id, id) WHERE type='transcript.retracted'`；前端在 `slidOut.length > 0 || retractedSet.size > 0` 时无条件执行 `olderPage` 撤回剔除。

5. **[M2 — `egm-zoom-out`, `egm-design`, `egm-implementation-readiness`] 纪要 3 次指数退避定时器状态过重且缺少单飞防重**
   * **Finding**: 在 `App.tsx` 维护 `attempts` + `nextRetryAt` 3 级指数退避与多处手动清零极易遗漏，且 `useEffect` 重渲染期间缺少按 `(meetingId, revisionKey)` 的在途单飞锁。
   * **Disposition (`PROPOSE FIX` — Accepted)**: 精简为按 `(meetingId, revisionKey)` 派生的最小 `summaryError`（`{ meetingId, revisionKey, message, retried }`）+ `summaryInFlightRef` 单飞保护 + 最多 1 次 1.5s 自动延迟重试 + 界面「重试读取」按钮；切会或 `revisionKey` 推进时派生选择器天然失效，无需多处散落重置。

6. **[M3 — `egm-zoom-out`, `egm-design`, `egm-codebase-details`] 业务记忆系统暂停还包含「关闭整个业务记忆 (`enabled=False`)」场景，且 `jobs[]` 类型与映射遗漏 `paused_by_user`**
   * **Finding**: 后端 `BusinessMemory.configure` 在关闭整个业务记忆（`enabled=False`）或关闭自动学习后续会议（`learn_future=False`，快照输出为 `learning_consent=False`）时均会将任务置为 `paused_by_user=False`；此外 `MemorySettingsTab.tsx` 的 `sourceJobs.map` 与 `types.ts` 的 `jobs[]` 也需透传 `paused_by_user`。
   * **Disposition (`PROPOSE FIX` — Accepted)**: 统一封装 `canResumePausedJob(job, snap)`（要求 `snap.enabled && snap.learning_consent !== false` 且为用户手动暂停）；不可直接恢复时隐藏无效「继续」按钮，并按 `!snap.enabled`（提示“业务记忆已停用，任务已暂停”+「启用业务记忆」）与 `learning_consent === false`（提示“自动学习已关闭，任务已暂停”+「开启自动学习」）精准分流，同时补齐 `types.ts` 的 `sources[]` 与 `jobs[]` 类型及 `sourceJobs` 映射。

7. **[M4 — `egm-comprehension`] 架构层（`FeatureRange`）与实现层（`DetailedRange`）分层边界、前向引用 `U1`–`U5`、术语内联定义与 `SpeechConsentDialog` 文件续传测试覆盖**
   * **Disposition (`PROPOSE FIX` — Accepted)**: 重构方案文档的 `FeatureRange`，移除原始 SQL、React Hook/Ref 名与未定义的前向编号（`U1`–`U5`、`4A`/`4B`），补齐 `event_seq` 与 `transcript_order`、`wb_segment_meta` 主键编码、`CAPTURE_SAVED`、`speech.custom_hotwords` 及 `SpeechConsentDialog` 实时/文件双场景触发边界的内联说明，并在 `U6` 测试计划中显式纳入 `SpeechConsentDialog` 的 `kind === 'file'` 用例。
